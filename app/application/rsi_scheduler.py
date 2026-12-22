"""按批读取显式投递的开发证据，每次扫描最多启动一个独立元优化任务。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from collections import OrderedDict
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from app.domain.learning import canonical, digest
from app.domain.meta_optimization import Plan
from app.domain.skill_optimization import SEARCH
from app.infrastructure.capability_registry import validate
from app.infrastructure.rsi_schedule_store import ScheduleStore
from app.infrastructure.rsi_store import run_identity
from scripts import critic, meta_optimizer, trajectory

TRACE_FILES = ("manifest.json", "summary.json", "failures.json", "trajectories.jsonl", "report.html")
MAX_BYTES = 64 * 1024 * 1024


def _read(path):
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("文件不可读取")
    return path.read_bytes()


def _snapshot(folder):
    # 固定文件名、隔离快照。原始查询和工具参数不进入调度账本。
    manifest = _read(folder/"manifest.json")
    info = json.loads(manifest)
    if info.get("schema_version") == "trajectory-v1":
        names = TRACE_FILES[1:]
    else:
        if (info.get("status") != "completed" or info.get("source_stable", True) is not True
                or info.get("profile") not in {"dev", "smoke", "diagnostic", "all"}):
            return None
        names = ["suite.json", "results.json"]
        if info.get("schema_version") == "harness-eval-v1":
            names.append("cases.json")
    return {"manifest.json": manifest, **{name: _read(folder/name) for name in names}}


def _stage(files, dest):
    traces = dest/"trace"
    if "trajectories.jsonl" in files:
        traces.mkdir()
        for name, data in files.items():
            (traces/name).write_bytes(data)
    else:
        with TemporaryDirectory(dir=dest) as folder_name:
            raw = Path(folder_name)
            for name, data in files.items():
                (raw/name).write_bytes(data)
            trajectory.generate(traces, manifest=raw/"manifest.json")
    summary, rows, _ = critic.load_bundle(traces)
    if (summary["source"] not in {"harness", "skill"} or summary["source_status"] != "completed"
            or summary["profile"] not in {"dev", "smoke", "diagnostic", "all"}
            or summary["missing_runs"] or any(r["split"] != "dev" for r in rows)):
        return "excluded"
    failures = sum(r["outcome"] == "failed" for r in rows)
    if not failures:
        return "clean" if all(r["outcome"] == "passed" for r in rows) else "excluded"
    return {"source": digest(summary["fingerprints"]), "failures": failures}


def _identity(files):
    return tuple((name, hashlib.sha256(data).digest()) for name, data in files.items())


class Scheduler:
    def __init__(self, inbox, reports, data_dir, *, group="rsi-auto", evaluate=None, with_model=False,
                 max_rounds=1, max_reviews=4, daily_limit=1, baseline_skill=None):
        self.inbox = Path(inbox).resolve(strict=True)
        self.reports = Path(reports).resolve()
        self.output = self.reports/group
        if (not self.inbox.is_dir() or not group or Path(group).name != group
                or self.output.resolve() != self.output or self.output.parent != self.reports
                or self.output.is_relative_to(self.inbox) or self.inbox.is_relative_to(self.output)):
            raise ValueError("收件目录和输出目录必须独立")
        if type(daily_limit) is not int or not 1 <= daily_limit <= 100:
            raise ValueError("每日模型任务数应为 1 至 100")
        self.daily_limit = daily_limit
        self.store = ScheduleStore(data_dir)
        self.baseline = None
        if baseline_skill:
            doc = validate(json.loads(_read(Path(baseline_skill).absolute())))
            if doc["kind"] != "skill" or doc["allowed_tools"] != [SEARCH]:
                raise ValueError("只能使用受信任的只读商品检索基线")
            self.baseline = doc
        self.plan = Plan(evaluate=evaluate, with_model=with_model, max_rounds=max_rounds, max_reviews=max_reviews,
                         baseline_sha256=digest(self.baseline) if self.baseline else None)

        # 仅保留有界的内容摘要和分类，不保留输入正文、目录或旧轨迹文件。
        self._cache = OrderedDict()

    def _inspect(self, folder, tmp, stats):
        files = _snapshot(folder)
        if not files:
            return "excluded"
        key = _identity(files)
        if key in self._cache:
            self._cache.move_to_end(key)
            stats["reused"] += 1
            return self._cache[key]
        with TemporaryDirectory(dir=tmp) as work:
            item = _stage(files, Path(work))
        if isinstance(item, dict):
            item["snapshot"] = key
        self._cache[key] = item
        if len(self._cache) > 256:
            self._cache.popitem(last=False)
        return item

    def _collect(self, tmp):
        items = {}
        stats = dict(reused=0, invalid=0, clean=0, excluded=0, duplicates=0, dailyLimit=self.daily_limit,
                     profile=self.plan.evaluate or "offline", withModel=self.plan.with_model,
                     maxRounds=self.plan.max_rounds, maxReviews=self.plan.max_reviews)
        for folder in sorted(self.inbox.iterdir()):
            if folder.name.startswith(".") or not folder.is_dir():
                continue
            try:
                if folder.resolve() != folder:
                    raise ValueError("不接受目录链接")
                item = self._inspect(folder, tmp, stats)
                if isinstance(item, str):
                    stats[item] += 1
                    continue
                item = {**item, "folder": folder, "plan": asdict(self.plan)}
                key = digest([item["source"], item["plan"]])
                if key in items:
                    stats["duplicates"] += 1
                else:
                    items[key] = item
            except (ValueError, TypeError, KeyError, OSError, IndexError, AttributeError, OverflowError, RecursionError):
                stats["invalid"] += 1
        stats["eligible"] = len(items)
        return items, stats

    def _folder(self, job):
        # 新任务保存领取时的分组。旧账本只有文件名，沿用启动分组。
        path = Path(job["output"])
        if path.anchor or len(path.parts) not in (1, 2) or ".." in path.parts:
            raise ValueError("无效输出目录")
        folder = (self.output if len(path.parts) == 1 else self.reports)/path
        if folder.resolve() != folder or folder.parent.parent != self.reports:
            raise ValueError("输出路径有变化")
        return folder

    async def _verify(self, job):
        folder = self._folder(job)
        result = await meta_optimizer.verify(folder)
        source, _, _ = critic.load_bundle(folder/"round-01/trajectory")
        if digest(source["fingerprints"]) != job["source"] or canonical(result["plan"]) != job["plan"]:
            raise ValueError("运行与任务未绑定")
        return {"run": run_identity(self.reports, folder), "decision": result["decision"]}

    async def tick(self):
        with self.store.exclusive() as locked:
            if not locked:
                return {"status": "busy"}
            start = time.monotonic()
            status = "scan_error"
            try:
                result = await self._tick()
                status = result["status"]
                return result
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            finally:
                try:
                    self.store.record_cycle(status, round((time.monotonic()-start)*1000))
                except (sqlite3.Error, OSError):
                    # 监测写入异常不能改变已提交任务的结果或屏蔽原始异常。
                    pass

    async def _tick(self):
        # 验证与写入分开。若提交遇到临时数据库故障，保留 running 供下次重放。
        # 锁已释放但任务仍标记运行中，说明前一进程中断。只恢复可重放的报告。
        recovered = []
        for job in self.store.interrupted():
            try:
                outcome = await self._verify(job)
            except Exception:
                outcome = {"error": "interrupted"}
            recovered.append(self.store.finish(job, **outcome))
        if recovered:
            return {"status": "recovered", "results": recovered}
        if self.store.paused():
            return {"status": "paused"}
        with TemporaryDirectory(prefix="globex-rsi-") as temp:
            tmp = Path(temp)
            items, stats = self._collect(tmp)
            self.store.scan(items, stats)
            status, job = self.store.claim(self.daily_limit, group=self.output.name)
            if not job:
                return {"status": status, "scan": stats}
            baseline = None
            try:
                # 领取后重新快照并验证任务绑定，不能以缓存代替本次执行输入。
                item = items[job["id"]]
                files = _snapshot(item["folder"])
                if (not files or _identity(files) != item["snapshot"] or job["source"] != item["source"]
                        or job["plan"] != canonical(item["plan"])):
                    raise ValueError("收件或计划与任务不一致")
                fresh = _stage(files, tmp)
                del files
                if not isinstance(fresh, dict) or digest([fresh["source"], asdict(self.plan)]) != job["id"]:
                    raise ValueError("收件内容已变化")
                output = self._folder(job)
                if self.baseline:
                    baseline = tmp/"baseline.json"
                    baseline.write_text(canonical(self.baseline), encoding="utf8")
                await meta_optimizer.generate(
                    output, trajectory_dir=tmp/"trace", baseline_skill=baseline,
                    evaluate=self.plan.evaluate, with_model=self.plan.with_model,
                    max_rounds=self.plan.max_rounds, max_reviews=self.plan.max_reviews)
            except asyncio.CancelledError:
                # 保留 running，下一次持锁启动时检查是否已经产出完整证据。
                raise
            except Exception:
                return self.store.finish(job, error="execution")
            try:
                outcome = await self._verify(job)
            except Exception:
                outcome = {"error": "verification"}
            return self.store.finish(job, **outcome)

    async def watch(self, interval, emit):
        if not 10 <= interval <= 86400:
            raise ValueError("扫描间隔应为 10 至 86400 秒")
        while True:
            try:
                result = await self.tick()
            except Exception:
                # 不把原始错误及本机路径写入无人值守日志。
                result = {"status": "scan_error"}
            emit(result)
            await asyncio.sleep(interval)
