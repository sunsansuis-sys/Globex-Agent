"""开发档推理控制契约，真实 SDK、离线模型响应及本地商品目录。"""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agentscope.message import UserMsg, TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage
from agentscope.permission import PermissionBehavior
from agentscope.tool import ToolChoice

from app.application.agents.search_agent import SearchAgentFactory
from app.application.harness.agent_latency import ReplyBudget, current_reply, observe_search, simple_target
from app.application.harness.search_governance import search_turn
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.context_latency import LatencyMiddleware, latency_middlewares, _target
from app.infrastructure.context_usage import context_diagnostic_sink, context_call_kind
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.resilience import CircuitBreakerRegistry
from app.infrastructure.settings import load_settings
from app.infrastructure.throttle import GatewayThrottle
from scripts.eval.harness.contracts import load_suite
from tests.test_retrieval import _settings

OWNER = ("buyer", "session", 7)
QUESTION = "帮我推荐两款背包，预算300元，送到中国。"
SKU = "查 P1003-S1 的当前单价、库存和到手价，寄到中国。"
AGENT = SimpleNamespace(name="a", state=SimpleNamespace(has_awaiting_tool_calls=lambda name: False))


@pytest.fixture
def session():
    token = ShoppingContext.set(ShoppingContextSnapshot("session", "buyer", "zh-CN", "CNY", session_fence=7))
    try:
        yield
    finally:
        ShoppingContext.reset(token)


def test_configuration(monkeypatch):
    for env in ("SEARCH_PLANNER_ENABLED", "SEARCH_CONTROLLER_ENABLED", "AGENT_LATENCY_ENABLED"):
        monkeypatch.delenv(env, raising=False)
    disabled = load_settings(require_llm_key=False)
    assert not disabled.search_planning_active and not latency_middlewares(disabled, "main")
    monkeypatch.setenv("AGENT_LATENCY_ENABLED", "1")
    enabled = load_settings(require_llm_key=False)
    assert enabled.search_planning_active and not enabled.search_controller_enabled
    assert len(latency_middlewares(enabled, "main")) == 1
    strategies = load_suite()["strategies"]
    assert strategies["agent_latency"]["overrides"] == {
        **strategies["search_controller"]["overrides"], "agent_latency_enabled": True,
        "agent_latency_soft_ms": 8000, "agent_latency_rounds": 3}
    for args in [(0, 3), (1, 1), (True, 2)]:
        with pytest.raises(ValueError):
            LatencyMiddleware("main", *args)


@pytest.mark.parametrize("text", [
    "下单 P1003-S1 并核对库存", "推荐两款背包和耳机", "不要查 P1003-S1 库存",
    "推荐背包并记住我喜欢蓝色", "推荐两款背包，先给我表单", "查 P1003-S1 和 P1003-S2 当前价格",
    "比较之前的背包", "推荐背包，预算100元或200元", "查P1003-S1到手价",
    "推荐背包，核对航司行李政策", "推荐背包，送到中国或送到日本", "查P1003-S1价格后准备确认卡",
])
def test_mixed_tasks_never_narrow_tools(text):
    assert simple_target(text) is None


def test_request_identity_and_approval():
    user = UserMsg("buyer", QUESTION)
    assert _target(AGENT, [UserMsg("memory_hint", "偏好"), user], "main", OWNER)
    assert _target(AGENT, UserMsg("commerce_concierge", SKU), "search", OWNER).sku == "P1003-S1"
    assert not _target(AGENT, user, "trade", OWNER)
    assert not _target(AGENT, user, "main", ())
    assert not _target(AGENT, [user, user], "main", OWNER)
    assert not _target(AGENT, UserMsg("unknown", QUESTION), "main", OWNER)
    for source in ("selected_skill_reference", "trade_state"):
        assert not _target(AGENT, [UserMsg(source, "hint"), user], "main", OWNER)
    pending = SimpleNamespace(name="a", state=SimpleNamespace(has_awaiting_tool_calls=lambda _: True))
    assert not _target(pending, user, "main", OWNER)


def test_soft_limits_are_not_absolute_timeouts():
    state = ReplyBudget(OWNER, simple_target(QUESTION))
    state.next_round()
    assert state.choose(set(), 1, 3) == ("catalog", "single_target")
    state.results.append(("optional", "new"))
    state.next_round()
    assert state.choose({"old"}, 1, 2) == ("normal", "unverified")
    assert state.choose({"new"}, 60000, 3) == ("catalog", "retry")
    state.started -= 9
    assert state.choose({"new"}, 8000, 3) == ("clarify", "latency_budget")
    assert state.choose({"new"}, 60000, 2) == ("clarify", "round_budget")
    state.previous = [("required", "new"), ("enough", "other")]
    assert state.choose({"new", "other"}, 1, 2) == ("normal", "required_work")


def test_missing_parallel_result_and_ignored_terminal_choice():
    state = ReplyBudget(OWNER, simple_target(QUESTION))
    state.next_round()
    state.expected_results = 2
    state.results.append(("enough", "batch"))
    state.next_round()
    assert state.choose({"batch"}, 1, 2) == ("normal", "required_work")
    state.restricted = "answer"
    state.next_round()
    assert state.choose(set(), 1, 2) == ("clarify", "conclusion_retry")


@pytest.mark.parametrize("action", ["verify", "read_page", "correct", "increase_limit", "expand"])
def test_critical_actions_keep_tools_even_under_pressure(action):
    state = ReplyBudget(OWNER, simple_target(QUESTION))
    state.next_round()
    token = current_reply.set(state)
    try:
        spec = ProductSearchSpec(normalized_query="背包", ship_to="CN", price_max_major=300)
        observe_search((None, *OWNER), spec, plan={"action": action, "qualified": 0},
                       result={"result_ref": "batch", "hits": []})
        state.next_round()
        assert state.choose({"batch"}, 1, 2) == ("normal", "required_work")
    finally:
        current_reply.reset(token)


def test_unrelated_sku_cannot_conclude():
    state = ReplyBudget(OWNER, simple_target(SKU))
    state.next_round()
    token = current_reply.set(state)
    try:
        spec = ProductSearchSpec(normalized_query="", sku_id="P1003-S2", ship_to="CN")
        observe_search((None, *OWNER), spec, plan={"reason": "exact_checked"},
                       result={"result_ref": "batch", "hits": [{"default_sku_id": "P1003-S2"}]})
        state.next_round()
        assert state.choose({"batch"}, 1, 2) == ("normal", "required_work")
    finally:
        current_reply.reset(token)


def test_scope_mismatch_correction_and_consecutive_rejections():
    state = ReplyBudget(OWNER, simple_target(QUESTION))
    token = current_reply.set(state)
    spec = ProductSearchSpec(normalized_query="背包")
    try:
        state.next_round()
        for wrong in (("buyer", "session", 8), ("other", "session", 7), ("buyer", "other", 7)):
            observe_search((None, *wrong), spec, rejection="duplicate")
        assert not state.results
        for reason, expected in [("duplicate", "retry"), ("budget_mismatch", "required_work"),
                                 ("duplicate", "retry"), ("compare", "repeated_block"),
                                 ("destination_required", "clarification")]:
            observe_search((None, *OWNER), spec, rejection=reason)
            state.next_round()
            assert state.choose(set(), 60000, 10)[1] == expected
        state.active = False
        observe_search((None, *OWNER), spec, rejection="duplicate")
        assert not state.results
    finally:
        current_reply.reset(token)


async def test_mandatory_tool_choices_and_hidden_tools(session):
    mw = LatencyMiddleware("main", 10000, 3)
    state = ReplyBudget(OWNER, simple_target(QUESTION))
    state.next_round()
    token = current_reply.set(state)
    data = {"messages": [], "tools": [{"function": {"name": "product_search_tool"}}]}
    try:
        for choice in [ToolChoice(mode="none"), ToolChoice(mode="my_tool"), ToolChoice(mode="required")]:
            call = AsyncMock()
            await mw.on_model_call(AGENT, {**data, "tool_choice": choice}, call)
            call.assert_awaited_once_with()
        kind = context_call_kind.set("summary")
        try:
            call = AsyncMock()
            await mw.on_model_call(AGENT, data, call)
            call.assert_awaited_once_with()
        finally:
            context_call_kind.reset(kind)
        for mode, name in (("catalog", "task_dispatch"), ("answer", "product_search_tool"),
                           ("clarify", "create_order_tool")):
            state.restricted = mode
            call = AsyncMock()
            decision = await mw.on_check_permission(AGENT, {"tool_call": SimpleNamespace(name=name)}, call)
            assert decision.behavior == PermissionBehavior.DENY
            call.assert_not_called()
    finally:
        current_reply.reset(token)


async def test_parallel_nested_and_cancelled_replies(session):
    mw = LatencyMiddleware("main", 8000, 3)
    states = []
    async def run(question):
        async def downstream(**kwargs):
            state = current_reply.get()
            states.append(state)
            await asyncio.sleep(0)
            assert state is current_reply.get()
            async def child(**kwargs):
                assert current_reply.get() is not state and current_reply.get().target is None
                yield "child"
            assert [x async for x in mw.on_reply(AGENT, {"inputs": None}, child)] == ["child"]
            assert state is current_reply.get()
            if question == SKU:
                raise asyncio.CancelledError
            yield "done"
        try:
            return [x async for x in mw.on_reply(AGENT, {"inputs": UserMsg("buyer", question)}, downstream)]
        finally:
            assert current_reply.get() is None
    first, second = await asyncio.gather(run(QUESTION), run(SKU), return_exceptions=True)
    assert first == ["done"] and isinstance(second, asyncio.CancelledError)
    assert states[0] is not states[1] and all(not state.active for state in states)


@pytest.mark.parametrize("question,args", [
    (QUESTION, {"normalized_query": "背包", "product_type": "背包", "top_k": 8}),
    (SKU, {"sku_id": "P1003-S1"}),
])
async def test_sdk_live_catalog_then_conclude(tmp_path, monkeypatch, session, question, args):
    cfg = replace(_settings(tmp_path), llm_model="offline", llm_api_key="test",
                  llm_base_url="http://test/v1", search_controller_enabled=True,
                  context_strategy="layered", agent_latency_enabled=True)
    factory = SearchAgentFactory(cfg, CatalogSearchUseCase(InMemoryProductRepository(), hybrid_enabled=True),
        TradeEventBus(), None, CircuitBreakerRegistry(failure_threshold=3, reset_seconds=30), GatewayThrottle(3, 0))
    agent = factory.build()
    calls, events = [], []
    async def upstream(messages, tools, tool_choice, **kwargs):
        calls.append(([t["function"]["name"] for t in tools or []], getattr(tool_choice, "mode", None)))
        block = (ToolCallBlock(id="catalog", name="product_search_tool", input=json.dumps(args))
                 if len(calls) == 1 else TextBlock(text="已完成"))
        return ChatResponse(content=[block], is_last=True, usage=ChatUsage(input_tokens=24, output_tokens=10, time=.1))
    monkeypatch.setattr(agent.model, "_invoke_upstream", upstream)
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    observation = metrics.begin_request()
    sink = context_diagnostic_sink.set(events.append)
    try:
        with search_turn(request=question, owner=OWNER[:2]):
            reply = await agent.reply(UserMsg("buyer", question))
        assert reply.get_text_content() == "已完成"
    finally:
        context_diagnostic_sink.reset(sink)
        row = metrics.finish_request(observation)
        await agent.model.client.close()
    assert calls == [(["product_search_tool"], None), ([], "none")], (calls, events)
    assert [e["reason"] for e in events if e["type"] == "latency_decision"] == ["single_target", "sufficient"]
    rounds = [e for e in events if e["type"] == "agent_round"]
    assert [e["round"] for e in rounds] == [1, 2]
    assert row["reasoning_rounds"] == 2 and row["catalog_rounds"] == row["conclusion_rounds"] == 1
    assert registry.snapshot()["reasoning_rounds_p95"] == 2
    assert "globex_conclusion_rounds_total 1" in registry.prometheus()
    assert not any(m.name == "search_conclusion" for m in agent.state.context)
    assert not any("buyer" in str(e) for e in rounds)
