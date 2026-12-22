"""真实 AgentScope 流程与内存商品库，不连接外部模型。"""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ag_ui.core import RunAgentInput
from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from app.application.agents.ag_ui_adapter import AGUIRunAdapter
from app.application.agents.orchestrator import MainAgentOrchestrator, SubmitIntentInput
from app.application.agents.search_agent import SearchAgentFactory
from app.application.harness.graceful_degradation import current_reply, graceful_scope
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.context_governance import ContextAwareAgent
from app.infrastructure.eventbus import TradeEventBus, observe_run_events
from app.infrastructure.gateway_ha import GatewayUnavailable
from app.infrastructure.latency_budget import AdaptiveTimeout, LatencyPolicy, current_budget, latency_scope
from app.infrastructure.latency_predictor import LatencyPredictor
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.resilience import CircuitBreakerRegistry
from app.infrastructure.settings import load_settings
from app.infrastructure.throttle import GatewayThrottle
from tests.test_ag_ui import Sessions, EmptyPreferences, request_data
from tests.test_harness_latency_budget import Clock
from tests.test_harness_search_planner import SPEC
from tests.test_retrieval import _settings

INTENT = SubmitIntentInput("session-test", "buyer-test", "zh-CN", "CNY", "帮我推荐两款背包，送到中国。")
POLICY = LatencyPolicy("enforce", graceful_enabled=True)
OWNER = ShoppingContextSnapshot("session-test", "buyer-test", "zh-CN", "CNY")


@pytest.fixture
def owner():
    token = ShoppingContext.set(OWNER)
    try:
        yield
    finally:
        ShoppingContext.reset(token)


def test_default_and_config(monkeypatch):
    monkeypatch.delenv("LATENCY_GRACEFUL_ENABLED", raising=False)
    assert not load_settings(require_llm_key=False).latency_policy.graceful_enabled
    monkeypatch.setenv("LATENCY_GRACEFUL_ENABLED", "1")
    assert load_settings(require_llm_key=False).latency_policy.graceful_enabled
    with pytest.raises(ValueError):
        LatencyPolicy(graceful_enabled="yes")


@pytest.mark.parametrize("intent,trade", [
    (replace(INTENT, raw_query="帮我买一款背包"), False),
    (replace(INTENT, raw_query="查 P1003-S1 的库存"), False),
    (replace(INTENT, raw_query="第二个"), False),
    (replace(INTENT, raw_query="推荐两款背包，取消订单"), False),
    (replace(INTENT, buyer_id="other"), False),
    (replace(INTENT, confirmations=({"approval": True},)), False),
    (replace(INTENT, selected_skill=object()), False),
    (INTENT, True),
])
def test_fail_closed(owner, intent, trade):
    with latency_scope(POLICY), graceful_scope(None, intent, TradeEventBus(), trade) as state:
        assert state is None and current_reply() is None


@pytest.fixture
async def catalog():
    return await CatalogSearchUseCase(InMemoryProductRepository(), hybrid_enabled=True).execute(SPEC)


def invoke(bus):
    bus.publish("session-test", "tool.invoke", {"tool": "product_search_tool"})


@pytest.mark.parametrize("issue", ["stock", "currency", "quote", "type", "missing", "budget", "page", "exact"])
async def test_invalid_evidence_never_inherits_previous_batch(owner, catalog, issue):
    bus = TradeEventBus()
    with latency_scope(POLICY), graceful_scope(None, INTENT, bus, False) as state, observe_run_events(state.observe):
        invoke(bus)
        state.accept(SPEC, catalog, None)
        assert state.lines
        invoke(bus)
        spec = SPEC
        hit = catalog["hits"][0]
        catalog["hits"] = [hit]
        if issue == "stock":
            hit["eligible_sku_ids"] = []
        elif issue == "currency":
            hit["currency"] = "USD"
        elif issue == "quote":
            hit["landed_price"]["ship_to"] = "JP"
        elif issue == "type":
            hit["product_type"] = "眼镜"
        elif issue == "missing":
            catalog["hits"] = []
        elif issue == "budget":
            spec = replace(SPEC, price_max_major=20)
        elif issue == "exact":
            spec = replace(SPEC, product_id="P1003")
        state.accept(spec, catalog, {"action": "read_page"} if issue == "page" else None)
        assert not state.lines and not state.summary["verified"]


@pytest.mark.parametrize("tool", ["create_order_tool", "product_search_tool", "remember_preference_tool"])
def test_concurrent_or_write_invalidates(owner, tool):
    bus = TradeEventBus()
    with latency_scope(POLICY), graceful_scope(None, INTENT, bus, False) as state, observe_run_events(state.observe):
        invoke(bus)
        bus.publish("session-test", "tool.invoke", {"tool":tool})
        assert current_reply() is None


def test_prediction_and_isolation(owner):
    clock, predictor = Clock(), LatencyPredictor()
    for _ in range(8):
        predictor.record(("retrieval","product_search_tool"), 3500)
    with latency_scope(replace(POLICY, adaptive_enabled=True), clock=clock, predictor=predictor):
        with graceful_scope(None, INTENT, TradeEventBus(), False) as state:
            clock.ms = 3000
            assert state.decide() == "compact" and state.summary["reason"] == "retrieval_prediction"
            token = ShoppingContext.set(replace(OWNER, session_fence=1))
            try:
                assert current_reply() is None
            finally:
                ShoppingContext.reset(token)
        assert current_reply() is None and not state.active


@pytest.mark.parametrize("scenario", ["off", "observe", "full", "compact", "reserve", "timeout", "unavailable"])
async def test_real_catalog_run(tmp_path, monkeypatch, scenario):
    cfg = replace(_settings(tmp_path), llm_model="offline", llm_api_key="test", llm_base_url="http://test/v1")
    bus = TradeEventBus()
    agent = SearchAgentFactory(cfg, CatalogSearchUseCase(InMemoryProductRepository(), hybrid_enabled=True),
        bus, None, CircuitBreakerRegistry(), GatewayThrottle(3, 0)).build()
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    calls, events, frames = [], [], []
    async def upstream(messages, tools, tool_choice, **kwargs):
        calls.append((bool(tools), getattr(tool_choice, "mode", None)))
        if len(calls) == 1:
            block = ToolCallBlock(id="catalog", name="product_search_tool", input=json.dumps({
                "normalized_query":"背包","product_type":"背包","ship_to":"CN","top_k":8}))
        elif scenario == "timeout":
            raise AdaptiveTimeout("本地等待已结束")
        elif scenario == "unavailable":
            raise GatewayUnavailable("冷却")
        else:
            block = TextBlock(text="简要比较" if not tools else "完整比较")
        return ChatResponse(content=[block], is_last=True, usage=ChatUsage(input_tokens=24, output_tokens=10, time=.1))
    monkeypatch.setattr(agent.model, "_invoke_upstream", upstream)
    policy = replace(POLICY, mode="observe" if scenario == "observe" else "enforce",
                     graceful_enabled=scenario != "off", total_ms=60000, slow_ms=1)
    runner = MainAgentOrchestrator(Sessions(agent), bus, EmptyPreferences(), latency_policy=policy)
    runner._remember_cache = AsyncMock()
    adapter = AGUIRunAdapter(RunAgentInput(**request_data()), frames.append)
    def observe(event):
        events.append(event)
        adapter.on_trade_event(event)
        if event.type == "tool.result" and "hits" in event.payload:
            # 在已经查到商品后模拟业务耗时，保留足够的事件循环运行时间。
            if scenario in ("reserve","observe","compact"):
                budget = current_budget()
                budget.clock = lambda: budget.started + (57 if scenario == "compact" else 59)
    try:
        adapter.start()
        with observe_run_events(observe):
            result = await runner.handle_intent(INTENT, event_observer=adapter.on_agent_event)
        assert not result.error and not adapter.error, (result, calls)
        adapter.finish(result.final_text)
        report = registry.latency_report()
        row = report["slowest"][0]
        stages = [e.payload["stage"] for e in events if e.type == "response.progress"]
        assert len([e for e in events if e.type == "final.result"]) == 1
        assert adapter.state["products"] and not any(s["status"] == "running" for s in adapter.state["progress"])
        assert sum(f.type == "RUN_FINISHED" for f in frames) == 1
        assert sum(f.type == "MESSAGES_SNAPSHOT" for f in frames) == 1
        assert "buyer-test" not in str(report) and "P100" not in str(report)
        if scenario in ("reserve","timeout","unavailable"):
            assert result.degraded and stages == ["preview","partial"]
            assert "尚未完成" in result.final_text and "预估到手价" in result.final_text
            assert any(card["default_sku_id"] in result.final_text for card in adapter.state["products"])
            assert report["by_status"] == {"degraded":1} and report["success"]["p95_ms"] is None
            assert len(calls) == (1 if scenario == "reserve" else 2)
            runner._remember_cache.assert_not_called()
        elif scenario == "compact":
            assert calls[-1] == (False,"none") and stages == ["preview","compact"], (calls, stages, row["degradation"])
            assert result.final_text == "简要比较" and not result.degraded
            runner._remember_cache.assert_not_called()
        else:
            assert stages == (["preview"] if scenario == "full" else [])
            assert result.final_text == "完整比较" and len(calls) == 2
            if scenario == "observe":
                assert row["degradation"]["would_fallback"] and not row["degradation"]["applied"]
        assert current_reply() is None
    finally:
        await agent.model.client.close()


@pytest.mark.parametrize("case", ["empty", "started", "cancel"])
async def test_stream_timeout_only_before_output(owner, catalog, case):
    agent = SimpleNamespace(name="fixture", state=SimpleNamespace(has_awaiting_tool_calls=lambda _:False))
    bus, closed = TradeEventBus(), []
    async def model(*args):
        async def stream():
            try:
                if case == "started":
                    yield ChatResponse(content=[TextBlock(text="已有正文")], is_last=False)
                if case == "cancel":
                    raise asyncio.CancelledError
                raise AdaptiveTimeout()
            finally:
                closed.append(True)
        return stream()
    agent._governed_model = model
    with latency_scope(POLICY), graceful_scope(agent, INTENT, bus, False) as state, observe_run_events(state.observe):
        invoke(bus)
        state.accept(SPEC, catalog, None)
        stream = await ContextAwareAgent._call_model(agent, [], [])
        if case == "empty":
            parts = [part async for part in stream]
            assert len(parts) == 1 and parts[0].is_last and parts[0].metadata["response_mode"] == "partial"
        else:
            with pytest.raises(asyncio.CancelledError if case == "cancel" else AdaptiveTimeout):
                async for _ in stream:
                    pass
            assert not state.summary["applied"]
        assert closed


async def test_compact_emergency_pruning_keeps_tools_closed(owner, catalog, monkeypatch):
    from agentscope.agent import Agent
    from app.infrastructure.context_governance import LayeredContextMiddleware

    agent = object.__new__(ContextAwareAgent)
    agent.name = "fixture"
    agent.state = SimpleNamespace(has_awaiting_tool_calls=lambda _:False)
    agent.model = SimpleNamespace(_recovery_mode="bounded")
    layer = object.__new__(LayeredContextMiddleware)
    layer.emergency_prune = AsyncMock()
    agent._model_call_middlewares = [layer]
    agent._prepare_model_input = AsyncMock(return_value=dict(messages=[], tools=["forbidden"]))
    upstream = AsyncMock(side_effect=[RuntimeError("maximum context length"),
                                      ChatResponse(content=[TextBlock(text="ok")], is_last=True)])
    monkeypatch.setattr(Agent, "_call_model", upstream)
    clock, bus = Clock(), TradeEventBus()
    with latency_scope(POLICY, clock=clock), graceful_scope(agent, INTENT, bus, False) as state, observe_run_events(state.observe):
        invoke(bus)
        state.accept(SPEC, catalog, None)
        clock.ms = 5000
        await agent._call_model([], ["forbidden"])
        assert upstream.await_count == 2
        for call in upstream.await_args_list:
            rows, tools, choice = call.args
            assert tools == [] and choice.mode == "none" and rows[-1].name == "brief_catalog_answer"


@pytest.mark.parametrize("code", [401, 403, 429, 503])
async def test_known_unavailability_only(owner, catalog, code):
    bus = TradeEventBus()
    error = RuntimeError("synthetic")
    error.status_code = code
    agent = SimpleNamespace(name="fixture", state=SimpleNamespace(has_awaiting_tool_calls=lambda _:False),
                            _governed_model=AsyncMock(side_effect=error))
    with latency_scope(POLICY), graceful_scope(agent, INTENT, bus, False) as state, observe_run_events(state.observe):
        invoke(bus)
        state.accept(SPEC, catalog, None)
        if code in (401, 403):
            with pytest.raises(RuntimeError, match="synthetic"):
                await ContextAwareAgent._call_model(agent, [], [])
            assert not state.summary["applied"]
        else:
            assert (await ContextAwareAgent._call_model(agent, [], [])).is_last
            assert state.summary["reason"] == "gateway_unavailable"
