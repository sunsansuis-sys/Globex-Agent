"""AgentScope 推理轮次适配。工具可见范围只在单次模型请求生效，禁止修改原工具集。"""
from __future__ import annotations

import time
from copy import copy

from agentscope.message import SystemMsg, TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import ToolChoice

from app.application.harness.agent_latency import ReplyBudget, current_reply, simple_target
from app.application.harness.adaptive_routing import plan_route
from app.infrastructure.context import ShoppingContext
from app.infrastructure.context_governance import blocks, read_output
from app.infrastructure.context_usage import context_call_kind, record_context_diagnostic
from app.infrastructure.operational_metrics import observe_reasoning


def latency_middlewares(settings, role):
    if not (settings.agent_latency_enabled or settings.adaptive_routing_enabled):
        return []
    return [LatencyMiddleware(role, settings.agent_latency_soft_ms, settings.agent_latency_rounds,
                              adaptive=settings.adaptive_routing_enabled)]


def _owner():
    ctx = ShoppingContext.current()
    if ctx and ctx.buyer_id and ctx.shopping_session_id:
        return (ctx.buyer_id, ctx.shopping_session_id, ctx.session_fence)
    return ()


def _target(agent, inputs, role, owner):
    if not owner or role == "trade" or agent.state.has_awaiting_tool_calls(agent.name):
        return None
    rows = inputs if isinstance(inputs, list) else [inputs]
    requests = []
    for msg in rows:
        if getattr(msg, "role", None) != "user":
            return None
        if msg.name == owner[0] or (role == "search" and msg.name == "commerce_concierge"):
            requests.append(msg)
        elif msg.name not in {"memory_hint", "candidate_state", "personal_skill_catalog"}:
            return None
    if len(requests) == 1:
        parts = requests[0].get_content_blocks()
        if len(parts) == 1 and isinstance(parts[0], TextBlock):
            return simple_target(parts[0].text)
    return None


def _visible(messages, previous):
    refs = {ref for _, ref in previous if ref}
    if not refs:
        return set()
    # 必须仍有本次工具的完整、成功、可见观察。旧引用或裁剪后的占位不能收尾。
    found = set()
    for _, block in blocks(reversed(messages)):
        if block.name != "product_search_tool" or block.state != ToolResultState.SUCCESS:
            continue
        data = read_output(block)
        if data and data.get("search_plan") and isinstance(data.get("hits"), list):
            ref = data.get("result_ref")
            if isinstance(ref, str) and ref in refs:
                found.add(ref)
            if found == refs:
                break
    return found


class LatencyMiddleware(MiddlewareBase):
    def __init__(self, role, soft_ms, rounds, *, adaptive=False):
        if type(soft_ms) is not int or soft_ms <= 0 or type(rounds) is not int or rounds < 2:
            raise ValueError("推理时间预算必须为正整数，轮次预算至少包含取证和回答两轮")
        self.role, self.soft_ms, self.rounds = role, soft_ms, rounds
        self.adaptive = adaptive

    async def on_reply(self, agent, input_kwargs, next_handler):
        owner = _owner()
        target = None if input_kwargs.get("structured_schema") else _target(
            agent, input_kwargs.get("inputs"), self.role, owner)
        state = ReplyBudget(owner, target)
        if self.adaptive:
            route = plan_route(self.role, target, "catalog")
            record_context_diagnostic({"type": "routing_task", "role": self.role,
                                       "complexity": route.complexity, "path": route.path})
        token = current_reply.set(state)
        try:
            async for item in next_handler(**input_kwargs):
                yield item
        finally:
            state.active = False
            current_reply.reset(token)

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        state = current_reply.get()
        if state and state.active:
            state.next_round()
        started = time.monotonic()
        try:
            async for item in next_handler(**input_kwargs):
                yield item
        finally:
            if state and state.active:
                elapsed = round((time.monotonic() - started) * 1000)
                observe_reasoning(elapsed, state.restricted)
                record_context_diagnostic({"type": "agent_round", "role": self.role,
                    "round": state.rounds, "elapsed_ms": elapsed, "reply_elapsed_ms": state.elapsed_ms(),
                    "mode": state.restricted or "normal"})

    async def on_model_call(self, agent, input_kwargs, next_handler):
        state = current_reply.get()
        if (not state or not state.active or not state.target or not state.rounds
                or context_call_kind.get() != "business"):
            return await next_handler()
        state.restricted = ""
        choice = input_kwargs.get("tool_choice")
        if (state.owner != _owner() or agent.state.has_awaiting_tool_calls(agent.name)
                or (choice is not None and (choice.mode != "auto" or choice.tools is not None))):
            return await next_handler()
        tools = input_kwargs.get("tools") or []
        product = [t for t in tools if t.get("function", {}).get("name") == "product_search_tool"]
        if not product:
            return await next_handler()
        messages = input_kwargs["messages"]
        mode, reason = state.choose(_visible(messages, state.previous), self.soft_ms, self.rounds)
        record_context_diagnostic({"type": "latency_decision", "role": self.role, "round": state.rounds,
            "mode": mode, "reason": reason, "elapsed_ms": state.elapsed_ms(),
            "soft_ms": self.soft_ms, "round_budget": self.rounds})
        if mode == "normal":
            return await next_handler()
        state.restricted = mode
        overrides = {}
        if self.adaptive:
            # 浅副本复用客户端、配额和计量，不改会话绑定、原生参数或其它并发请求。
            route = plan_route(self.role, state.target, mode)
            if route.output_cap is not None:
                model = copy(input_kwargs["current_model"])
                model._adaptive_route = route
                overrides["current_model"] = model
        if mode == "catalog":
            return await next_handler(tools=product, **overrides)
        instruction = ("本轮目录取证已足，请仅按本轮可见的已核实信息简洁回答。"
                       if mode == "answer" else
                       "停止本轮检索，仅列出已核实的部分，明确缺口并向买家澄清。不得声称全库无货。")
        return await next_handler(tools=[], tool_choice=ToolChoice(mode="none"), **overrides,
            messages=[*messages, SystemMsg("search_conclusion", instruction + "不猜测缺失字段，不执行交易。")])

    async def on_check_permission(self, agent, input_kwargs, next_handler):
        # 供应商若忽略 tools 或 tool_choice，仍不能执行已收起的工具。
        state = current_reply.get()
        if state and state.active and state.restricted:
            if (state.owner != _owner() or state.restricted != "catalog"
                    or input_kwargs["tool_call"].name != "product_search_tool"):
                return PermissionDecision(behavior=PermissionBehavior.DENY,
                                          message="当前只读导购阶段未开放此调用，请按已核实的证据回答。")
        if (state and state.active and state.target
                and input_kwargs["tool_call"].name == "product_search_tool"):
            state.expected_results += 1
        return await next_handler(**input_kwargs)
