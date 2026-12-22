"""双网关只读调度。所有状态保存在共享配额组，不记录买家内容，也不额外发探测请求。"""
from __future__ import annotations

from dataclasses import dataclass
import math

from app.infrastructure.budget import current_tier, get_budget
from app.infrastructure.context_usage import context_call_kind, record_context_diagnostic
from app.infrastructure.model_counting import count_model_input, input_limits
from app.infrastructure.operational_metrics import observe_gateway


_READ_TOOLS = frozenset({"product_search_tool", "category_insight_tool", "conversation_fact_lookup",
                         "web_search_tool"})
_ANSWER_PATHS = frozenset({"sku_answer", "compare_answer", "clarify"})
_ROLES = ("primary", "backup")
_FRESH_SECONDS = 120
_FAILURE_HOLD = 20
_SWITCH_MARGIN = .04


def valid_price(price):
    return (isinstance(price, tuple) and len(price) == 2
            and all(type(v) in (float, int) and 0 <= v <= 1_000_000 and math.isfinite(v) for v in price))


def estimate_usd(price, inputs, outputs):
    """按配置的每百万 Token 线性报价估算，不替代实际账单。"""
    if not valid_price(price) or any(type(n) is not int or n < 0 for n in (inputs, outputs)):
        return None
    return (inputs * price[0] + outputs * price[1]) / 1_000_000


@dataclass(frozen=True)
class Workload:
    inputs: int
    outputs: int


async def workload_for(model, messages, tools, kwargs, backup_window):
    """固定会话模型，只有工具集完全只读或已确认的导购收尾才能主动调度。"""
    route = getattr(model, "_adaptive_route", None)
    if context_call_kind.get() != "business" or current_tier() != "main":
        return None
    if route and (route.path not in _ANSWER_PATHS | {"sku_catalog", "compare_catalog"}
                  or (route.allow_secondary and model._fallback is not None)):
        return None  # 优先保留已有的低成本模型选择
    if tools:
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if (not isinstance(function, dict) or tool.get("type") != "function"
                    or not isinstance(function.get("name"), str)
                    or function.get("name") not in _READ_TOOLS):
                return None
    elif not route or route.path not in _ANSWER_PATHS:
        return None
    runtime = model._globex_runtime or {}
    if runtime.get("thinking") == "on" or (model.extra_body or {}).get("enable_thinking"):
        return None
    try:
        tokens = await count_model_input(model, messages, tools)
        inputs = tokens["estimated_input_tokens"]
        outputs = min(int(n) for n in (
            kwargs.get("max_completion_tokens"), kwargs.get("max_tokens"), model.parameters.max_tokens or 8192,
            runtime.get("max_output_tokens"), route.output_cap if route else None,
            1024 if get_budget() is not None else None) if n is not None)
        limits = input_limits(model, outputs, window_cap=backup_window)
        if inputs > limits["input_budget"] or outputs < 1:
            return None
        return Workload(inputs, outputs)
    except (ValueError, TypeError, RuntimeError, OSError, OverflowError):
        return None


@dataclass
class Site:
    latency_ms: float | None = None
    failure_rate: float = 0
    successes: int = 0
    updated: float | None = None
    failed_at: float | None = None
    active: int = 0
    initialized: bool = False

    def expire(self, now):
        if self.updated is not None and now - self.updated >= _FRESH_SECONDS:
            self.latency_ms = self.updated = self.failed_at = None
            self.successes = 0
            self.failure_rate = 0

    def record(self, now, success, elapsed_ms):
        self.expire(now)
        self.updated = now
        self.failure_rate = .6 * self.failure_rate + .4 * (not success)
        if not success:
            self.failed_at = now
            return
        self.failed_at = None
        self.successes += 1
        if self.successes >= 2:
            self.initialized = True
        # 突然变慢时快速跟进；短暂的快速响应不会立刻抹去此前的慢样本。
        old = self.latency_ms
        self.latency_ms = elapsed_ms if old is None or elapsed_ms > 2 * old else .6 * old + .4 * elapsed_ms


class GatewayScheduler:
    """熔断优先，然后用健康度、排队至响应结束的延迟和本次报价比较两站。"""

    def __init__(self, primary, backup, backup_window):
        if any(price is not None and not valid_price(price) for price in (primary, backup)):
            raise ValueError("网关报价必须是两个有限非负数，单位为美元/百万 Token")
        self.prices = dict(zip(_ROLES, (primary, backup)))
        self.backup_window = backup_window
        self.sites = {role: Site() for role in _ROLES}
        self.preferred = "primary"
        self.refresh = None

    def begin(self, role, now):
        self.sites[role].active += 1
        return now

    def finish(self, role, started, now, event):
        site = self.sites[role]
        site.active -= 1
        if event not in {"failure", "opened", "recovered", "success"}:
            return
        success = event in {"recovered", "success"}
        elapsed = max(0, (now - started) * 1000)
        site.expire(now)
        if (success and site.latency_ms is not None and elapsed > max(500, site.latency_ms * 2)
                and self.preferred == role):
            self.refresh = "backup" if role == "primary" else "primary"
        site.record(now, success, elapsed)

    def order(self, circuits, workload, now):
        costs = {r: estimate_usd(self.prices[r], workload.inputs, workload.outputs) for r in _ROLES}
        for site in self.sites.values():
            site.expire(now)
        available = [r for r in _ROLES if not circuits[r].probing and circuits[r].until <= now]
        scores = {}
        if len(available) < 2:
            # 保留原始准入复核及跳过事件，不在调度层发放半开许可。
            choice, reason = (available[0] if available else None), "circuit"
        elif any(circuits[r].until for r in available):
            choice, reason = next(r for r in available if circuits[r].until), "probe"
        else:
            choice, reason, scores = self._rank(costs, now)
        record_context_diagnostic({
            "type": "gateway_schedule", "preferred": choice, "reason": reason,
            "estimated_input_tokens": workload.inputs, "output_cap": workload.outputs,
            "price_comparable": None not in costs.values(),
            "sites": {r: {"samples": s.successes, "active": s.active,
                          "failure_rate": round(s.failure_rate, 4),
                          "latency_ms": None if s.latency_ms is None else round(s.latency_ms, 2),
                          "estimated_usd": costs[r], "score": scores.get(r)}
                      for r, s in self.sites.items()},
        })
        if choice:
            observe_gateway(choice, "preferred")
        return _ROLES if choice != "backup" or reason == "circuit" else _ROLES[::-1]

    def _rank(self, costs, now):
        # 刚发生故障时优先使用另一站，价格再低也不能抵消近期失败。
        healthy = [r for r, s in self.sites.items()
                   if s.failed_at is None or now - s.failed_at >= _FAILURE_HOLD]
        if len(healthy) == 1:
            return healthy[0], "health", {}
        if self.refresh is not None:
            target, self.refresh = self.refresh, None
            if not self.sites[target].active:
                return target, "latency_shift", {}
        for role, site in self.sites.items():
            # 初次使用取两次成功样本。历史样本失效后只刷新一次，避免重复采样拉高尾延迟。
            if not site.initialized or not site.successes:
                other = "backup" if role == "primary" else "primary"
                if site.active:
                    return other, "sampling_busy", {}
                return role, "refresh" if site.initialized else "warmup", {}
        # 明显更慢时不能仅因价格低就持续分流，前提是快站的近期失败率也不更高。
        fast, slow = sorted(_ROLES, key=lambda r: self.sites[r].latency_ms)
        quick, delayed = self.sites[fast], self.sites[slow]
        if (delayed.latency_ms > max(quick.latency_ms * 1.5, quick.latency_ms + 100)
                and quick.failure_rate <= delayed.failure_rate):
            self.preferred = fast
            return fast, "latency_guard", {}
        # 以两站较大值做归一化。任何一站缺报价，双方均不使用费用项。
        slowest = max(100, *(s.latency_ms for s in self.sites.values()))
        maximum = max(costs.values()) if None not in costs.values() else None
        scores = {}
        for role, site in self.sites.items():
            loss = (.55 * site.failure_rate + .30 * site.latency_ms / slowest
                    + (.15 * costs[role] / maximum if maximum else 0))
            scores[role] = round(loss, 6)
        best = min(scores, key=scores.get)
        if scores[self.preferred] - scores[best] > _SWITCH_MARGIN:
            self.preferred = best
        return self.preferred, "score" if best == self.preferred else "hysteresis", scores
