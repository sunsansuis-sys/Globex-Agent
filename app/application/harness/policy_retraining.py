"""按漂移事件消费固定指纹的资源配对账本。训练与磁盘操作仅在后台线程执行。"""
from __future__ import annotations

import asyncio
from collections import deque
from contextvars import Context
from copy import deepcopy
from dataclasses import dataclass
import json
import re
import secrets
import time

from app.application.harness.resource_learning import (
    CONTEXTS, binding, digest, evaluate, read_study, train, validate,
)


@dataclass(frozen=True)
class RetrainPolicy:
    studies: tuple[str, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.studies, tuple) or len(self.studies) > 8
                or any(not isinstance(k, str) or not re.fullmatch("[0-9a-f]{64}", k) for k in self.studies)
                or len(set(self.studies)) != len(self.studies)):
            raise ValueError("再学习需要最多 8 个不重复的 SHA-256 指纹")


class Rejected(Exception):
    """仅暴露固定错误码，不记录文件内容或路径。"""


def _evidence(folder, pin, expected, execution):
    path = folder / (pin + ".json")
    if path.resolve() != path or not path.is_file():
        raise Rejected("unavailable")
    study, actual = read_study(path)
    if pin != actual:
        raise Rejected("fingerprint")
    if study.execution != execution or any(getattr(study, k) != v for k, v in expected.items()):
        raise Rejected("mismatch")
    return study


def _identities(study):
    ids = {study.dataset_sha256}
    for batch in study.batches:
        wave = batch.arms["current"]
        ids.update((batch.family, wave.snapshot))
        ids.update(t.case for t in wave.turns)
    return ids


def prepare(folder, pins, anchor, expected, *, execution="controlled_replay"):
    """一次事件只尝试一个未消费版本，不以留出失败为依据反复挑选候选。"""
    if folder.resolve() != folder or not folder.is_dir():
        raise Rejected("unavailable")
    RetrainPolicy(pins)
    if anchor:
        RetrainPolicy((anchor,))
    history = [anchor] if anchor else []
    history.extend(pin for pin in pins if (folder / (pin + ".claimed")).exists())
    for pin in pins:
        marker = folder / (pin + ".claimed")
        if pin in history:
            continue
        study = _evidence(folder, pin, expected, execution)
        keys = _identities(study)
        reference = {}
        for previous in history:
            prior = _evidence(folder, previous, expected, execution)
            if keys.intersection(_identities(prior)):
                raise Rejected("overlap")
            if previous == anchor:
                reference = validate(prior, train(prior))["groups"]
        # 排他建档先于训练，异常退出也不会在重启后反复使用同一留出集。
        try:
            with marker.open("x", encoding="utf8") as f:
                json.dump(dict(study=pin, at=int(time.time())), f)
        except FileExistsError:
            raise Rejected("claimed") from None
        frozen = train(study)
        result = validate(study, frozen)
        blocked = set()
        for key in CONTEXTS:
            group = result["groups"][key]
            if not group["holdout"]:
                blocked.add("no_candidate")
            else:
                blocked.update(group["holdout"]["blocked"])
                # 与之前的影子版本在本轮同一留出集上对照，不能只胜过原控制器。
                old = reference.get(key, {}).get("recommendation", "current")
                if old not in ("current", group["choice"]):
                    batches = [b for b in study.batches if b.split == "holdout" and b.context == key]
                    comparison = evaluate(batches, group["choice"], reference=old)
                    group["previous"] = dict(comparison, reference=old)
                    if comparison["blocked"]:
                        blocked.add("previous")
                        blocked.update(comparison["blocked"])
        return dict(result, study_sha256=pin, frozen_sha256=digest(frozen), blocked=sorted(blocked))
    raise Rejected("exhausted")


class Retraining:
    """事件循环独占状态转换。后台任务仅产生候选，无权修改调度器。"""

    def __init__(self, drift, baseline, loader):
        self.drift, self._baseline, self._loader = drift, baseline, loader
        self._job = self._candidate = self._ticket = None
        self._events = deque(maxlen=32)
        self._seen = self._started = self._rollbacks = self._runs = 0
        self._signals = []
        self._phase = "armed"
        self._reasons = []
        self._pin = self._frozen = None

    @classmethod
    def configure(cls, settings, drift, baseline):
        folder = settings.data_dir.resolve() / "resource_learning"
        pins = settings.policy_retraining.studies
        anchor = settings.resource_study_sha256
        expected = binding(settings)
        if anchor and (not baseline or baseline.get("study_sha256") != anchor
                       or baseline.get("execution") != "controlled_replay"):
            raise ValueError("再学习的回滚参照必须是通过指纹检查的受控回放账本")
        return cls(drift, baseline, lambda: prepare(folder, pins, anchor, expected))

    @property
    def report(self):
        return self._candidate if self._phase == "shadow" else self._baseline

    def _move(self, phase, *reasons):
        self._phase, self._reasons = phase, list(reasons)
        self._events.append(dict(at=int(time.time()), phase=phase, reasons=list(reasons),
                                 study=self._pin, run=self._runs))

    def _discard(self, reason):
        if self._phase == "shadow":
            self._rollbacks += 1
            self._move("rolled_back", reason)
        else:
            self._move("blocked", reason)
        self._candidate = self._ticket = None

    def rollback(self, ticket):
        # 同一版本重新装载时也不可复用旧请求。
        if self._phase != "shadow" or not ticket or self._ticket != ticket:
            return False
        self._discard("manual")
        return True

    def _finish(self):
        job, self._job = self._job, None
        try:
            result = job.result()
        except Rejected as exc:
            self._move("blocked", str(exc))
        except (Exception, asyncio.CancelledError):
            self._move("blocked", "invalid")
        else:
            self._pin, self._frozen = result["study_sha256"], result["frozen_sha256"]
            if result["blocked"]:
                self._move("blocked", *result["blocked"])
            else:
                self._candidate = result
                self._move("waiting")

    def tick(self, protected=False):
        """由内存采样器调用，观察期间不写入执行额度。"""
        try:
            self._advance(protected)
        except Exception:
            # 观测或候选损坏时保留原内存保护，不让采样任务退出。
            self._discard("invalid")

    def _advance(self, protected):
        state = self.drift.snapshot()
        epoch = state["policy_incidents"]
        window = state["counts"].get("windows", 0)
        fresh, self._seen = epoch > self._seen, epoch
        alerts = [r for r in state["active"] if r["metric"] != "mix" and r["state"] == "alert"]
        reason = None
        if protected:
            reason = "pressure"
        elif state["status"] == "stale":
            reason = "stale"
        elif fresh and self._phase in ("training", "waiting", "shadow"):
            reason = "regression"
        elif self._phase in ("training", "waiting") and window - self._started > 4:
            reason = "timeout"
        if reason and self._phase in ("training", "waiting", "shadow"):
            self._discard(reason)
        if self._job is not None:
            if not self._job.done():
                return
            if self._phase == "training":
                self._finish()
            else:
                # 失效任务哪怕迟到成功也不能复活。
                if not self._job.cancelled():
                    self._job.exception()
                self._job = None
        if reason:
            return
        if self._phase in ("blocked", "rolled_back"):
            if state["status"] == "stable":
                self._move("armed")
            return
        if self._phase == "armed" and fresh and alerts:
            self._signals = [dict(group=r["group"], metric=r["metric"]) for r in alerts]
            self._started = window
            self._runs += 1
            self._pin = self._frozen = None
            self._move("training")
            self._job = asyncio.create_task(asyncio.to_thread(self._loader), context=Context(),
                                            name="resource-retraining")
            return
        if self._phase not in ("waiting", "shadow"):
            return
        groups = (state["latest"] or {}).get("groups", {})
        for signal in self._signals:
            group = groups.get(signal["group"])
            if (not group or group["count"] < state["minimum"] or group[signal["metric"]] is None):
                self._discard("coverage")
                return
        if self._phase == "waiting" and state["status"] == "stable" and window >= self._started + 2:
            self._ticket = secrets.token_hex(16)
            self._move("shadow")

    async def stop(self):
        if self._phase in ("training", "waiting", "shadow"):
            self._discard("shutdown")
        if self._job is not None:
            # 线程只执行有界的本地验证，等它退出再结束容器。
            await asyncio.gather(self._job, return_exceptions=True)
            self._job = None

    def snapshot(self):
        return deepcopy(dict(phase=self._phase, runs=self._runs, rollbacks=self._rollbacks,
                             signals=self._signals, reasons=self._reasons, events=list(self._events),
                             baseline=(self._baseline or {}).get("study_sha256"),
                             study=self._pin, frozen=self._frozen, ticket=self._ticket,
                             execution=(self._candidate or {}).get("execution"),
                             published=False, benefit_confirmed=False))
