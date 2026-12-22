"""进程内策略漂移。只读回合结算指标，不使用买家文本或模型调用。"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass
from math import isfinite
from threading import Lock
import time
from typing import NamedTuple

from app.application.harness.parallel_learning import PROFILES, p95

KINDS = ("lookup", "catalog", "comparison", "cross_border", "multi_task", "general", "protected")
# 比例按百分点比较，耗时与用量同时满足相对和绝对增量。
RULES = {
    "p95_ms": (.25, 20), "mean_tokens": (.20, 32), "error_rate": (0, .05),
    "degraded_rate": (0, .10), "serial_rate": (0, .20), "limited_rate": (0, .20),
}
MIX_THRESHOLD = .25


@dataclass(frozen=True)
class DriftPolicy:
    enabled: bool = False
    window: int = 64
    max_age_seconds: int = 1800

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("策略漂移开关无效")
        if type(self.window) is not int or not 16 <= self.window <= 512:
            raise ValueError("策略漂移窗口必须为 16 至 512 个回合")
        if type(self.max_age_seconds) is not int or not 60 <= self.max_age_seconds <= 86400:
            raise ValueError("策略漂移窗口时限必须为 60 至 86400 秒")


class _Point(NamedTuple):
    group: str
    status: str
    elapsed: float
    tokens: int | None
    serial: bool | None
    limited: bool | None


def _point(row, limits):
    latency = row.get("latency") or {}
    kind = latency.get("allocation", {}).get("kind")
    kind = kind if type(kind) is str and kind in KINDS else "unknown"
    control = latency.get("parallel_control") or {}
    profile = control.get("profile")
    profile = profile if type(profile) is str and profile in PROFILES else "none"
    decisions = control.get("decisions") or ()
    load = "unknown"
    serial = limited = None
    if decisions:
        first = decisions[0]
        busy = first["turns"]*2 >= limits.max_turns or first["waiting"] >= limits.queue_limit
        load = "busy" if busy else "low"
        if not control.get("dropped") and all(d["observe"] is False for d in decisions):
            serial = any(d["reason"] != "admitted" for d in decisions)
            limited = any(d["reason"] == "memory_pressure" for d in decisions)
    elapsed = row["elapsed_ms"]
    if type(elapsed) not in (float, int) or not isfinite(elapsed) or elapsed < 0:
        raise ValueError("耗时无效")
    status = row["status"]
    if status not in ("success", "degraded", "error"):
        raise ValueError("状态无效")
    tokens = None
    counts = (row.get("input_tokens"), row.get("output_tokens"))
    if row.get("usage_complete") is True and all(type(v) is int and v >= 0 for v in counts):
        tokens = sum(counts)
    return _Point(f"{kind}/{load}/{profile}", status, elapsed, tokens, serial, limited)


def _summary(points):
    n = len(points)
    ok = [p for p in points if p.status == "success"]
    decisions = [p for p in points if p.serial is not None]
    known = [p.tokens for p in ok if p.tokens is not None]
    return dict(count=n, success=len(ok), known_tokens=len(known), decisions=len(decisions),
                p95_ms=p95([p.elapsed for p in ok]) if len(ok) >= 8 else None,
                mean_tokens=sum(known)/len(ok) if len(ok) >= 8 and len(known) == len(ok) else None,
                error_rate=sum(p.status == "error" for p in points)/n,
                degraded_rate=sum(p.status == "degraded" for p in points)/n,
                serial_rate=sum(p.serial for p in decisions)/n if len(decisions) == n else None,
                limited_rate=sum(p.limited for p in decisions)/n if len(decisions) == n else None)


def _window(points):
    groups = defaultdict(list)
    for point in points:
        groups[point.group].append(point)
    return dict(overall=_summary(points), groups={k:_summary(v) for k,v in groups.items()})


class PolicyDrift:
    """首个有效窗口冻结为参照。之后每个回合只进入一个比较窗口。"""
    def __init__(self, policy, limits, *, clock=time.monotonic):
        self.policy, self.limits, self.clock = policy, limits, clock
        self._lock = Lock()
        self._points = []
        self._start = self._last = None
        self._base = self._latest = None
        self._streak = {}
        self._active = {}
        self._valid = set()
        self._history = deque(maxlen=32)
        self._counts = Counter()
        self._policy_incidents = 0
        self._minimum = max(8, policy.window // 8)

    def record(self, result):
        with self._lock:
            now = self.clock()
            if self._start is not None and now - self._start >= self.policy.max_age_seconds:
                self._counts["expired"] += len(self._points)
                self._points.clear()
                self._start = None
                self._streak.clear()
            if result.get("status") == "cancelled":
                self._counts["cancelled"] += 1
                return
            try:
                point = _point(result, self.limits)
            except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError):
                self._counts["invalid"] += 1
                return
            if not self._points:
                self._start = now
            self._points.append(point)
            if len(self._points) < self.policy.window:
                return
            current = _window(self._points)
            self._points.clear()
            self._start = None
            if self._base is None:
                if current["overall"]["success"] < self.policy.window * .8:
                    self._counts["rejected_baselines"] += 1
                    return
                self._base = current
                self._last = now
                return
            if now - self._last >= self.policy.max_age_seconds:
                self._streak.clear()
            self._last = now
            self._compare(current)

    def _compare(self, current):
        self._counts["windows"] += 1
        reference, recent = self._base["groups"], current["groups"]
        keys = reference.keys() | recent.keys()
        distance = sum(abs(reference.get(k, {}).get("count",0)-recent.get(k, {}).get("count",0))
                       for k in keys) / (2*self.policy.window)
        checks = {}
        matched = 0
        def check(group, metric, before, after, threshold):
            checks[group,metric] = dict(group=group, metric=metric, before=before, after=after,
                                        threshold=threshold, exceeded=after+1e-10 >= threshold)
        check("all", "mix", 0, distance, MIX_THRESHOLD)
        for group in sorted(reference.keys() & recent.keys()):
            left, right = reference[group], recent[group]
            if min(left["count"],right["count"]) < self._minimum:
                continue
            matched += right["count"]
            for metric,(ratio,floor) in RULES.items():
                before,after = left[metric],right[metric]
                if before is None or after is None:
                    continue
                check(group, metric, before, after, before+max(floor, before*ratio))
        streak = {}
        incident = False
        for key, item in checks.items():
            alarm = key in self._active
            if item["exceeded"] != alarm:
                streak[key] = self._streak.get(key,0)+1
                if streak[key] >= 2:
                    if alarm:
                        del self._active[key]
                        self._counts["recoveries"] += 1
                    else:
                        self._active[key] = item
                        self._counts["alarms"] += 1
                        if item["metric"] != "mix":
                            incident = True
                    del streak[key]
            if key in self._active:
                self._active[key] = item
        self._policy_incidents += int(incident)
        self._streak = streak
        signals = [dict(item, state="alert" if key in self._active else "watch")
                   for key,item in checks.items() if item["exceeded"]]
        self._latest = dict(overall=current["overall"], mix=distance, matched=matched,
                            signals=signals, groups=current["groups"])
        self._history.append(dict(window=self._counts["windows"], sampled_at=int(time.time()),
                                  mix=distance, matched=matched, alerts=len(self._active),
                                  signals=len(signals), p95_ms=current["overall"]["p95_ms"]))
        self._valid = set(checks)

    def snapshot(self):
        with self._lock:
            now = self.clock()
            stale = self._last is not None and now-self._last >= self.policy.max_age_seconds
            expired = self._start is not None and now-self._start >= self.policy.max_age_seconds
            active = []
            for key, item in self._active.items():
                missing = stale or key not in self._valid
                active.append(dict(item, after=None if missing else item["after"],
                                   exceeded=None if missing else item["exceeded"],
                                   state="unknown" if missing else
                                   "recovering" if key in self._streak else "alert"))
            if stale:
                status = "stale"
            elif not self._latest:
                status = "baseline" if not self._base else "collecting"
            elif active:
                status = "alert"
            elif self._latest["signals"]:
                status = "watch"
            else:
                status = "stable" if self._latest["matched"] else "insufficient"
            result = dict(status=status, window=self.policy.window, minimum=self._minimum,
                          policy_incidents=self._policy_incidents,
                          pending=0 if expired else len(self._points),
                          max_age_seconds=self.policy.max_age_seconds, counts=dict(self._counts),
                          baseline=self._base, latest=self._latest, active=active,
                          history=list(self._history), benefit_confirmed=False)
        # 已封窗的字典只整体替换，锁外复制防止监控抓取阻塞业务回合。
        return deepcopy(result)
