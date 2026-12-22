"""全局时间预算、真实 SDK 内存传输和墙钟归因回归。"""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from agentscope.message import ToolResultState, UserMsg
from agentscope.tool import ToolChunk

from app.application.agents.orchestrator import MainAgentOrchestrator, SubmitIntentInput, SubmitIntentOutput
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.budget import init_budget
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.gateway_ha import GatewayGroup
from app.infrastructure.latency_budget import (LatencyPolicy, LatencyBudgetExpired, admit_model, backoff,
    current_budget, latency_scope, parent_span, timed, timed_tool, trace_connection)
from app.infrastructure.llm import create_chat_model
from app.infrastructure.resilience import CircuitBreakerRegistry, ToolResilienceMiddleware
from app.infrastructure.settings import load_settings
from tests.test_harness_gateway_ha import settings, mock_client, response

OBSERVE = LatencyPolicy("observe", 1000, 200, 100, 500)
ENFORCE = LatencyPolicy("enforce", 1000, 200, 100, 500)


class Clock:
    def __init__(self):
        self.ms = 0

    def __call__(self):
        return self.ms / 1000


@pytest.mark.parametrize("values", [
    {"mode": "invalid"}, {"total_ms": 2000}, {"slow_ms": 0}, {"recovery_ms": -1},
    {"answer_ms": 0.5}, {"total_ms": True}, {"total_ms": 0}
])
def test_invalid_policy(values):
    with pytest.raises(ValueError):
        LatencyPolicy(**values)


def test_config_and_reset(monkeypatch):
    monkeypatch.setenv("LATENCY_BUDGET_MODE", "observe")
    monkeypatch.setenv("LATENCY_BUDGET_MS", "9500")
    cfg = load_settings(require_llm_key=False)
    assert cfg.latency_policy.mode == "observe" and cfg.latency_policy.total_ms == 9500
    monkeypatch.delenv("LATENCY_BUDGET_MODE")
    assert load_settings(require_llm_key=False).latency_policy.mode == "off"


async def test_shared_deadline_and_isolation():
    clock = Clock()
    with latency_scope(ENFORCE, clock=clock) as budget:
        assert budget.deadline == 1 and budget.can_execute(700) and not budget.can_execute(701)
        clock.ms = 750
        async def child():
            assert current_budget() is budget
            assert budget.available_ms() == 0 and budget.available_ms("recovery") == 50
            assert budget.available_ms("answer") == 250
            with latency_scope(OBSERVE) as isolated:
                assert isolated is not budget
            assert current_budget() is budget
        await asyncio.gather(child(), child())
        with latency_scope(LatencyPolicy()):
            assert current_budget() is None
        for invalid in (-1, True, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                budget.can_execute(invalid)
        clock.ms = 1000
        with pytest.raises(LatencyBudgetExpired):
            admit_model()
        report = budget.finish()
        assert report["exhausted"] and report["rejected"] == 1
        assert not budget.can_execute(0, "answer")
        with pytest.raises(RuntimeError):
            budget.finish()
    assert current_budget() is None


def test_observe_records_overrun_without_enforcement_and_caps_timeline():
    clock = Clock()
    with latency_scope(OBSERVE, clock=clock) as budget:
        for _ in range(260):
            with timed_tool("buyer-private"):
                clock.ms += 5
        admit_model()
        report = budget.finish()
        assert report["overrun_ms"] == 300 and not report["rejected"]
        assert report["dropped_spans"] == 4 and "INCOMPLETE_TIMELINE" in report["flags"]
        assert sum(report["stage_ms"].values()) == 1300
        assert "buyer-private" not in str(report)
        assert budget.start("tool") is None


def test_overlapping_tasks_not_double_billed_and_connect_nested():
    clock = Clock()
    with latency_scope(OBSERVE, clock=clock) as budget:
        clock.ms = 20
        with timed("gateway_queue"):
            clock.ms = 100
        model = budget.start("model_response", "primary")
        model.streamed = True
        with parent_span(model), timed("connect", "tls"):
            clock.ms = 180
        clock.ms = 300
        search = budget.start("search")
        clock.ms = 400
        budget.stop(search)
        model.first = 500
        model.max_gap = 90
        model.output_tokens = 12
        clock.ms = 700
        budget.stop(model)
        report = budget.finish()
        assert report["stage_ms"] == {"other": 20, "gateway_queue": 80, "connect": 80,
                                      "ttft": 220, "parallel": 100, "generation": 200}
        assert report["parallel_ms"] == 100 and report["ttft_ms"] == [400]
        assert report["cause"] == "HIGH_TTFT" and report["max_stream_gap_ms"] == 90
        assert report["work_ms"]["ttft"] == 400


async def test_dispatched_agent_only_accounts_own_coordination_time():
    clock = Clock()
    with latency_scope(OBSERVE, clock=clock) as budget:
        async def child():
            with timed_tool("product_search_tool"):
                clock.ms += 700
        with timed_tool("task_dispatch", "search_agent"):
            clock.ms += 50
            await asyncio.create_task(child())
            clock.ms += 50
        report = budget.finish()
        assert report["stage_ms"] == {"dispatch": 100, "search": 700}
        assert report["timeline"][1]["parent"] == 0 and not report["parallel_ms"]


def test_simultaneous_same_stage_and_late_completion():
    clock = Clock()
    with latency_scope(OBSERVE, clock=clock) as budget:
        a = budget.start("tool")
        clock.ms = 100
        b = budget.start("tool")
        clock.ms = 150
        budget.stop(a)
        clock.ms = 200
        report = budget.finish()
        budget.stop(b)
        assert report["stage_ms"] == {"tool": 200} and report["parallel_ms"] == 50
        assert report["work_ms"]["tool"] == 250 and report["timeline"][-1]["outcome"] == "active"


async def test_http_trace_preserves_existing_hook_and_sanitizes():
    clock = Clock()
    request = httpx.Request("GET", "https://private.invalid")
    prior = AsyncMock()
    request.extensions["trace"] = prior
    with latency_scope(OBSERVE, clock=clock) as budget:
        await trace_connection(request)
        trace = request.extensions["trace"]
        await trace("connection.connect_tcp.started", {"host":"private.invalid"})
        clock.ms = 35
        await trace("connection.connect_tcp.complete", {})
        await trace("connection.start_tls.started", {})
        clock.ms = 100
        await trace("connection.start_tls.failed", {"err":"secret"})
        report = budget.finish()
        assert prior.await_count == 4
        assert report["stage_ms"] == {"connect":100}
        assert report["timeline"][-1]["outcome"] == "error"
        assert "private" not in str(report) and "secret" not in str(report)


async def test_backoff_and_failover_protect_answer_reserve():
    clock = Clock()
    with latency_scope(ENFORCE, clock=clock) as budget:
        sleeper = AsyncMock()
        with pytest.raises(LatencyBudgetExpired):
            await backoff(.8, sleeper, "model_retry")
        sleeper.assert_not_awaited()
        group = GatewayGroup(3, 30, object())
        async def fail(_):
            clock.ms = 810
            raise httpx.ConnectError("synthetic")
        create = Mock()
        with pytest.raises(LatencyBudgetExpired):
            await group.run(None, fail, create)
        create.assert_not_called()
        assert budget.rejected == 2 and not budget.failovers
        assert not group.circuits["backup"].failures


async def test_tool_reserve_protects_writes_and_does_not_open_circuit():
    clock = Clock()
    registry = CircuitBreakerRegistry(failure_threshold=1)
    middleware = ToolResilienceMiddleware(registry)
    called = []
    async def execute():
        called.append(True)
        clock.ms += 350
        yield ToolChunk(content=[], state=ToolResultState.SUCCESS)
    with latency_scope(ENFORCE, clock=clock) as budget:
        clock.ms = 710
        for name in ("product_search_tool", "create_order_tool"):
            stream = middleware.on_tool_call(SimpleNamespace(name=name), {}, execute)
            chunks = [c async for c in stream]
            expected = ToolResultState.ERROR if name.startswith("product") else ToolResultState.SUCCESS
            assert chunks[0].state == expected and registry.status(name) == "closed"
        assert len(called) == 1 and budget.rejected == 1
        assert budget.finish()["stage_ms"]["tool"] == 350


async def test_tool_timeout_keeps_attribution():
    clock = Clock()
    middleware = ToolResilienceMiddleware(CircuitBreakerRegistry())
    async def fail():
        clock.ms = 650
        raise asyncio.TimeoutError()
        yield
    with latency_scope(OBSERVE, clock=clock) as budget:
        chunks = [c async for c in middleware.on_tool_call(SimpleNamespace(name="product_search_tool"), {}, fail)]
        assert chunks[0].state == ToolResultState.ERROR
        report = budget.finish()
        assert report["cause"] == "SLOW_RETRIEVAL"
        assert report["timeline"][0]["outcome"] == "timeout"


async def test_expired_while_queued_releases_token_reservation(tmp_path):
    clock = Clock()
    @asynccontextmanager
    async def slot():
        clock.ms = 1100
        yield
    model = create_chat_model(settings(tmp_path, gateway_ha_enabled=False), stream=False,
                              throttle=SimpleNamespace(slot=slot))
    handler = Mock()
    await mock_client(model, handler)
    tokens = init_budget(20000)
    try:
        with latency_scope(ENFORCE, clock=clock) as budget:
            with pytest.raises(LatencyBudgetExpired):
                await model([UserMsg("user", "合成")])
            handler.assert_not_called()
            assert tokens.used == tokens.reserved == 0
            assert budget.finish()["stage_ms"] == {"gateway_queue":1100}
    finally:
        await model.client.close()
        init_budget(0)


@pytest.mark.parametrize("stream", [True, False])
async def test_model_transport_real_sdk_observations(tmp_path, stream):
    clock = Clock()
    model = create_chat_model(settings(tmp_path), stream=stream)
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for ms, delta, reason in [(300, {"role":"assistant","content":"合成"}, None), (550, {}, "stop")]:
                clock.ms = ms
                event = {"id":"s", "object":"chat.completion.chunk", "model":"fixture", "created":1,
                         "choices":[{"index":0, "delta":delta, "finish_reason":reason}]}
                yield ("data: " + json.dumps(event) + "\n\n").encode()
            yield b"data: [DONE]\n\n"
    def handler(request):
        if stream:
            return httpx.Response(200, stream=Body(), headers={"content-type":"text/event-stream"})
        clock.ms = 550
        return response(json.loads(request.content))
    await mock_client(model, handler)
    try:
        with latency_scope(OBSERVE, clock=clock) as budget:
            result = await model([UserMsg("synthetic","合成")])
            if stream:
                assert [item async for item in result]
            report = budget.finish()
            assert report["ttft_ms"] == ([300] if stream else [])
            assert report["max_stream_gap_ms"] == (250 if stream else None)
            assert report["stage_ms"] == ({"ttft":300,"generation":250} if stream else {"model_response":550})
    finally:
        await model.client.close()


def test_registry_success_percentiles_and_bounded_private_samples(monkeypatch):
    local = metrics.MetricsRegistry(window_size=4)
    monkeypatch.setattr(metrics,"registry",local)
    for duration, status in ((9999,"error"),(600,"success"),(300,"success"),(1200,"error"),(1100,"cancelled")):
        clock=Clock()
        with latency_scope(OBSERVE, clock=clock) as budget:
            obs = metrics.begin_request()
            with timed("session_wait"):
                clock.ms = duration
            public = metrics.finish_request(obs, status, latency=budget)
            assert "timeline" not in public["latency"]
    report = local.latency_report(2)
    assert report["observed"] == 4 and report["slow_count"] == 3
    assert report["success"]["p95_ms"] == 600 and report["all"]["p99_ms"] == 1200
    assert report["exhausted_count"] == 2
    assert [r["elapsed_ms"] for r in report["slowest"]] == [1200,1100]
    assert "globex_slow_session_wait_total 4" in local.prometheus()


async def test_orchestrator_queue_cancel_and_task_local_summary(monkeypatch):
    local = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics,"registry",local)
    bus = TradeEventBus()
    o = MainAgentOrchestrator(SimpleNamespace(), bus, SimpleNamespace(), latency_policy=OBSERVE)
    intent = SubmitIntentInput("private-session", "private-buyer", "zh", "CNY", "private-text")
    q = bus.subscribe(intent.shopping_session_id)
    lock = o._session_locks.setdefault(intent.shopping_session_id, asyncio.Lock())
    async with lock:
        task = asyncio.create_task(o.handle_intent(intent))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert q.empty() and local.latency_report()["by_status"] == {"cancelled":1}
    async def handler(intent, **kwargs):
        parent = current_budget()
        async def child():
            assert current_budget() is parent
        await asyncio.create_task(child())
        return SubmitIntentOutput(intent.shopping_session_id, "ok")
    o._handle_intent = handler
    assert (await o.handle_intent(intent)).final_text == "ok"
    assert current_budget() is None and not lock.locked()
    event = q.get_nowait()
    assert event.type == "usage.summary" and "latency" in event.payload
    assert "private-" not in str(local.latency_report()) and "private-" not in str(event.payload)
