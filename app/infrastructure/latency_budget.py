"""一轮请求一个单调时钟截止时间。子任务共享截止时间，结束后拒绝迟到的观测。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from hashlib import sha256
import math
import time
from uuid import uuid4

from app.application.harness.latency_attribution import CAUSES, Span, attribute
from app.application.harness.critical_path import DETAILS, critical_path
from app.infrastructure.latency_predictor import process_predictor
from app.infrastructure.parallel_governor import ParallelLimits


class LatencyBudgetExpired(RuntimeError):
    """本地准入拒绝，不是网关故障。"""


class AdaptiveTimeout(LatencyBudgetExpired):
    """本地阶段超时，不触发上游故障重试。"""


@dataclass(frozen=True)
class LatencyPolicy:
    mode: str = "off"
    total_ms: int = 8000
    answer_ms: int = 1600
    recovery_ms: int = 400
    slow_ms: int = 8000
    adaptive_enabled: bool = False
    min_samples: int = 8
    margin_percent: int = 30
    graceful_enabled: bool = False
    dynamic_enabled: bool = False
    dynamic_max_ms: int = 0
    graceful_shadow: tuple = ()
    parallel_enabled: bool = False
    adaptive_parallel: bool = False
    parallel_limits: ParallelLimits = ParallelLimits()
    loop_mode: str = "off"
    gc_enabled: bool = False
    compact_timeline: bool = False

    def __post_init__(self):
        if type(self.gc_enabled) is not bool or type(self.compact_timeline) is not bool:
            raise ValueError("GC 观测与时间线压缩开关须为布尔值")
        if self.loop_mode not in ("off", "observe", "enforce"):
            raise ValueError("事件循环治理模式只支持 off、observe 或 enforce")
        if type(self.adaptive_parallel) is not bool or not isinstance(self.parallel_limits, ParallelLimits):
            raise ValueError("自适应并行开关或负载限制无效")
        if type(self.parallel_enabled) is not bool:
            raise ValueError("并行读取开关须为布尔值")
        if type(self.graceful_enabled) is not bool:
            raise ValueError("智能降级开关须为布尔值")
        if (type(self.adaptive_enabled) is not bool or type(self.min_samples) is not int
                or not 1 <= self.min_samples <= 64 or type(self.margin_percent) is not int
                or not 0 <= self.margin_percent <= 200):
            raise ValueError("自适应开关须为布尔值，样本数 1~64，余量百分比 0~200")
        if self.mode not in {"off", "observe", "enforce"}:
            raise ValueError("时间预算模式只支持 off、observe 或 enforce")
        if (any(type(n) is not int or n < 0 for n in
                (self.total_ms, self.answer_ms, self.recovery_ms, self.slow_ms))
                or self.slow_ms == 0 or self.answer_ms + self.recovery_ms >= self.total_ms):
            raise ValueError("预算和慢请求阈值须为正整数毫秒，收尾与恢复预留非负且之和小于总预算")
        if (type(self.dynamic_enabled) is not bool or type(self.dynamic_max_ms) is not int
                or (self.dynamic_max_ms != 0 and self.dynamic_max_ms < self.total_ms)):
            raise ValueError("动态预算开关须为布尔值，上限应为 0 或不低于原总预算的整数毫秒")


_READ_ONLY = frozenset({"product_search_tool", "category_insight_tool", "web_search_tool",
                        "conversation_fact_lookup", "query_order_tool", "landed_price_tool"})
_DETAILS = _READ_ONLY | {"primary", "backup", "model", "create_order_tool", "cancel_order_tool",
                        "tcp", "tls", "other_tool", "model_retry", "agent_retry",
                        "search_agent", "trade_agent", "task_dispatch"} | DETAILS
_MAX_SPANS = 256


class LatencyBudget:
    def __init__(self, policy: LatencyPolicy, *, clock=time.monotonic, predictor=None):
        self.policy = policy
        self.predictor = predictor if predictor is not None else process_predictor
        self.decisions = []
        self.degradation = None
        self.allocation = None
        self._turn_key = None
        self.dropped_decisions = 0
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + policy.total_ms / 1000
        self.finished = None
        self.spans: list[Span] = []
        self.joins = []
        self.parallel_eligible = self.parallel_busy = self.parallel_applied = False
        self.governor = None
        self.loop_turn = None
        self.gc_tracker = None
        self.parallel_decisions = []
        self.exposure = None
        self.canary_limited = self.canary_unsafe = False
        self.parallel_dropped = 0
        self.dropped = self.rejected = self.failovers = 0
        self.trace_id = uuid4().hex

    def allocate_task(self, text, *, model=None, protected=False):
        """核对会话后只分配一次。沿用进入回合时的时钟，不能重置排队耗时或复活过期请求。"""
        p = self.policy
        if (not p.dynamic_enabled or p.mode == "off" or self.allocation is not None
                or self.finished is not None):
            return
        from app.application.harness.task_budget import classify_task, allocate
        task = classify_task(text, protected=protected)
        forecast = None
        if task.adjustable:
            endpoint = getattr(getattr(model, "client", None), "base_url", "")
            identity = (endpoint, getattr(model, "model", ""), bool(getattr(model, "stream", False)))
            self._turn_key = ("business_turn", task.kind, sha256(str(identity).encode()).digest())
            forecast = self.predictor.predict(self._turn_key)
        plan = allocate(task, p, forecast)
        elapsed = self.elapsed_ms()
        expired = elapsed >= p.total_ms
        apply = p.mode == "enforce" and task.adjustable and not expired
        if apply:
            self.policy = replace(p, total_ms=plan.total_ms, answer_ms=plan.answer_ms, recovery_ms=plan.recovery_ms)
            self.deadline = self.started + plan.total_ms / 1000
        self.allocation = {
            "kind": task.kind, "reason": task.reason, "base_ms": p.total_ms,
            "ceiling_ms": p.dynamic_max_ms or p.total_ms, "capped": plan.capped,
            "proposed_ms": plan.total_ms, "work_ms": plan.work_ms, "answer_ms": plan.answer_ms,
            "recovery_ms": plan.recovery_ms, "samples": forecast.samples if forecast else 0,
            "predicted_ms": plan.predicted_ms, "elapsed_at_decision_ms": elapsed,
            "expired_before_decision": expired, "applied": apply,
        }

    def elapsed_ms(self):
        if self.finished is not None:
            return self.finished
        return max(0, round((self.clock() - self.started) * 1000))

    def remaining_ms(self):
        return max(0, self.policy.total_ms - self.elapsed_ms())

    def available_ms(self, phase="work"):
        reserve = {"work": self.policy.answer_ms + self.policy.recovery_ms,
                   "recovery": self.policy.answer_ms, "answer": 0}
        if phase not in reserve:
            raise ValueError("未知时间预算阶段")
        return max(0, self.remaining_ms() - reserve[phase])

    def can_execute(self, predicted_ms=0, phase="work"):
        if type(predicted_ms) not in (int, float) or not math.isfinite(predicted_ms) or predicted_ms < 0:
            raise ValueError("预测耗时必须为有限非负数")
        available = self.available_ms(phase)
        return self.finished is None and available > 0 and predicted_ms <= available

    def admit(self, predicted_ms=0, phase="work"):
        if self.policy.mode == "enforce" and not self.can_execute(predicted_ms, phase):
            self.rejected += 1
            raise LatencyBudgetExpired("本轮剩余时间不足，已停止新增请求，请核对已提交操作的状态。")

    def start(self, stage, detail=""):
        if stage not in CAUSES or detail and detail not in _DETAILS:
            raise ValueError("仅允许已知耗时阶段和标签")
        if self.finished is not None:
            return None
        if len(self.spans) >= _MAX_SPANS:
            self.dropped += 1
            return None
        parent = _parent.get()
        span = Span(stage, self.elapsed_ms(), detail, index=len(self.spans),
                    parent=parent[1] if parent and parent[0] is self else None)
        self.spans.append(span)
        return span

    def stop(self, span, outcome="ok"):
        if self.finished is None and span is not None and span.end is None:
            span.end = self.elapsed_ms()
            span.outcome = outcome if outcome in {"ok", "error", "cancelled", "timeout", "incomplete"} else "error"

    def finish(self, *, learn_turn=False):
        if self.finished is not None:
            raise RuntimeError("请求耗时不能重复结算")
        self.finished = self.elapsed_ms()
        pressure = self.gc_tracker.turn(self.gc_cursor) if self.gc_tracker else None
        p = self.policy
        if (learn_turn and self._turn_key and not self.rejected and not self.failovers
                and not self.allocation["expired_before_decision"]
                and not (self.degradation and self.degradation["applied"])
                and not any(d["outcome"] != "ok" for d in self.decisions)):
            self.predictor.record(self._turn_key, self.finished)
        report = attribute(self.spans, self.finished)
        if pressure is not None:
            report["gc_pressure"] = pressure
        report["critical_path"] = critical_path(self.spans, self.finished, self.joins, self.dropped)
        if self.loop_turn:
            report["loop_health"] = self.loop_turn.report(self.finished, report["critical_path"]["segments"])
        report["parallel_applied"] = self.parallel_applied
        if self.governor is not None:
            report["parallel_control"] = {"decisions": list(self.parallel_decisions),
                                          "profile": p.parallel_limits.profile,
                                          "dropped": self.parallel_dropped}
        flags = []
        if self.finished >= p.total_ms or self.rejected:
            flags.append("BUDGET_EXHAUSTED")
        if self.failovers:
            flags.append("FAILOVER_OVERHEAD")
        if any(d["outcome"] == "timeout" for d in self.decisions):
            flags.append("ADAPTIVE_TIMEOUT")
        if self.dropped or any(s.end is None for s in self.spans):
            flags.append("INCOMPLETE_TIMELINE")
        return {"trace_id": self.trace_id, "mode": p.mode, "budget_ms": p.total_ms,
                "answer_reserve_ms": p.answer_ms, "recovery_reserve_ms": p.recovery_ms,
                "elapsed_ms": self.finished, "remaining_ms": self.remaining_ms(),
                "overrun_ms": max(0, self.finished - p.total_ms), "exhausted": self.finished >= p.total_ms,
                "slow": self.finished >= p.slow_ms, "slow_threshold_ms": p.slow_ms,
                "rejected": self.rejected, "failovers": self.failovers, "dropped_spans": self.dropped,
                "adaptive_enabled": p.adaptive_enabled, "decisions": [dict(d) for d in self.decisions],
                **({"degradation": dict(self.degradation)} if self.degradation else {}),
                **({"allocation": {**self.allocation,
                    "would_exhaust": self.finished >= self.allocation["proposed_ms"]}} if self.allocation else {}),
                "dropped_decisions": self.dropped_decisions, "flags": flags, **report}


_current = ContextVar("latency_budget", default=None)
_parent = ContextVar("latency_parent", default=None)


def current_budget() -> LatencyBudget | None:
    return _current.get()


@contextmanager
def latency_scope(policy, *, clock=time.monotonic, predictor=None):
    budget = LatencyBudget(policy, clock=clock, predictor=predictor) if policy.mode != "off" else None
    if budget and policy.parallel_enabled and policy.adaptive_parallel:
        from app.infrastructure.operational_metrics import registry
        budget.governor = registry.parallel_governor
        budget.governor.enter(policy.parallel_limits)
    token = _current.set(budget)
    try:
        if budget and policy.gc_enabled:
            from app.infrastructure.operational_metrics import registry
            tracker = registry.gc_pressure
            budget.gc_cursor = tracker.enter()
            budget.gc_tracker = tracker
        if budget and policy.loop_mode != "off":
            from app.infrastructure.loop_health import attach
            budget.loop_turn = attach(budget)
        yield budget
    finally:
        _current.reset(token)
        if budget and budget.gc_tracker:
            budget.gc_tracker.leave()
        if budget and budget.loop_turn:
            budget.loop_turn.close()
        if budget and budget.governor is not None:
            budget.governor.leave()
        if budget is not None and budget.finished is None:
            budget.finished = budget.elapsed_ms()


@contextmanager
def parent_span(span):
    if span is None:
        yield
        return
    token = _parent.set((current_budget(), span.index))
    try:
        yield
    finally:
        _parent.reset(token)


@contextmanager
def timed(stage, detail=""):
    budget = current_budget()
    if budget is None:
        yield
        return
    span = budget.start(stage, detail)
    queue = budget.governor if stage in ("gateway_queue", "session_wait") else None
    if queue:
        queue.waiting(stage, 1)
    try:
        with parent_span(span):
            yield
    except BaseException as exc:
        outcome = "cancelled" if not isinstance(exc, Exception) else "timeout" if isinstance(exc, (TimeoutError, AdaptiveTimeout)) else "error"
        budget.stop(span, outcome)
        raise
    else:
        budget.stop(span)
    finally:
        if queue:
            slow = (budget.policy.mode == "enforce" and span is not None
                    and span.end is not None and span.outcome != "cancelled"
                    and span.end-span.start >= budget.policy.parallel_limits.target_ms)
            queue.waiting(stage, -1, slow=slow)


def admit_model():
    budget = current_budget()
    if budget is not None:
        budget.admit(phase="answer")


def admit_tool(name):
    budget = current_budget()
    if budget is not None and name in _READ_ONLY:
        budget.admit()


def timed_tool(name, role=None):
    if name == "task_dispatch":
        return timed("dispatch", role if role in ("search_agent", "trade_agent") else "task_dispatch")
    return timed("search" if name in {"product_search_tool", "category_insight_tool", "web_search_tool"} else "tool",
                 name if name in _DETAILS else "other_tool")


async def backoff(seconds, sleep, detail):
    budget = current_budget()
    if budget is not None:
        budget.admit(seconds * 1000 + 1, "recovery")
    with timed("retry", detail):
        await sleep(seconds)


async def trace_connection(request):
    """仅观察 HTTP 栈实际暴露的 TCP/TLS 边界，不保存 URL、请求头或异常内容。"""
    budget = current_budget()
    if budget is None:
        return
    previous = request.extensions.get("trace")
    spans = {}
    async def trace(event, info):
        if previous is not None:
            await previous(event, info)
        key, _, state = event.rpartition(".")
        kind = {"connection.connect_tcp": "tcp", "connection.start_tls": "tls"}.get(key)
        if kind and state == "started":
            spans[key] = budget.start("connect", kind)
        elif kind and state in {"complete", "failed"}:
            budget.stop(spans.pop(key, None), "ok" if state == "complete" else "error")
    request.extensions["trace"] = trace
