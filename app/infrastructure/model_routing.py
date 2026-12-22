"""受限的模型选择。复用会话已绑定的备用客户端，不访问模型目录或临时创建连接。"""
from __future__ import annotations

from dataclasses import dataclass

from app.infrastructure.budget import current_tier
from app.infrastructure.model_counting import count_model_input, input_limits


@dataclass(frozen=True)
class Selection:
    output_cap: int | None
    secondary: bool
    reason: str


def _limit(model, cap):
    runtime = getattr(model, "_globex_runtime", None) or {}
    return min(cap, getattr(model.parameters, "max_tokens", None) or cap, runtime.get("max_output_tokens") or cap)


def _eligible(primary, secondary):
    if secondary is None or secondary.model == primary.model:
        return "no_secondary"
    if str(secondary.client.base_url) != str(primary.client.base_url):
        return "different_gateway"
    runtime = primary._globex_runtime
    alternative = secondary._globex_runtime
    if runtime or alternative:
        # 仅使用当前部署迁移出的既有主备对。自定义或用户指定的其它模型不参与自动切换。
        if not runtime or not alternative or (runtime.get("profile_id"), alternative.get("profile_id")) != (
                "current-gateway", "current-fallback"):
            return "pinned_profile"
        expected = runtime.get("fallback") or {}
        if (not alternative.get("fingerprint") or expected.get("fingerprint") != alternative["fingerprint"]
                or runtime.get("quota_group") != alternative.get("quota_group")
                or alternative.get("thinking") != runtime.get("thinking")):
            return "profile_mismatch"
    return None


async def select_model(model, route, messages, tools, kwargs):
    runtime = model._globex_runtime or {}
    if runtime and runtime.get("profile_id") not in {"current-gateway", "gateway-ha-backup"}:
        return Selection(None, False, "pinned_profile")
    if runtime.get("thinking") == "on" or (getattr(model, "extra_body", None) or {}).get("enable_thinking"):
        return Selection(None, False, "explicit_thinking")
    cap = _limit(model, route.output_cap)
    for key in ("max_tokens", "max_completion_tokens"):
        if kwargs.get(key) is not None:
            cap = min(cap, int(kwargs[key]))
    if current_tier() != "main":
        return Selection(cap, False, "global_budget")
    if not route.allow_secondary:
        return Selection(cap, False, "primary_step")
    alternate = model._fallback
    reason = _eligible(model, alternate)
    if reason:
        return Selection(cap, False, reason)
    secondary_cap = _limit(alternate, cap)
    # 容量检查在预留、起算和发出请求之前完成，估算失败时保留原模型。
    try:
        tokens = await count_model_input(alternate, messages, tools)
        available = input_limits(alternate, secondary_cap)["input_budget"]
    except (ValueError, TypeError, RuntimeError, OSError):
        return Selection(cap, False, "counter_unavailable")
    if tokens["estimated_input_tokens"] > min(available, 16384):
        return Selection(cap, False, "secondary_capacity")
    return Selection(secondary_cap, True, "simple_read")
