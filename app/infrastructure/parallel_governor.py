"""业务进程内的只读并行调节器。只分配额外分支，不占用或替代模型网关配额。"""
from bisect import bisect_left, insort
from collections import Counter, deque
from dataclasses import dataclass
import math
from threading import Lock
import time

from app.application.harness.critical_path import PAIRS
from app.application.harness.parallel_learning import PROFILES


@dataclass(frozen=True)
class ParallelLimits:
    max_groups: int = 4
    max_turns: int = 16
    queue_limit: int = 2
    min_work_ms: int = 120
    target_ms: int = 300
    cooldown_ms: int = 2000
    profile: str = "current"

    def __post_init__(self):
        if self.profile not in PROFILES:
            raise ValueError("未知并行策略")
        for field, high in (("max_groups", 128), ("max_turns", 4096), ("queue_limit", 1024),
                            ("min_work_ms", 60000), ("target_ms", 60000), ("cooldown_ms", 300000)):
            value = getattr(self, field)
            if type(value) is not int or not 1 <= value <= high:
                raise ValueError(f"{field} 必须为 1 至 {high} 之间的整数")


@dataclass(frozen=True)
class _Permit:
    number: int
    group: str
    epoch: int
    start: float
    limits: ParallelLimits


class ParallelGovernor:
    """同步短临界区保证多个请求原子准入。锁内不做外部调用、不等待任务。"""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = Lock()
        self._turns = 0
        self._waiting = {"session_wait": 0, "gateway_queue": 0}
        self._active = {}
        self._memory_caps = {}
        self._memory_ceiling = None
        self._limits = None
        self._limit = 1
        self._serial = self._epoch = self._healthy = self._peak = 0
        self._pause_until = 0
        self._full_until = 0
        self._rebounding = False
        self._last_cut = None
        self._samples = {k: deque(maxlen=32) for k in PAIRS}
        self._ordered = {k: [] for k in PAIRS}
        self._reasons, self._shadow, self._outcomes, self._adjustments = (Counter() for _ in range(4))

    def enter(self, limits):
        with self._lock:
            if self._limits is None:
                self._limit = min(2, limits.max_groups)
            self._limits = limits
            self._limit = min(self._limit, limits.max_groups)
            self._turns += 1

    def leave(self):
        with self._lock:
            self._turns -= 1

    def _cut(self, reason, limits, now):
        # 故障突发期间只收缩一次。在途任务自然完成，旧一代成功不能提前触发扩容。
        fast = limits.profile in ("rebound", "balanced")
        soft = fast and reason == "turn_pressure" and sum(self._waiting.values()) == 0
        if now < self._pause_until:
            if fast and self._rebounding and not soft:
                self._rebounding = False
                self._pause_until = self._full_until = now + limits.cooldown_ms/1000
                self._last_cut = reason
                self._adjustments[reason] += 1
            return
        self._limit = max(1, self._limit // 2)
        self._epoch += 1
        self._healthy = 0
        self._last_cut = reason
        self._adjustments[reason] += 1
        self._full_until = now + limits.cooldown_ms/1000
        self._rebounding = soft
        self._pause_until = now + math.ceil(limits.cooldown_ms/4)/1000 if soft else self._full_until

    def gateway(self, event, limits):
        if event in ("opened", "skipped", "failure"):
            with self._lock:
                self._cut("gateway_health", limits, self.clock())

    def waiting(self, stage, delta, *, slow=False):
        if stage not in self._waiting:
            return
        with self._lock:
            self._waiting[stage] += delta
            if slow and self._limits:
                self._cut("queue_delay", self._limits, self.clock())

    def _remove_oldest(self, group):
        _, value = self._samples[group].popleft()
        ordered = self._ordered[group]
        ordered.pop(bisect_left(ordered, value))

    def _p95(self, group, now):
        # 持锁时按单调时钟写入，用 FIFO 管时间，排序副本只做增量更新。
        window = self._samples[group]
        while window and now - window[0][0] >= 60:
            self._remove_oldest(group)
        values = self._ordered[group]
        if window and now < window[-1][0]:
            # 虚拟时钟回拨时跳过未来样本。
            values = sorted(v for t,v in window if t <= now)
        return values[math.ceil(len(values)*.95)-1] if len(values) >= 4 else None

    def pressure_load(self):
        """内存采样只需要这两个计数，避免生成完整报表。"""
        with self._lock:
            return self._turns, sum(self._waiting.values())

    def memory_cap(self, owner, cap):
        with self._lock:
            if cap is None:
                self._memory_caps.pop(owner, None)
            elif type(cap) is int and cap >= 0:
                self._memory_caps[owner] = cap
            else:
                raise ValueError("并行内存上限必须为非负整数")
            self._memory_ceiling = min(self._memory_caps.values(), default=None)

    def _capacity(self, limits):
        ceiling = limits.max_groups
        # 突发期间逐个回合进入，达到半载的这一次就要限制，已准入的分支不能再撤回。
        if self._turns * 2 >= limits.max_turns and limits.profile in ("compact", "balanced"):
            ceiling = max(1, ceiling-1)
        if self._memory_ceiling is not None:
            ceiling = min(ceiling, self._memory_ceiling)
        return min(self._limit, ceiling)

    def _pause(self, limits):
        if self._turns * 2 > limits.max_turns or any(self._waiting.values()):
            return self._full_until
        return self._pause_until

    def acquire(self, group, remaining, limits, *, observe=False, request_cap=None):
        if group not in PAIRS:
            raise ValueError("不支持的并行读取组")
        with self._lock:
            now = self.clock()
            p95 = self._p95(group, now)
            needed = max(limits.min_work_ms, p95 or 0)
            # 仅在繁忙时压低增量分支上限。提前试探还要求负载下降、等待清空。
            capacity = self._capacity(limits)
            waiting = sum(self._waiting.values())
            if limits.profile in ("rebound", "balanced") and waiting >= limits.queue_limit:
                reason = "queue_pressure"
            elif self._turns > limits.max_turns:
                reason = "turn_pressure"
            elif waiting >= limits.queue_limit:
                reason = "queue_pressure"
            elif now < self._pause(limits):
                reason = "cooldown"
            elif remaining < needed:
                reason = "work_budget"
            elif len(self._active) >= capacity:
                reason = "memory_pressure" if self._memory_ceiling == capacity else "capacity"
            elif request_cap is not None and len(self._active) >= request_cap:
                # 只约束本次额外读取。其他请求的共享上限和在途许可保持不变。
                reason = "canary_cap"
            else:
                reason = "admitted"
            if not observe and reason in ("turn_pressure", "queue_pressure"):
                self._cut(reason, limits, now)
            event = {"group": group, "reason": reason, "observe": observe, "active": len(self._active),
                     "limit": capacity, "available_ms": remaining, "required_ms": needed,
                     "turns": self._turns, "waiting": waiting}
            if self._memory_ceiling is not None:
                event["memory_cap"] = self._memory_ceiling
            if observe:
                self._shadow[reason] += 1
                return None, event
            self._reasons[reason] += 1
            if reason != "admitted":
                return None, event
            self._serial += 1
            permit = _Permit(self._serial, group, self._epoch, now, limits)
            self._active[permit.number] = permit
            self._peak = max(self._peak, len(self._active))
            return permit, event

    def release(self, permit, outcome):
        with self._lock:
            if self._active.get(permit.number) is not permit:
                return
            del self._active[permit.number]
            if outcome not in ("ok", "timeout", "cancelled", "error"):
                outcome = "error"
            self._outcomes[outcome] += 1
            now = self.clock()
            elapsed = max(0, round((now-permit.start)*1000))
            if outcome == "cancelled":
                return
            if permit.epoch != self._epoch:
                # 旧任务的失败不能被刚进入的快速恢复期掩盖。
                if self._rebounding and (outcome != "ok" or elapsed > permit.limits.target_ms):
                    self._cut(outcome if outcome != "ok" else "slow_read", permit.limits, now)
                return
            if outcome != "ok":
                self._cut(outcome, permit.limits, now)
                return
            window = self._samples[permit.group]
            if len(window) == window.maxlen:
                self._remove_oldest(permit.group)
            window.append((now, elapsed))
            insort(self._ordered[permit.group], elapsed)
            if elapsed > permit.limits.target_ms:
                self._cut("slow_read", permit.limits, now)
                return
            self._healthy += 1
            if self._healthy >= (2 if self._rebounding else 4):
                self._healthy = 0
                if self._limit < permit.limits.max_groups:
                    self._limit += 1
                    self._adjustments["increase"] += 1
                if self._limit >= permit.limits.max_groups:
                    self._rebounding = False

    def snapshot(self):
        with self._lock:
            if self._limits is None:
                return None
            now = self.clock()
            return {"scope": "process", "turns": self._turns, "waiting": dict(self._waiting),
                    "profile": self._limits.profile, "rebounding": self._rebounding,
                    "active": len(self._active), "peak": self._peak, "limit": self._capacity(self._limits),
                    "ceiling": self._limits.max_groups,
                    "cooldown_ms": max(0, math.ceil((self._pause(self._limits)-now)*1000)),
                    "last_cut": self._last_cut, "decisions": dict(self._reasons), "shadow": dict(self._shadow),
                    "outcomes": dict(self._outcomes), "adjustments": dict(self._adjustments),
                    "p95_ms": {k: self._p95(k, now) for k in PAIRS}}
