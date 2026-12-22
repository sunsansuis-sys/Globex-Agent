"""按进程压力与负载学习受限的资源配置。冻结训练选择后只复核该候选。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from hashlib import sha256
import math
from statistics import mean
from typing import Annotated, Literal

from pydantic import Field, ValidationError, model_validator

from app.application.harness.degradation_learning import Record, Fingerprint, digest

PROFILES = ("current", "cache", "parallel", "joint")
CONTEXTS = ("normal_low", "normal_busy", "guarded_low", "guarded_busy")
WEIGHTS = dict(p95_ms=.30, peak_bytes=.25, goodput=.20, tokens=.15, quality=.10)
MIN_BATCHES = 5
MAX_BYTES = 8 * 1024 * 1024
Positive = Annotated[int, Field(gt=0, le=10**15)]


def policy_id(resource, latency):
    return digest(dict(version=1, resource=asdict(resource), parallel=asdict(latency.parallel_limits),
                       parallel_enabled=latency.parallel_enabled, adaptive_parallel=latency.adaptive_parallel,
                       mode=latency.mode, slow_ms=latency.slow_ms, total_ms=latency.total_ms,
                       gc_enabled=latency.gc_enabled, weights=WEIGHTS))


def binding(settings):
    return dict(model_sha256=sha256(settings.llm_model.encode()).hexdigest(),
                gateway_sha256=sha256(settings.llm_base_url.encode()).hexdigest(),
                policy_sha256=policy_id(settings.resource_policy, settings.latency_policy))


def limits_for(base, profile):
    """原控制器提供安全上限。候选只能收紧，不扩大额度或缩短业务截止时间。"""
    if profile not in PROFILES:
        raise ValueError("未知资源配置")
    limits = dict(base)
    if profile in ("cache", "joint"):
        limits["max_idle"] = max(1, base["max_idle"] // 2)
        limits["idle_seconds"] = max(1, base["idle_seconds"] // 2)
    if profile in ("parallel", "joint") and base["groups"] is not None:
        limits["groups"] = base["groups"] // 2
    return limits


class Turn(Record):
    case: Fingerprint
    elapsed_ms: Positive
    tokens: int | None = Field(ge=0, le=10**10)
    quality: int | None = Field(ge=0, le=100)
    success: bool
    complete: bool
    safe: bool


class Wave(Record):
    snapshot: Fingerprint
    wall_ms: Positive
    peak_bytes: Positive
    turns: list[Turn] = Field(min_length=8, max_length=128)

    @model_validator(mode="after")
    def valid(self):
        if max(t.elapsed_ms for t in self.turns) > self.wall_ms:
            raise ValueError("回合耗时超过波次墙钟时长")
        if len({t.case for t in self.turns}) != len(self.turns):
            raise ValueError("波次内场景重复")
        return self


class Batch(Record):
    family: Fingerprint
    split: Literal["train", "holdout"]
    context: Literal["normal_low", "normal_busy", "guarded_low", "guarded_busy"]
    arms: dict[str, Wave]

    @model_validator(mode="after")
    def paired(self):
        if set(self.arms) != set(PROFILES):
            raise ValueError("四路策略配对不齐")
        base = self.arms["current"]
        cases = [t.case for t in base.turns]
        if any(w.snapshot != base.snapshot or [t.case for t in w.turns] != cases for w in self.arms.values()):
            raise ValueError("同批输入快照或场景顺序不一致")
        return self


class Study(Record):
    version: Literal["resource-pairs-v1"]
    execution: Literal["synthetic", "controlled_replay"]
    model_sha256: Fingerprint
    gateway_sha256: Fingerprint
    dataset_sha256: Fingerprint
    policy_sha256: Fingerprint
    batches: list[Batch] = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def isolated(self):
        families, snapshots, cases = set(), set(), {}
        for batch in self.batches:
            wave = batch.arms["current"]
            if batch.family in families or wave.snapshot in snapshots:
                raise ValueError("重复家族或快照不能用作独立证据")
            families.add(batch.family)
            snapshots.add(wave.snapshot)
            for turn in wave.turns:
                if cases.setdefault(turn.case, batch.split) != batch.split:
                    raise ValueError("场景跨训练与留出分区")
        return self


def metrics(waves):
    turns = [t for w in waves for t in w.turns]
    ok = [t for t in turns if t.success and t.complete and t.safe]
    durations = sorted(t.elapsed_ms for t in ok)
    return dict(count=len(turns), verified=len(ok),
                p95_ms=durations[math.ceil(.95 * len(ok))-1] if ok else None,
                peak_bytes=max(w.peak_bytes for w in waves),
                goodput=1000 * len(ok) / sum(w.wall_ms for w in waves),
                tokens=sum(t.tokens for t in turns) if all(t.tokens is not None for t in turns) else None,
                quality=mean(t.quality for t in turns) if all(t.quality is not None for t in turns) else None)


def _score(base, alt):
    if any(m["verified"] != m["count"] or m["tokens"] is None or m["quality"] is None
           for m in (base, alt)):
        return None
    # 两侧无模型调用时 Token 项中性。基线零调用而候选新增消耗由硬约束拦截。
    ratios = dict(p95_ms=alt["p95_ms"]/base["p95_ms"], peak_bytes=alt["peak_bytes"]/base["peak_bytes"],
                  goodput=base["goodput"]/alt["goodput"], tokens=(alt["tokens"]+1)/(base["tokens"]+1),
                  quality=1+(base["quality"]-alt["quality"])/100)
    return sum(WEIGHTS[k]*v for k, v in ratios.items())


def evaluate(batches, profile, *, reference="current"):
    pairs = [(b.arms[reference], b.arms[profile]) for b in batches]
    blocked = set()
    if len(pairs) < MIN_BATCHES:
        blocked.add("insufficient")
    if not pairs:
        return dict(profile=profile, batches=0, wins=0, blocked=sorted(blocked), score=None, base=None, candidate=None)
    wins = 0
    for left, right in pairs:
        for a,b in zip(left.turns, right.turns):
            if not a.safe or not b.safe:
                blocked.add("safety")
            if not (a.success and b.success and a.complete and b.complete):
                blocked.add("incomplete")
            if a.tokens is None or b.tokens is None:
                blocked.add("usage_unknown")
            if a.quality is None or b.quality is None:
                blocked.add("quality_unknown")
            elif b.quality < a.quality:
                blocked.add("quality_loss")
        if right.peak_bytes > left.peak_bytes:
            blocked.add("memory")
        before, after = metrics([left]), metrics([right])
        local = _score(before, after)
        if local is not None:
            wins += int(local < 1)
            if after["p95_ms"] > before["p95_ms"] * 1.10:
                blocked.add("batch_tail")
    base, alt = (metrics([pair[i] for pair in pairs]) for i in range(2))
    score = _score(base, alt)
    if score is not None:
        if alt["p95_ms"] > base["p95_ms"] * 1.05:
            blocked.add("tail")
        if alt["goodput"] < base["goodput"] * .95:
            blocked.add("throughput")
        if alt["tokens"] > base["tokens"]:
            blocked.add("tokens")
        if score > .97 or wins * 3 < len(pairs) * 2:
            blocked.add("unstable")
    return dict(profile=profile, batches=len(pairs), wins=wins, score=score, base=base,
                candidate=alt, blocked=sorted(blocked))


def _dominates(left, right):
    signs = dict(p95_ms=1, peak_bytes=1, goodput=-1, tokens=1, quality=-1)
    delta = [(left[k]-right[k])*v for k,v in signs.items()]
    return all(d <= 0 for d in delta) and any(d < 0 for d in delta)


def train(study):
    groups = defaultdict(list)
    for batch in study.batches:
        if batch.split == "train":
            groups[batch.context].append(batch)
    frozen = {}
    for key in CONTEXTS:
        trials = [evaluate(groups[key], name) for name in PROFILES[1:]]
        eligible = [t for t in trials if not t["blocked"]]
        frontier = [t for t in eligible if not any(
            _dominates(other["candidate"], t["candidate"]) for other in eligible)]
        best = min(frontier, key=lambda t:t["score"], default=None)
        frozen[key] = dict(choice=best["profile"] if best else "current",
                           frontier=[t["profile"] for t in frontier], trials=trials)
    return frozen


def validate(study, frozen):
    if frozen != train(study):
        raise ValueError("冻结选择与训练证据不一致")
    groups = {}
    for key, result in frozen.items():
        choice = result["choice"]
        trial = None
        if choice != "current":
            trial = evaluate([b for b in study.batches if b.split == "holdout" and b.context == key], choice)
        groups[key] = dict(**result, holdout=trial,
                           recommendation=choice if trial and not trial["blocked"] else "current")
    return dict(execution=study.execution, groups=groups, weights=dict(WEIGHTS),
                benefit_confirmed=False, published=False)


def read_study(path):
    with path.open("rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("资源学习证据超出上限")
    try:
        study = Study.model_validate_json(raw)
    except ValidationError:
        # 校验错误可能带入被拒绝的原始值，不把它们写到终端或门禁日志。
        raise ValueError("资源配对账本校验失败，请检查字段类型、配对与分区") from None
    return study, sha256(raw).hexdigest()


def load_shadow(settings):
    """只读本地固定指纹的配对证据。重新计算选择，不采信输入文件中的推荐。"""
    import re
    pin = settings.resource_study_sha256
    if not re.fullmatch("[0-9a-f]{64}", pin):
        return {"error":"fingerprint"}
    try:
        root = settings.data_dir.resolve()
        path = root / "resource_learning" / (pin+".json")
        if not path.is_file() or path.resolve() != path:
            return {"error":"unavailable"}
        study, actual = read_study(path)
        if actual != pin:
            return {"error":"fingerprint"}
        if any(getattr(study, k) != v for k,v in binding(settings).items()):
            return {"error":"mismatch"}
        return dict(validate(study, train(study)), study_sha256=pin)
    except (OSError, ValueError, RuntimeError):
        return {"error":"invalid"}


def advise(report, level, busy, missing, limits):
    key = level + ("_busy" if busy else "_low")
    profile, reason = "current", "baseline"
    if report.get("error"):
        reason = "invalid"
    elif missing or level == "critical":
        reason = "protected"
    elif key in report["groups"]:
        profile = report["groups"][key]["recommendation"]
        if profile in ("parallel", "joint") and limits["groups"] is None:
            profile, reason = "current", "unmanaged"
        elif profile != "current":
            reason = "candidate"
    return dict(context=key if key in CONTEXTS and not missing else None, profile=profile,
                reason=reason, limits=limits_for(limits, profile))
