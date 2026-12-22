"""进程内的内存压力采样和调度。只改变未来的空闲回收与额外并行读取。"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from collections import deque
from contextvars import Context
from dataclasses import asdict, dataclass
from functools import cache

MIB = 1024 * 1024
LEVELS = ("normal", "guarded", "critical")


@cache
def _windows_probe():
    import ctypes as c
    from ctypes import wintypes as w

    class Counters(c.Structure):
        _fields_ = [("cb", w.DWORD), ("faults", w.DWORD),
                    ("peak", c.c_size_t), ("working_set", c.c_size_t),
                    ("remaining", c.c_size_t * 6)]

    process = c.WinDLL("kernel32").GetCurrentProcess
    process.restype = w.HANDLE
    query = c.WinDLL("psapi").GetProcessMemoryInfo
    query.argtypes = [w.HANDLE, c.POINTER(Counters), w.DWORD]
    query.restype = w.BOOL
    return process, query, Counters


def process_rss():
    """返回当前工作集字节数。无法读取时不拿历史峰值或系统总量代替。"""
    if sys.platform == "win32":
        import ctypes as c
        process, query, Counters = _windows_probe()
        stats = Counters()
        stats.cb = c.sizeof(stats)
        if query(process(), c.byref(stats), stats.cb):
            return stats.working_set
    elif sys.platform.startswith("linux"):
        with open("/proc/self/statm", encoding="ascii") as f:
            return int(f.read(256).split()[1]) * os.sysconf("SC_PAGE_SIZE")
    return None


@dataclass(frozen=True)
class MemoryPolicy:
    mode: str = "off"
    rss_budget_mb: int = 0
    interval_seconds: int = 5
    recovery_percent: int = 65
    high_percent: int = 80
    critical_percent: int = 95
    gc_pause_ms: int = 50

    def __post_init__(self):
        if self.mode not in ("off", "observe", "enforce"):
            raise ValueError("MEMORY_PRESSURE_MODE 仅支持 off、observe、enforce")
        for name, value in asdict(self).items():
            if name != "mode" and type(value) is not int:
                raise ValueError(f"内存调度参数 {name} 必须为整数")
        if not 0 <= self.rss_budget_mb <= 2**30 or (self.mode != "off" and not self.rss_budget_mb):
            raise ValueError("开启内存观测需显式指定正数 MEMORY_RSS_BUDGET_MB")
        if not 0 < self.recovery_percent < self.high_percent < self.critical_percent <= 100:
            raise ValueError("内存阈值应满足 0 < 恢复 < 高压 < 紧急 ≤ 100")
        if not 1 <= self.interval_seconds <= 300 or not 1 <= self.gc_pause_ms <= 60000:
            raise ValueError("内存采样间隔或 GC 停顿阈值越界")


class MemoryScheduler:
    """不在申请资源时读取 OS，也不修改原并行策略的学习上限。"""

    def __init__(self, lifecycle, metrics, latency, probe=process_rss):
        self.lifecycle = lifecycle
        self.policy = lifecycle.policy.memory
        self.metrics, self.latency, self.probe = metrics, latency, probe
        self.governor = metrics.parallel_governor
        self._owner = object()
        self._task = None
        self._history = deque(maxlen=60)
        self._level = self._rising = self._falling = self._missing = 0
        self._gc_index = metrics.gc_pressure.cursor()
        self._errors = 0
        self.learning = None
        self.retraining = None
        self._sample_time = None
        self.canary = None
        self._parallel = latency.mode == "enforce" and latency.parallel_enabled and latency.adaptive_parallel

    def _limits(self, level):
        policy = self.lifecycle.policy
        groups = self.latency.parallel_limits.max_groups
        divisor = 1 << level
        return dict(max_idle=max(1, policy.max_idle // divisor),
                    idle_seconds=max(1, policy.idle_seconds // divisor),
                    interval_seconds=max(1, policy.interval_seconds // divisor),
                    groups=(0 if level == 2 else max(1, groups // divisor)) if self._parallel else None)

    def _advance(self, percent, support):
        p = self.policy
        if percent is None:
            self._missing += 1
            self._rising = self._falling = 0
            if self._missing >= 3:
                self._level = 0
            return "unavailable"
        self._missing = 0
        if percent >= p.critical_percent:
            self._level = 2
            self._rising = self._falling = 0
            return "emergency"
        target = int(percent >= p.high_percent)
        if percent > p.recovery_percent and support >= 2:
            target += 1
        recover = percent <= p.recovery_percent or (self._level == 2 and percent < p.high_percent)
        self._rising = self._rising + 1 if target > self._level else 0
        self._falling = self._falling + 1 if recover and self._level > target else 0
        if self._rising >= 2:
            self._level += 1
            self._rising = 0
            return "tighten"
        if self._falling >= 3:
            self._level -= 1
            self._falling = 0
            return "recover"
        return "hold"

    def sample(self, rss_bytes):
        p = self.policy
        if type(rss_bytes) is not int or rss_bytes <= 0:
            rss_bytes = None
            self._errors += 1
        percent = rss_bytes * 100 / (p.rss_budget_mb * MIB) if rss_bytes else None
        try:
            self._gc_index, peak_us = self.metrics.gc_pressure.peak_since(self._gc_index)
            count, p95 = self.metrics.memory_latency()
            turns, waiting = self.governor.pressure_load()
        except Exception:
            # 辅助指标不可用时仍按实测 RSS 判断，不能让旧的并行上限永久生效。
            self._errors += 1
            peak_us, count, p95, turns, waiting = None, 0, None, 0, 0
        busy = max(len(self.lifecycle._busy), turns)
        limits = self.latency.parallel_limits
        signals = []
        if peak_us is not None and peak_us >= p.gc_pause_ms * 1000:
            signals.append("gc_pause")
        if p95 is not None and p95 >= self.latency.slow_ms:
            signals.append("slow_p95")
        if busy >= limits.max_turns or waiting >= limits.queue_limit:
            signals.append("load")
        action = self._advance(percent, len(signals))
        proposed = self._limits(self._level)
        applied = proposed if p.mode == "enforce" else self._limits(0)
        if p.mode == "enforce":
            self.lifecycle.apply_limits(applied)
            if self._parallel:
                self.governor.memory_cap(self._owner, applied["groups"] if self._level else None)
        row = dict(
            sampled_at=int(time.time()), rss_bytes=rss_bytes,
            percent=round(percent, 2) if percent is not None else None,
            level=LEVELS[self._level], action=action, signals=signals, missing=self._missing,
            busy=busy, success_count=count, p95_ms=round(p95, 2) if p95 is not None else None,
            gc_peak_us=peak_us, proposed=proposed, applied=applied,
        )
        # 仅在影子模式计算建议。执行路径使用上方原有安全上限。
        if self.retraining is not None:
            self.retraining.tick(protected=bool(self._missing or self._level == 2))
            self.learning = self.retraining.report
        if self.learning:
            from app.application.harness.resource_learning import advise
            row["advice"] = advise(self.learning, row["level"],
                                   busy * 2 >= limits.max_turns or "load" in signals,
                                   self._missing, proposed)
        self._history.append(row)
        self._sample_time = time.monotonic()

    def canary_limits(self):
        if (self._sample_time is None or self._missing or self._level == 2
                or time.monotonic()-self._sample_time > 2*self.policy.interval_seconds+2):
            return None, None
        turns, waiting = self.governor.pressure_load()
        limits = self.latency.parallel_limits
        busy = max(len(self.lifecycle._busy), turns)*2 >= limits.max_turns or waiting >= limits.queue_limit
        context = LEVELS[self._level] + ("_busy" if busy else "_low")
        return context, self._limits(self._level)["groups"]//2

    def rollback(self, ticket):
        if self.retraining is None or not self.retraining.rollback(ticket):
            return False
        self.learning = self.retraining.report
        if self._history:
            # 旧建议只属于回滚前的版本，等待下一次采样再显示当前建议。
            self._history[-1].pop("advice", None)
        return True

    def snapshot(self):
        data = dict(policy=asdict(self.policy), errors=self._errors, history=list(self._history))
        if self.learning:
            data["learning"] = self.learning
        if self.retraining is not None:
            data["retraining"] = self.retraining.snapshot()
        return data

    async def _run(self):
        while True:
            try:
                async with asyncio.timeout(min(2, self.policy.interval_seconds)):
                    rss = await asyncio.to_thread(self.probe)
            except Exception:
                rss = None
            self.sample(rss)
            if self.canary is not None and (self._level == 2 or self._missing):
                await self.canary.protect()
            elif self.canary is not None and self.metrics.policy_drift is not None:
                state = self.metrics.policy_drift.snapshot()
                if state["status"]=="stale" or any(r["metric"]!="mix" and r["state"]=="alert"
                                                   for r in state["active"]):
                    await self.canary.protect("drift")
            await asyncio.sleep(self.policy.interval_seconds)

    def start(self):
        if self._task is None:
            self._gc_index = self.metrics.gc_pressure.cursor()
            self.metrics.track_memory(self._owner, True)
            self._task = asyncio.create_task(self._run(), name="memory-pressure", context=Context())

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.metrics.track_memory(self._owner, False)
        if self.retraining is not None:
            await self.retraining.stop()
            self.learning = self.retraining.report
            self.retraining = None
        self.governor.memory_cap(self._owner, None)
        self.lifecycle.apply_limits(self._limits(0))
        self._level = self._rising = self._falling = self._missing = 0
