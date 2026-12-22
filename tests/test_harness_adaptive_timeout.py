"""只用本机内存传输验证 SDK、超时、分桶与计量。"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace

import httpx
import pytest
from agentscope.message import ToolResultState, UserMsg
from agentscope.tool import ToolChunk

from app.infrastructure import operational_metrics as metrics
from app.infrastructure.adaptive_timeout import Stage, enabled
from app.infrastructure.budget import init_budget
from app.infrastructure.gateway_ha import classify
from app.infrastructure.latency_budget import AdaptiveTimeout, LatencyPolicy, latency_scope
from app.infrastructure.latency_predictor import LatencyPredictor, model_bucket
from app.infrastructure.llm import create_chat_model
from app.infrastructure.resilience import CircuitBreakerRegistry, ToolResilienceMiddleware
from app.infrastructure.settings import load_settings
from tests.test_harness_gateway_ha import settings, mock_client, response
from tests.test_harness_latency_budget import Clock

OBSERVE = LatencyPolicy("observe", 1000, 200, 100, 500, True, 2)
ENFORCE = replace(OBSERVE, mode="enforce")
SHORT = LatencyPolicy("enforce", 180, 40, 20, 100, True, 2)


@pytest.mark.parametrize("values", [{"min_samples": 0}, {"min_samples": 65}, {"margin_percent": -1},
                                   {"margin_percent": 201}, {"adaptive_enabled": 1}])
def test_bad_settings(values):
    with pytest.raises(ValueError):
        LatencyPolicy(**values)


def test_switch(monkeypatch):
    monkeypatch.setenv("LATENCY_ADAPTIVE_ENABLED", "1")
    monkeypatch.setenv("LATENCY_ADAPTIVE_MIN_SAMPLES", "12")
    monkeypatch.setenv("LATENCY_ADAPTIVE_MARGIN_PERCENT", "45")
    policy = load_settings(require_llm_key=False).latency_policy
    assert policy.adaptive_enabled and policy.min_samples == 12 and policy.margin_percent == 45
    for p in (replace(policy, mode="off"), LatencyPolicy("enforce")):
        with latency_scope(p):
            assert not enabled()


def test_bounded_recent_samples_and_right_censoring():
    clock = Clock()
    predictor = LatencyPredictor(clock=clock, capacity=2, window=2)
    for ms in (3000, 100, 200):
        predictor.record("a", ms)
    predictor.record("a", 600, censored=True)
    pred = predictor.predict("a")
    assert pred.samples == 2 and pred.lower_ms == 600
    assert pred.p95_ms == 200 and pred.ewma_ms == 130
    clock.ms = 31000
    assert not predictor.predict("a").lower_ms
    clock.ms = 300000
    assert not predictor.predict("a").samples
    for key in "abc":
        predictor.record(key, 1)
    assert not predictor.predict("a").samples and predictor.predict("b").samples


def test_identity_separation_and_no_content_keys():
    req = dict(model="model-private", messages=["private"], stream=True, max_tokens=512)
    def bucket(url="private", kind="business", **kw):
        return model_bucket(url, {**req, **kw}, kind)
    keys = {bucket(), bucket("backup"), bucket(kind="summary"), bucket(model="large"),
            bucket(messages=["x" * 9000]), bucket(max_tokens=1024), bucket(stream=False)}
    assert len(keys) == 7 and "private" not in repr(keys)
    assert bucket() == bucket(messages=["other"])


async def test_shadow_warmup_and_private_report(monkeypatch):
    predictor = LatencyPredictor()
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    for ms in (300, 400, 800):
        clock = Clock()
        with latency_scope(OBSERVE, clock=clock, predictor=predictor) as budget:
            obs = metrics.begin_request()
            stage = Stage("retrieval", "private", phase="work")
            async with stage.wait():
                clock.ms = ms
            stage.finish()
            public = metrics.finish_request(obs, latency=budget)
            assert "decisions" not in public["latency"]
    report = registry.latency_report()
    stats = report["adaptive"]["retrieval"]
    assert stats["count"] == 3 and stats["warm"] == 1 and stats["would_timeout"] == 1
    assert stats["absolute_error"]["p95_ms"] == 400 and "private" not in str(report)
    assert report["slowest"][0]["decisions"][0]["limit_ms"] == 520


async def test_cap_late_samples_and_drop():
    predictor = LatencyPredictor()
    with latency_scope(ENFORCE, predictor=predictor) as budget:
        for _ in range(66):
            stage = Stage("retrieval", "x")
        report = budget.finish()
        stage.finish()
        assert not predictor.predict(stage.key).samples
        assert report["dropped_decisions"] == 2 and len(report["decisions"]) == 64


async def test_upstream_timeout_and_external_cancellation_are_distinct():
    with latency_scope(ENFORCE, predictor=LatencyPredictor()):
        for error, outcome in ((TimeoutError, "error"), (asyncio.CancelledError, "cancelled")):
            stage = Stage("completion", "x")
            with pytest.raises(error):
                async with stage.wait():
                    raise error()
            assert stage.event["outcome"] == outcome


async def test_real_queue_deadline_returns_reservation(tmp_path):
    @asynccontextmanager
    async def slot():
        await asyncio.Event().wait()
        yield
    model = create_chat_model(settings(tmp_path, gateway_ha_enabled=False), stream=False,
                              throttle=SimpleNamespace(slot=slot))
    tokens = init_budget(20000)
    try:
        with latency_scope(SHORT, predictor=LatencyPredictor()) as budget:
            with pytest.raises(AdaptiveTimeout):
                await asyncio.wait_for(model([UserMsg("user", "合成")]), 3)
            assert tokens.used == tokens.reserved == 0
            assert budget.decisions[0]["outcome"] == "timeout"
    finally:
        await model.client.close()
        init_budget(0)


async def test_search_timeout_discards_partial_and_protects_writes():
    registry = CircuitBreakerRegistry(failure_threshold=1)
    middleware = ToolResilienceMiddleware(registry)
    closed = []
    async def execute():
        try:
            yield ToolChunk(content=[], state=ToolResultState.SUCCESS)
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    async def write():
        yield ToolChunk(content=[], state=ToolResultState.SUCCESS)
    with latency_scope(SHORT, clock=Clock(), predictor=LatencyPredictor()) as budget:
        name = "product_search_tool"
        query = middleware.on_tool_call(SimpleNamespace(name=name), {}, execute)
        chunks = [c async for c in query]
        assert closed and len(chunks) == 1 and chunks[0].state == ToolResultState.ERROR
        assert registry.status(name) == "closed" and classify(AdaptiveTimeout()) is None
        for tool in ("create_order_tool", "cancel_order_tool", "task_dispatch", "query_order_tool"):
            stream = middleware.on_tool_call(SimpleNamespace(name=tool), {}, write)
            assert [c.state async for c in stream] == [ToolResultState.SUCCESS]
        assert len(budget.decisions) == 1
        assert "ADAPTIVE_TIMEOUT" in budget.finish()["flags"]


@pytest.mark.parametrize("policy", [OBSERVE, ENFORCE])
async def test_search_prediction_admission(policy):
    predictor, name = LatencyPredictor(), "category_insight_tool"
    for _ in range(2):
        predictor.record(("retrieval", name), 900)
    called = []
    async def execute():
        called.append(True)
        yield ToolChunk(content=[], state=ToolResultState.SUCCESS)
    with latency_scope(policy, predictor=predictor) as budget:
        tool = ToolResilienceMiddleware(CircuitBreakerRegistry())
        assert [c async for c in tool.on_tool_call(SimpleNamespace(name=name), {}, execute)]
        assert bool(called) == (policy.mode == "observe")
        assert budget.decisions[0]["would_reject"]
        assert budget.rejected == int(not called)


async def test_original_tool_timeout_still_trips_circuit():
    name = "web_search_tool"
    registry = CircuitBreakerRegistry(failure_threshold=1)
    middleware = ToolResilienceMiddleware(registry, timeouts={name: .02})
    async def execute():
        await asyncio.Event().wait()
        yield
    with latency_scope(ENFORCE, predictor=LatencyPredictor()) as budget:
        assert [c async for c in middleware.on_tool_call(SimpleNamespace(name=name), {}, execute)]
        assert registry.status(name) == "open"
        assert budget.decisions[0]["outcome"] == "error"


def event(delta, reason=None):
    data = {"id":"s", "object":"chat.completion.chunk", "model":"fixture", "created":1,
            "choices":[{"index":0, "delta":delta, "finish_reason":reason}]}
    return ("data: " + json.dumps(data) + "\n\n").encode()


@pytest.mark.parametrize("stall", ["completion", "headers", "first_output", "stream_idle"])
async def test_sdk_stall_no_retry_no_leaks(tmp_path, stall):
    model = create_chat_model(settings(tmp_path), stream=stall != "completion")
    calls, closed = [], []
    warming = stall == "completion"
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield event({"role":"assistant"})
            if stall == "stream_idle":
                yield event({"content":"合成"})
            await asyncio.Event().wait()

        async def aclose(self):
            closed.append(True)

    async def handler(request):
        if warming:
            return response(json.loads(request.content))
        calls.append(True)
        if stall in ("completion", "headers"):
            await asyncio.Event().wait()
        return httpx.Response(200, stream=Body(), headers={"content-type":"text/event-stream"})

    await mock_client(model, handler)
    predictor = LatencyPredictor()
    tokens = init_budget(20000)
    try:
        # 首次 SDK 调用会延迟加载依赖。在计时前经同一个内存传输预热，再注入阻塞。
        if warming:
            await model([UserMsg("user", "预热")])
            warming = False
        with latency_scope(SHORT, clock=Clock(), predictor=predictor) as budget:
            async with asyncio.timeout(4):
                with pytest.raises(AdaptiveTimeout):
                    result = await model([UserMsg("user","合成")])
                    async for _ in result:
                        pass
            assert len(calls) == 1 and not tokens.reserved, budget.decisions
            assert bool(closed) == (stall in ("first_output","stream_idle"))
            last = budget.decisions[-1]
            assert last["stage"] == ("first_output" if stall == "headers" else stall)
            assert last["outcome"] == "timeout" and not budget.failovers
            assert model._gateway_group.circuits["primary"].failures == 0
    finally:
        await model.client.close()
        init_budget(0)


async def test_warm_wait_relaxes_after_local_timeout_without_success_sample():
    predictor = LatencyPredictor()
    key = ("gateway_queue", "mock")
    for _ in range(2):
        predictor.record(key, 10)
    with latency_scope(ENFORCE, predictor=predictor) as budget:
        stage = Stage(*key)
        assert stage.limit == 250 and stage.limit < budget.available_ms()
        with pytest.raises(AdaptiveTimeout):
            async with stage.wait():
                await asyncio.Event().wait()
        assert Stage(*key).limit == 375 and predictor.predict(key).samples == 2


async def test_deadline_wins_over_hard_tool_timeout_after_admission():
    clock = Clock()
    with latency_scope(ENFORCE, clock=clock, predictor=LatencyPredictor()):
        stage = Stage("retrieval", "x", hard_ms=400, phase="work")
        clock.ms = 680
        with pytest.raises(AdaptiveTimeout):
            async with stage.wait():
                await asyncio.wait_for(asyncio.Event().wait(), .4)
        assert stage.event["outcome"] == "timeout"


@pytest.mark.parametrize("stream", [False, True])
async def test_sdk_warms_only_on_complete_response(tmp_path, stream):
    model = create_chat_model(settings(tmp_path), stream=stream)
    clock, predictor = Clock(), LatencyPredictor()
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            clock.ms += 100
            yield event({"role":"assistant"})
            clock.ms += 200
            yield event({"content":"合成"})
            clock.ms += 400
            yield event({"content":"结果"})
            clock.ms += 100
            yield event({}, "stop")
            yield b"data: [DONE]\n\n"
    def handler(request):
        clock.ms += 50
        if stream:
            return httpx.Response(200, stream=Body(), headers={"content-type":"text/event-stream"})
        return response(json.loads(request.content))
    await mock_client(model, handler)
    try:
        for _ in range(3):
            with latency_scope(OBSERVE, clock=clock, predictor=predictor) as budget:
                result = await model([UserMsg("user", "合成")])
                if stream:
                    assert [item async for item in result]
                events = budget.finish()["decisions"]
                assert all(d["outcome"] == "ok" for d in events)
        assert [d["predicted_ms"] for d in events] == ([0, 350, 400] if stream else [0, 50])
    finally:
        await model.client.close()
