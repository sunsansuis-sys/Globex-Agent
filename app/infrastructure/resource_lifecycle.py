"""单事件循环内的会话生命周期与资源滞留观测。只输出有界、匿名的计数。"""
from __future__ import annotations

import asyncio
import time
import weakref
from collections import deque
from contextvars import Context
from dataclasses import asdict, dataclass
from typing import NamedTuple

from app.infrastructure.memory_pressure import MemoryPolicy, MemoryScheduler


class _Limits(NamedTuple):
    max_idle: int
    idle_seconds: int
    interval_seconds: int


@dataclass(frozen=True)
class ResourcePolicy:
    mode: str = "off"
    max_idle: int = 64
    idle_seconds: int = 900
    interval_seconds: int = 30
    stale_seconds: int = 120
    memory: MemoryPolicy = MemoryPolicy()

    def __post_init__(self):
        if not isinstance(self.memory, MemoryPolicy):
            raise ValueError("内存调度配置无效")
        if self.memory.mode != "off" and self.mode == "off":
            raise ValueError("内存观测需要开启资源生命周期观测或执行模式")
        if self.memory.mode == "enforce" and self.mode != "enforce":
            raise ValueError("执行内存调度需要 RESOURCE_LIFECYCLE_MODE=enforce")
        if self.mode not in ("off", "observe", "enforce"):
            raise ValueError("RESOURCE_LIFECYCLE_MODE 仅支持 off、observe、enforce")
        for name in ("max_idle", "idle_seconds", "interval_seconds", "stale_seconds"):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= 1_000_000:
                raise ValueError(f"资源治理参数 {name} 必须在 1..1000000 之间")


class ResourceLifecycle:
    """由容器启动。只有成功保存的版本进入按提交顺序排列的空闲集合。"""

    def __init__(self, registry, locks, preferences, bus, policy: ResourcePolicy, *, latency=None):
        self.policy = policy
        self.registry, self.locks = registry, locks
        self.preferences, self.bus = preferences, bus
        self.clock = time.monotonic
        self._idle = {}
        self._busy = {}
        self._seen = weakref.WeakKeyDictionary()
        self._released = deque(maxlen=512)
        self._history = deque(maxlen=60)
        self._totals = dict(ttl=0, capacity=0, close_errors=0, sweep_errors=0)
        self._wake = asyncio.Event()
        self._stopping = self._sweeping = False
        self._task = None
        self._limits = _Limits(policy.max_idle, policy.idle_seconds, policy.interval_seconds)
        self.memory = None
        if policy.memory.mode != "off":
            from app.infrastructure.operational_metrics import registry as metrics
            from app.infrastructure.latency_budget import LatencyPolicy
            self.memory = MemoryScheduler(self, metrics, latency or LatencyPolicy())

    def apply_limits(self, limits):
        values = _Limits(limits["max_idle"], limits["idle_seconds"], limits["interval_seconds"])
        if values != self._limits:
            self._limits = values
            self._wake.set()

    def acquire(self, key):
        self._idle.pop(key, None)
        self._busy[key] = self.clock()

    def saved(self, key):
        self.forget(key)
        # 即使时钟精度不足，同一会话再次保存也会生成不同的版本标记。
        self._idle[key] = (self.clock(),)
        if self.policy.mode == "enforce" and len(self._idle) > self._limits.max_idle:
            self._wake.set()

    def forget(self, key):
        self._idle.pop(key, None)
        self._busy.pop(key, None)

    def _locked(self, key):
        lock = self.locks.get(key)
        return lock is not None and lock.locked()

    def _candidates(self, now):
        # 每批限制关闭数。后续有新请求或正在持锁的候选交给下一次扫描。
        selected = []
        max_idle, idle_seconds, _ = self._limits
        for key, stamp in self._idle.items():
            if now - stamp[0] >= idle_seconds:
                cause = "ttl"
            elif len(self._idle) - len(selected) > max_idle:
                cause = "capacity"
            else:
                break
            if not self._locked(key):
                selected.append((key, stamp, cause))
                if len(selected) == 64:
                    break
        return selected

    async def sweep(self):
        if self._sweeping or self.policy.mode == "off":
            return
        self._sweeping = True
        try:
            candidates = self._candidates(self.clock())
            if self.policy.mode == "enforce":
                for key, stamp, cause in candidates:
                    if self._stopping:
                        break
                    if self._idle.get(key) is not stamp or self._locked(key):
                        continue
                    if cause == "capacity" and len(self._idle) <= self._limits.max_idle:
                        continue
                    if cause == "ttl" and self.clock() - stamp[0] < self._limits.idle_seconds:
                        continue
                    # 校验到摘除之间禁止切换任务。关闭旧客户端期间允许同名新会话恢复。
                    agent = self.registry._agents.get(key)
                    if agent is not None:
                        try:
                            self._released.append((self.clock(), weakref.ref(agent)))
                        except TypeError:
                            pass  # 部分第三方 Agent 不支持弱引用
                    del agent
                    self._totals[cause] += 1
                    try:
                        async with asyncio.timeout(2):
                            await self.registry.invalidate(key)
                    except Exception:
                        self._totals["close_errors"] += 1
                if len(candidates) == 64:
                    self._wake.set()
            self._sample(len(candidates))
        finally:
            self._sweeping = False

    def _sample(self, candidates):
        now = self.clock()
        stale = self.policy.stale_seconds
        previous = self._seen
        self._seen = weakref.WeakKeyDictionary()

        def stalled(obj, progress=None):
            start, marker = previous.get(obj, (now, progress))
            if marker != progress:
                start = now
            self._seen[obj] = (start, progress)
            return now - start >= stale

        subscriptions = queued = stalled_queues = 0
        for group in self.bus._subscribers.values():
            for q in group:
                subscriptions += 1
                queued += q.qsize()
                if not q.empty():
                    stalled_queues += stalled(q, getattr(q, "consumed", 0))
        pending = long_tasks = 0
        for task in self.bus._pending:
            if not task.done():
                pending += 1
                long_tasks += stalled(task)
        agents, claims = self.registry._agents, self.registry._claims
        self._history.append(dict(
            sampled_at=int(time.time()), agents=len(agents), claims=len(claims),
            idle=len(self._idle), busy=len(self._busy), candidates=candidates,
            locks=len(self.locks), preferences=len(self.preferences),
            subscriptions=subscriptions, queued=queued, pending=pending, broadcast_errors=self.bus.broadcast_errors,
            long_tasks=long_tasks, stalled_queues=stalled_queues,
            long_busy=sum(now - start >= stale for start in self._busy.values()),
            unpaired=sum(k not in claims for k in agents) + sum(k not in agents for k in claims),
            retained=sum(now - start >= stale and ref() is not None for start, ref in self._released),
        ))

    def snapshot(self):
        config = asdict(self.policy)
        config.pop("memory")
        data = dict(policy=config, totals=dict(self._totals), history=list(self._history))
        if self.memory:
            data["memory"] = self.memory.snapshot()
        return data

    async def _run(self):
        while not self._stopping:
            self._wake.clear()
            try:
                await self.sweep()
            except Exception:
                self._totals["sweep_errors"] += 1
            if self._stopping:
                break
            if self._wake.is_set():
                await asyncio.sleep(0)
                continue
            try:
                async with asyncio.timeout(self._limits.interval_seconds):
                    await self._wake.wait()
            except TimeoutError:
                pass

    def start(self):
        if self.policy.mode != "off" and self._task is None:
            self._stopping = False
            if self.memory:
                self.memory.start()
            self._task = asyncio.create_task(self._run(), name="resource-lifecycle", context=Context())

    async def stop(self):
        self._stopping = True
        if self.memory:
            await self.memory.stop()
        if self._task is not None:
            self._wake.set()
            await self._task
            self._task = None
