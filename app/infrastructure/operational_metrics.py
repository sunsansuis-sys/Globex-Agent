# -*- coding: utf-8 -*-
"""进程内业务回合指标。只接收数值和白名单枚举，不采集对话、地址或身份。"""
from __future__ import annotations

from collections import Counter, deque
from copy import deepcopy
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
import math
from threading import Lock
from time import perf_counter
from typing import Any

from app.infrastructure.parallel_governor import ParallelGovernor
from app.infrastructure.gc_pressure import GCPressure
from app.application.harness.trace_storage import compact, expand, PackedRows

_TOOL_NAMES = {'product_search_tool', 'category_insight_tool', 'create_order_tool', 'query_order_tool',
               'cancel_order_tool', 'remember_preference_tool', 'landed_price_tool', 'web_search_tool',
               'lookup_strategy_memory_tool', 'load_agent_skill_tool'}
_STATUSES = {'success', 'error', 'cancelled', 'degraded'}
_BUCKETS = (100, 500, 1000, 5000, 15000, 30000, 60000, 120000)


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _tokens(value: Any) -> bool:
    return type(value) is int and value >= 0


def percentile(values: list[float], fraction: float = .95) -> float | None:
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


@dataclass
class RequestObservation:
    started: float = field(default_factory=perf_counter)
    input_tokens: int = 0
    output_tokens: int = 0
    model_calls: int = 0
    reasoning_rounds: int = 0
    reasoning_ms: int = 0
    catalog_rounds: int = 0
    conclusion_rounds: int = 0
    routed_secondary_attempts: int = 0
    routed_secondary_tokens_observed: int = 0
    routed_secondary_unknown: int = 0
    routed_recoveries: int = 0
    active_attempts: int = 0
    unknown_usage_calls: int = 0
    ttft_ms: list[float] = field(default_factory=list)
    model_elapsed_ms: list[float] = field(default_factory=list)
    tool_calls: int = 0
    tool_errors: int = 0
    fallbacks: int = 0
    cost_usd: float = 0
    unknown_cost_calls: int = 0
    finished: bool = False
    token: Token | None = field(default=None, repr=False)


_current: ContextVar[RequestObservation | None] = ContextVar('globex_operational_metrics', default=None)


class MetricsRegistry:
    """有界样本用于滚动告警；计数器和直方图自进程启动累计。多 worker 需采集端聚合。"""
    def __init__(self, window_size: int = 1000):
        self.parallel_governor = ParallelGovernor()
        self.gc_pressure = GCPressure()
        self._lock = Lock()
        self.counters: Counter = Counter()
        self.histogram: Counter = Counter()
        self.samples: deque = deque(maxlen=window_size)
        self._memory_readers = set()
        self._memory_success = deque(maxlen=128)
        self.policy_drift = None

    def track_memory(self, owner, enabled):
        with self._lock:
            if enabled:
                self._memory_readers.add(owner)
            else:
                self._memory_readers.discard(owner)
                if not self._memory_readers:
                    self._memory_success.clear()

    def memory_latency(self):
        with self._lock:
            now = perf_counter()
            values = [ms for stamp, ms in self._memory_success if 0 <= now - stamp < 60]
        return len(values), percentile(values) if len(values) >= 8 else None

    def record(self, result: dict) -> None:
        with self._lock:
            self.samples.append(dict(result))
            if self._memory_readers and result["status"] == "success" and _number(result.get("elapsed_ms")):
                self._memory_success.append((perf_counter(), result["elapsed_ms"]))
            latency = result.get("latency")
            if latency:
                if "gc_pressure" in latency:
                    self.counters["gc_observed_turns_total", ""] += 1
                    self.counters["gc_full_turns_total", ""] += int(latency["gc_pressure"]["full"] > 0)
                if isinstance(latency.get("timeline"), PackedRows):
                    self.counters["compact_timeline_turns_total", ""] += 1
                health = latency.get("loop_health")
                if health:
                    self.counters["loop_observed_total", ""] += 1
                    self.counters["loop_stalled_turns_total", ""] += int(health["stalls"] > 0)
                    self.counters["loop_offloaded_total", ""] += health["offloaded"]
                self.counters["latency_observed_total", ""] += 1
                self.counters["latency_exhausted_total", ""] += int(latency["exhausted"])
                self.counters["latency_rejected_total", ""] += latency["rejected"]
                allocation = latency.get("allocation")
                if allocation:
                    self.counters["dynamic_budget_" + allocation["kind"] + "_total", ""] += 1
                degradation = latency.get("degradation")
                if degradation and degradation["applied"]:
                    self.counters["graceful_" + degradation["mode"] + "_total", ""] += 1
                for decision in latency.get("decisions", ()):
                    if decision["outcome"] == "timeout":
                        self.counters["adaptive_timeout_" + decision["stage"] + "_total", ""] += 1
                if latency["slow"]:
                    self.counters["slow_" + latency["dominant_stage"] + "_total", ""] += 1
                for stage, elapsed in latency["stage_ms"].items():
                    self.counters["latency_" + stage + "_ms_sum", ""] += elapsed
            self.counters['requests_total', result['status']] += 1
            self.counters['request_duration_ms_sum', ''] += result['elapsed_ms']
            for bound in _BUCKETS:
                if result['elapsed_ms'] <= bound:
                    self.histogram[bound] += 1
            for key in ('model_calls', 'unknown_usage_calls', 'tool_calls', 'tool_errors', 'fallbacks', 'unknown_cost_calls'):
                self.counters[key + '_total', ''] += result[key]
            self.counters['input_tokens_observed_total', ''] += result['observed_input_tokens']
            self.counters['output_tokens_observed_total', ''] += result['observed_output_tokens']
            if result.get('reasoning_rounds'):
                for key in ('reasoning_rounds', 'catalog_rounds', 'conclusion_rounds'):
                    self.counters[key + '_total', ''] += result[key]
                self.counters['reasoning_duration_ms_sum', ''] += result['reasoning_ms']
            if result.get('routed_secondary_attempts'):
                for key in ('routed_secondary_attempts', 'routed_secondary_tokens_observed',
                            'routed_secondary_unknown', 'routed_recoveries'):
                    self.counters[key + '_total', ''] += result[key]

        # 漂移窗口独立同步，避免在主指标锁内排序、比较。
        drift = self.policy_drift
        if drift is not None:
            drift.record(result)

    def snapshot(self) -> dict:
        with self._lock:
            rows = list(self.samples)
            total = len(rows)
            return {'scope': 'process_local_business_turns', 'window_count': total,
                    'latency_p95_ms': percentile([row['elapsed_ms'] for row in rows]),
                    'reasoning_rounds_p95': percentile([row['reasoning_rounds'] for row in rows
                                                        if row.get('reasoning_rounds')]),
                    'error_rate': sum(row['status'] == 'error' for row in rows) / total if total else None,
                    'cancel_rate': sum(row['status'] == 'cancelled' for row in rows) / total if total else None,
                    'fallback_rate': sum(row['fallbacks'] > 0 for row in rows) / total if total else None,
                    'usage_unknown_rate': sum(row['unknown_usage_calls'] > 0 for row in rows) / total if total else None}

    def latency_report(self, limit=20, *, include_slowest=True):
        """只读内部接口。保留失败与取消，另给成功口径，避免快速失败降低成功 P95。"""
        with self._lock:
            recent = [r for r in self.samples if "latency" in r]
            rows = [(r["status"], r["latency"]) for r in recent]
        durations = [r["elapsed_ms"] for _, r in rows]
        success = [r["elapsed_ms"] for status, r in rows if status == "success"]
        slow = [(status, r) for status, r in rows if r["slow"]]
        if include_slowest:
            slow.sort(key=lambda pair: pair[1]["elapsed_ms"], reverse=True)
        stages = Counter()
        for _, row in rows:
            stages.update(row["stage_ms"])
        def distribution(values):
            return {f"p{n}_ms": percentile(values, n/100) for n in (50, 95, 99)}
        adaptive = {}
        allocations = {}
        for status, row in rows:
            plan = row.get("allocation")
            if plan:
                allocations.setdefault(plan["kind"], []).append((status, row))

        def allocation_summary(group):
            plans = [row["allocation"] for _, row in group]
            return {"count": len(group), "by_status": dict(Counter(s for s, _ in group)),
                    "applied": sum(d["applied"] for d in plans),
                    "capped": sum(d["capped"] for d in plans),
                    "warm": sum(d["predicted_ms"] is not None for d in plans),
                    "would_exhaust": sum(d["would_exhaust"] for d in plans),
                    "expired_before_decision": sum(d["expired_before_decision"] for d in plans),
                    "exhausted": sum(r["exhausted"] for _, r in group),
                    "proposed": distribution([d["proposed_ms"] for d in plans]),
                    "effective": distribution([r["budget_ms"] for _, r in group]),
                    "success": distribution([r["elapsed_ms"] for s, r in group if s == "success"])}
        graceful = [row["degradation"] for _, row in rows if "degradation" in row]
        observed = {}
        for sample in recent:
            d = sample.get("latency", {}).get("degradation")
            if not d or not d.get("decision_count"):
                continue
            group = (d["kind"], sample["latency"]["mode"], d["mode"])
            observed.setdefault(group, []).append(sample)
        def outcomes(key, group):
            kind, mode, action = key
            complete = all(r["usage_complete"] for r in group)
            priced = all(r["cost_usd"] is not None for r in group)
            return {"kind": kind, "mode": mode, "action": action, "count": len(group),
                    "by_status": dict(Counter(r["status"] for r in group)),
                    "model_calls": sum(r["model_calls"] for r in group),
                    "tokens": sum(r["input_tokens"] + r["output_tokens"] for r in group) if complete else None,
                    "cost_usd": sum(r["cost_usd"] for r in group) if priced else None,
                    "elapsed": distribution([r["latency"]["elapsed_ms"] for r in group]),
                    "shadow_changes": sum(r["latency"]["degradation"]["shadow_changes"] for r in group)}
        for _, row in rows:
            for d in row.get("decisions", ()):
                adaptive.setdefault(d["stage"], []).append(d)
        def summarize(events):
            warm = [e for e in events if e["predicted_ms"] is not None]
            errors = [abs(e["predicted_ms"] - e["elapsed_ms"]) for e in warm if e["outcome"] == "ok"]
            return {"count": len(events), "warm": len(warm),
                    "outcomes": dict(Counter(e["outcome"] for e in events)),
                    "would_reject": sum(e.get("would_reject", False) for e in events),
                    "would_timeout": sum(e["would_timeout"] for e in events),
                    "limits": distribution([e["limit_ms"] for e in events]),
                    "absolute_error": distribution(errors), "error_samples": len(errors)}
        from app.application.harness.critical_path import summarize_paths
        from app.application.harness.parallel_learning import rolling_report
        from app.infrastructure.loop_health import summarize as summarize_loop
        load = self.parallel_governor.snapshot()
        if load:
            load["learning"] = rolling_report(rows, load["profile"])
        drift = self.policy_drift
        return {"scope": "process_local_business_turns", "window_capacity": self.samples.maxlen,
                **({"policy_drift":drift.snapshot()} if drift is not None else {}),
                "critical_path": deepcopy(summarize_paths(rows, distribution, limit)),
                "parallel_load": load,
                "loop_health": summarize_loop(rows, percentile),
                "gc_pressure": self.gc_pressure.report(rows, percentile),
                "adaptive": {k: summarize(v) for k, v in adaptive.items()},
                "dynamic_budget": {kind: allocation_summary(group) for kind, group in allocations.items()},
                "graceful": {"eligible": len(graceful),
                             "observed": [outcomes(k, g) for k, g in sorted(observed.items())],
                             "benefit_confirmed": False,
                             "modes": dict(Counter(d["mode"] for d in graceful)),
                             "reasons": dict(Counter(d["reason"] for d in graceful if d["applied"])),
                             "would_compact": sum(d["would_compact"] for d in graceful),
                             "would_fallback": sum(d["would_fallback"] for d in graceful),
                             "preview": distribution([d["preview_ms"] for d in graceful if d["preview_ms"] is not None])},
                "dropped_decisions": sum(r.get("dropped_decisions", 0) for _, r in rows),
                "observed": len(rows), "by_status": dict(Counter(s for s, _ in rows)),
                "all": distribution(durations), "success": distribution(success),
                "ttft": distribution([t for _, r in rows for t in r["ttft_ms"]]),
                "slow_count": len(slow), "slow_causes": dict(Counter(r["cause"] for _, r in slow)),
                "exhausted_count": sum(r["exhausted"] for _, r in rows),
                "rejected_count": sum(r["rejected"] for _, r in rows),
                "failovers": sum(r["failovers"] for _, r in rows),
                "stage_ms": dict(stages),
                "slowest": [{"status": status, **deepcopy(expand(r))} for status, r in slow[:limit]] if include_slowest else []}

    def prometheus(self) -> str:
        load = self.parallel_governor.snapshot()
        monitor = self.policy_drift
        drift = monitor.snapshot() if monitor is not None else None
        with self._lock:
            lines = ['# 业务回合指标；进程内累计，不是 HTTP 请求或跨 worker 聚合。']
            if drift:
                lines.append(f'globex_policy_drift_active {len(drift["active"])}')
                lines.append(f'globex_policy_drift_stale {int(drift["status"] == "stale")}')
                for key in ("windows", "alarms", "recoveries", "invalid", "expired"):
                    lines.append(f'globex_policy_drift_{key}_total {drift["counts"].get(key, 0)}')
            if load:
                for key in ("turns", "active", "limit", "ceiling", "peak", "cooldown_ms"):
                    lines.append(f'globex_parallel_{key} {load[key]}')
                for stage, count in load["waiting"].items():
                    lines.append(f'globex_parallel_waiting{{stage="{stage}"}} {count}')
                for category in ("decisions", "shadow", "outcomes", "adjustments"):
                    for key, count in sorted(load[category].items()):
                        lines.append(f'globex_parallel_{category}_total{{reason="{key}"}} {count}')
            for (name, status), value in sorted(self.counters.items()):
                label = '{status="' + status + '"}' if status else ''
                lines.append(f'globex_{name}{label} {value}')
            total = sum(value for (name, _), value in self.counters.items() if name == 'requests_total')
            for bound in _BUCKETS:
                lines.append(f'globex_request_duration_ms_bucket{{le="{bound}"}} {self.histogram[bound]}')
            lines.extend([f'globex_request_duration_ms_bucket{{le="+Inf"}} {total}', f'globex_request_duration_ms_count {total}'])
            return '\n'.join(lines) + '\n'

    def alerts(self, *, minimum_samples: int = 20, latency_p95_ms: float = 60000,
               error_rate: float = .05, fallback_rate: float = .1) -> list[dict]:
        snapshot = self.snapshot()
        if snapshot['window_count'] < minimum_samples:
            return []
        limits = {'latency_p95_ms': latency_p95_ms, 'error_rate': error_rate, 'fallback_rate': fallback_rate}
        alerts = [{'name': key, 'actual': snapshot[key], 'threshold': limit, 'window_count': snapshot['window_count'],
                 'scope': snapshot['scope']} for key, limit in limits.items() if snapshot[key] is not None and snapshot[key] > limit]
        monitor = self.policy_drift
        if monitor is not None:
            report = monitor.snapshot()
            alerts.extend(dict(name="policy_drift_"+item["metric"], actual=item["after"],
                               threshold=item["threshold"], group=item["group"], state=item["state"],
                               window_count=report["window"], scope=snapshot["scope"])
                          for item in report["active"])
        return alerts


registry = MetricsRegistry()


def begin_request() -> RequestObservation:
    observation = RequestObservation()
    observation.token = _current.set(observation)
    return observation


def observe_reasoning(elapsed_ms: int, mode: str) -> None:
    """一次 SDK 推理迭代可含多次网关请求。并发子任务按工作量累加，不等于墙钟耗时。"""
    observation = _current.get()
    if observation is None or observation.finished or not _tokens(elapsed_ms):
        return
    observation.reasoning_rounds += 1
    observation.reasoning_ms += elapsed_ms
    observation.catalog_rounds += int(mode == 'catalog')
    observation.conclusion_rounds += int(mode in {'answer', 'clarify'})


def observe_routed_attempt(*, recovery: bool = False) -> None:
    observation = _current.get()
    if observation and not observation.finished:
        if recovery:
            observation.routed_recoveries += 1
        else:
            observation.routed_secondary_attempts += 1
            observation.routed_secondary_unknown += 1


def observe_routed_usage(total: int | None) -> None:
    observation = _current.get()
    if (observation and not observation.finished and observation.routed_secondary_unknown
            and _tokens(total)):
        observation.routed_secondary_tokens_observed += total
        observation.routed_secondary_unknown -= 1


def observe_model_started() -> None:
    """真实开始请求时登记未结算 attempt，覆盖取消后后台晚清理的生命周期。"""
    observation = _current.get()
    if observation is not None and not observation.finished:
        observation.active_attempts += 1


def observe_model(*, input_tokens: int | None, output_tokens: int | None, ttft_ms: float | None = None,
                  elapsed_ms: float | None = None, cost_usd: float | None = None) -> None:
    """每个真实上游 attempt 仅结算一次；未知 usage/cost 不按零成本冒充完整统计。"""
    observation = _current.get()
    if observation is None or observation.finished:
        return
    observation.model_calls += 1
    observation.active_attempts = max(0, observation.active_attempts - 1)
    if _tokens(input_tokens) and _tokens(output_tokens):
        observation.input_tokens += input_tokens
        observation.output_tokens += output_tokens
    else:
        observation.unknown_usage_calls += 1
    if _number(ttft_ms):
        observation.ttft_ms.append(float(ttft_ms))
    if _number(elapsed_ms):
        observation.model_elapsed_ms.append(float(elapsed_ms))
    if _number(cost_usd):
        observation.cost_usd += cost_usd
    else:
        observation.unknown_cost_calls += 1


def observe_event(event_type: str, payload: Any) -> None:
    observation = _current.get()
    if observation is None or observation.finished or not isinstance(payload, dict):
        return
    if event_type == 'tool.result':
        # 只读取工具名和结构化失败位；不保存 arguments/result/error 自由文本。
        tool = payload.get('tool') or payload.get('tool_name') or payload.get('name')
        if isinstance(tool, str) and tool in _TOOL_NAMES:
            observation.tool_calls += 1
            observation.tool_errors += int(bool(payload.get('error')) or payload.get('success') is False or payload.get('ok') is False)
    elif event_type == 'model.fallback':
        observation.fallbacks += 1


def finish_request(observation: RequestObservation, status: str = 'success', *, latency=None) -> dict:
    if status not in _STATUSES:
        raise ValueError('未知业务回合状态')
    if observation.finished:
        raise ValueError('业务回合指标不能重复结算')
    observation.finished = True
    if observation.token is not None:
        _current.reset(observation.token)
    unknown_usage = observation.unknown_usage_calls + observation.active_attempts
    unknown_cost = observation.unknown_cost_calls + observation.active_attempts
    complete = unknown_usage == 0
    result = {'status': status, 'elapsed_ms': (perf_counter() - observation.started) * 1000,
              'model_calls': observation.model_calls + observation.active_attempts, 'input_tokens': observation.input_tokens if complete else None,
              'output_tokens': observation.output_tokens if complete else None,
              'observed_input_tokens': observation.input_tokens, 'observed_output_tokens': observation.output_tokens,
              'unknown_usage_calls': unknown_usage, 'active_attempts_at_finish': observation.active_attempts, 'usage_complete': complete,
              'ttft_p95_ms': percentile(observation.ttft_ms), 'model_elapsed_ms': sum(observation.model_elapsed_ms),
              'tool_calls': observation.tool_calls, 'tool_errors': observation.tool_errors, 'fallbacks': observation.fallbacks,
              'cost_usd': observation.cost_usd if unknown_cost == 0 else None,
              'unknown_cost_calls': unknown_cost}
    if observation.reasoning_rounds:
        result.update(reasoning_rounds=observation.reasoning_rounds, reasoning_ms=observation.reasoning_ms,
                      catalog_rounds=observation.catalog_rounds, conclusion_rounds=observation.conclusion_rounds)
    if observation.routed_secondary_attempts:
        result.update(routed_secondary_attempts=observation.routed_secondary_attempts,
                      routed_secondary_tokens_observed=observation.routed_secondary_tokens_observed,
                      routed_secondary_unknown=observation.routed_secondary_unknown,
                      routed_recoveries=observation.routed_recoveries)
    if latency is not None:
        # 回合预测只使用真实调用且完整结束的样本，缓存命中、取消和降级均不能压低预测。
        learn = (status == "success" and observation.model_calls > 0 and not observation.active_attempts
                 and not observation.fallbacks and not observation.tool_errors and not observation.unknown_usage_calls)
        result["latency"] = latency.finish(learn_turn=learn)
        if latency.policy.compact_timeline:
            compact(result["latency"])
    registry.record(result)
    if latency is not None:
        # 外发回合摘要不包含内部时间线与网关细节。
        result["latency"] = {k: result["latency"][k] for k in
                             ("trace_id", "elapsed_ms", "budget_ms", "remaining_ms", "exhausted",
                              "slow", "cause", "overrun_ms", "rejected")}
    return result


def observe_gateway(gateway: str, event: str) -> None:
    """只暴露固定的角色和状态，不暴露地址、账号或异常信息。"""
    if gateway not in {"primary", "backup"} or event not in {
        "success", "failure", "opened", "probe", "recovered", "skipped", "selected", "neutral", "stale", "preferred"
    }:
        return
    from app.infrastructure.latency_budget import current_budget
    budget = current_budget()
    if (budget and budget.governor and budget.policy.mode == "enforce" and budget.finished is None):
        budget.governor.gateway(event, budget.policy.parallel_limits)
    with registry._lock:
        registry.counters[f"gateway_{gateway}_{event}_total", ""] += 1


def observe_queue(event: str, *, elapsed_ms: float | None = None, count: int = 1) -> None:
    """队列事件独立累计；未知枚举/无效计数忽略，绝不以任务或买家身份作标签。"""
    if event not in {'enqueued', 'started', 'retried', 'completed', 'failed', 'dead_lettered', 'archived', 'deleted'} or not _tokens(count):
        return
    with registry._lock:
        registry.counters[f'queue_{event}_total', ''] += count
        if _number(elapsed_ms):
            registry.counters['queue_processing_duration_ms_sum', ''] += elapsed_ms
            registry.counters['queue_processing_duration_ms_count', ''] += 1
