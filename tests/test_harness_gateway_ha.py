"""网关故障注入只使用合成密钥与内存传输。"""
import asyncio
from dataclasses import replace
import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import openai
import pytest
from agentscope.message import UserMsg
from pydantic import BaseModel

from app.infrastructure.context import ShoppingContext
from app.infrastructure.context_governance import ContextCapacityError
from app.infrastructure.context_usage import context_usage_sink, context_diagnostic_sink
from app.infrastructure.gateway_ha import Circuit, Failure, GatewayGroup, GatewayUnavailable, classify, validate_backup
from app.infrastructure.llm import create_chat_model
from app.infrastructure.throttle import GatewayThrottle
from scripts.eval.harness import outage, runner
from tests.test_model_runtime_counting import mock_client, response, profile
from tests.test_retrieval import _settings


def settings(tmp_path, **options):
    config = replace(_settings(tmp_path), gateway_ha_enabled=True, llm_base_url="https://primary.invalid/v1",
                     llm_api_key="site-a", llm_model="fixture", llm_fallback_model="", llm_max_retries=2,
                     gateway_backup_url="https://secondary.invalid/v1", gateway_backup_key="site-b",
                     llm_direct_gateway_sha256="", llm_min_interval_seconds=0)
    return replace(config, **options)


@pytest.mark.parametrize("url,key", [
    ("", "key"), ("https://other.invalid", ""), ("https://other.invalid", "site-a"),
    ("https://PRIMARY.invalid.:90/x", "key"), ("https://a@other.invalid", "key"),
    ("https://other.invalid/x?key=secret", "key"), ("http://other.invalid", "key"),
    ("https://other.invalid/#x", "key"), ("https://other.invalid:99999", "key"),
])
def test_reject_ambiguous_backup(url, key):
    with pytest.raises(ValueError):
        validate_backup("https://primary.invalid", url, "site-a", key)


@pytest.mark.parametrize("status,reason,switch", [
    (429, "rate_limit", True), (503, "unavailable", True), (403, "credentials", False),
    (401, "credentials", False), (500, "server_error", False), (502, "server_error", False),
    (504, "server_error", False), (400, None, False), (404, None, False),
])
def test_status_decision(status, reason, switch):
    result = httpx.Response(status, request=httpx.Request("POST", "https://a.invalid"),
                            headers={"retry-after": "120"})
    with pytest.raises(httpx.HTTPStatusError) as error:
        result.raise_for_status()
    failure = classify(error.value)
    assert (failure.reason if failure else None) == reason
    assert bool(failure and failure.switch) == switch
    if switch:
        assert failure.delay == 120


def test_transport_uncertainty_and_certificate():
    error = httpx.ConnectError("tls")
    error.__cause__ = ssl.SSLCertVerificationError()
    assert classify(error) == Failure("certificate")
    for exc in (httpx.ReadTimeout(""), httpx.WriteError(""), httpx.RemoteProtocolError(""), TimeoutError()):
        exc.__context__ = httpx.ConnectError("old")
        assert not classify(exc).switch
    assert classify(asyncio.CancelledError()) is None
    assert classify(ValueError("503")) is None


def test_circuit_concurrency_backoff_stale_and_recovery():
    gate = Circuit(2, 10)
    old = gate.admit(1)
    assert gate.finish(old, 1, Failure("connect")) == "failure"
    assert gate.finish(gate.admit(2), 2, Failure("connect")) == "opened"
    assert gate.finish(old, 3) == "stale" and gate.admit(11) is None
    probe = gate.admit(12)
    assert probe[1] and gate.admit(13) is None
    assert gate.finish(probe, 13, Failure("connect")) == "opened"
    assert gate.until == 33 and gate.admit(32) is None
    assert gate.finish(gate.admit(33), 34, neutral=True) == "neutral"
    assert gate.finish(gate.admit(34), 35) == "recovered"
    assert gate.failures == gate.openings == gate.until == 0
    gate.finish(gate.admit(36), 36, Failure("rate_limit", True, 120))
    assert gate.until == 156


async def test_breaker_only_and_cancelled_probe():
    group = GatewayGroup(1, 1, clock=lambda: 10)
    invoke = AsyncMock(side_effect=[httpx.ConnectTimeout("x"), asyncio.CancelledError(), "ok"])
    with pytest.raises(httpx.ConnectTimeout):
        await group.run(None, invoke, None)
    with pytest.raises(GatewayUnavailable):
        await group.run(None, invoke, None)
    group.clock = lambda: 11
    with pytest.raises(asyncio.CancelledError):
        await group.run(None, invoke, None)
    assert await group.run(None, invoke, None) == "ok"
    assert invoke.await_count == 3


async def test_stream_error_no_replay_and_abandoned_backup_closed():
    group = GatewayGroup(1, 20, object())
    backup = SimpleNamespace(client=SimpleNamespace(close=AsyncMock()))
    build = Mock(return_value=backup)
    async def partial():
        yield "a"
        raise httpx.ConnectError("mid-stream")
    invoke = AsyncMock(side_effect=lambda _: partial())
    stream = await group.run(None, invoke, build)
    assert await anext(stream) == "a"
    with pytest.raises(httpx.ConnectError):
        await anext(stream)
    build.assert_not_called()
    stream = await group.run(None, invoke, build)
    await stream.aclose()
    backup.client.close.assert_awaited_once()
    assert not group.circuits["backup"].failures


async def test_group_sharing_pinning_and_disable(tmp_path):
    slot = GatewayThrottle(1, 0)
    config = settings(tmp_path)
    models = []
    def build(cfg):
        model = create_chat_model(cfg, throttle=slot)
        models.append(model)
        return model._gateway_group
    try:
        group = build(config)
        assert group is not None and group is build(config)
        assert group is not build(replace(config, gateway_backup_key="rotated"))
        assert build(replace(config, gateway_ha_enabled=False)) is None
        for runtime in (profile("custom-1"), profile("current-gateway", model_id="fixture",
                        base_url=config.llm_base_url, api_key="old-key")):
            token = ShoppingContext.set(SimpleNamespace(model_runtime=runtime))
            try:
                assert build(config) is None
            finally:
                ShoppingContext.reset(token)
    finally:
        for model in models:
            await model.client.close()


async def wire(model, monkeypatch, handler):
    await mock_client(model, handler)
    sessions = []
    def build(**options):
        assert options["follow_redirects"] is False
        session = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        sessions.append(session)
        return session
    monkeypatch.setattr(openai, "DefaultAsyncHttpxClient", build)
    return sessions


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("fault", ["connect", 429, 503])
async def test_sdk_independent_credentials_metering_and_cooldown(tmp_path, monkeypatch, structured, fault):
    class Summary(BaseModel):
        goal: str
    config = settings(tmp_path, gateway_failure_threshold=1)
    slot = GatewayThrottle(1, 0)
    model = create_chat_model(config, stream=False, throttle=slot)
    requests, samples, events = [], [], []
    def handler(request):
        payload = json.loads(request.content)
        requests.append((request.url.host, request.headers["authorization"], payload["model"]))
        if request.url.host == "primary.invalid":
            if fault == "connect":
                raise httpx.ConnectTimeout("fixture")
            return httpx.Response(fault, json={"error": {"message": "fixture"}})
        assert not slot._semaphore.locked()
        return response(payload, structured=structured)
    sessions = await wire(model, monkeypatch, handler)
    usage = context_usage_sink.set(samples.append)
    diagnostic = context_diagnostic_sink.set(events.append)
    try:
        for _ in range(2):
            messages = [UserMsg("buyer", "合成背包")]
            if structured:
                result = await model.generate_structured_output(messages, Summary)
                assert result.content == {"goal": "背包"}
            else:
                result = await model(messages)
                assert result.content[0].text == "完成"
        assert requests == [("primary.invalid", "Bearer site-a", "fixture"),
                            ("secondary.invalid", "Bearer site-b", "fixture"),
                            ("secondary.invalid", "Bearer site-b", "fixture")]
        assert len(sessions) == 2 and all(session.is_closed for session in sessions)
        assert [s["model_execution"]["gateway_role"] for s in samples] == ["primary", "backup", "backup"]
        assert samples[0]["input_tokens"] is None and samples[-1]["input_tokens"] == 80
        assert any(e.get("event") == "skipped" for e in events)
        assert all(s not in str(events) for s in ("site-a", "site-b", "invalid", "合成背包"))
    finally:
        context_usage_sink.reset(usage)
        context_diagnostic_sink.reset(diagnostic)
        await model.client.close()


@pytest.mark.parametrize("status", [401, 500, 504, "read"])
async def test_uncertain_request_not_replayed(tmp_path, monkeypatch, status):
    model = create_chat_model(settings(tmp_path), stream=False)
    calls = []
    def handler(request):
        calls.append(request.url.host)
        if status == "read":
            raise httpx.ReadTimeout("fixture")
        return httpx.Response(status, json={"error": {"message": "fixture"}})
    sessions = await wire(model, monkeypatch, handler)
    try:
        with pytest.raises(openai.APIError):
            await model([UserMsg("buyer", "合成")])
        assert calls == ["primary.invalid"] and not sessions
    finally:
        await model.client.close()


async def test_short_backup_window_not_billed(tmp_path, monkeypatch):
    model = create_chat_model(settings(tmp_path, gateway_backup_window=16384), stream=False)
    model._gateway_group.circuits["primary"].until = float(10**12)
    handler = Mock()
    sessions = await wire(model, monkeypatch, handler)
    samples = []
    token = context_usage_sink.set(samples.append)
    try:
        with pytest.raises(ContextCapacityError):
            await model([UserMsg("buyer", "合成" * 30000)])
        handler.assert_not_called()
        assert samples == [] and sessions[0].is_closed
    finally:
        context_usage_sink.reset(token)
        await model.client.close()


async def test_queued_primary_ticket_expires(tmp_path, monkeypatch):
    model = create_chat_model(settings(tmp_path), stream=False, throttle=GatewayThrottle(1, 0))
    seen = []
    def handler(request):
        seen.append(request.url.host)
        return response(json.loads(request.content))
    await wire(model, monkeypatch, handler)
    try:
        async with model._throttle.slot():
            task = asyncio.create_task(model([UserMsg("buyer", "合成")]))
            await asyncio.sleep(0)
            gate = model._gateway_group.circuits["primary"]
            gate.finish(gate.admit(1), 1, Failure("rate_limit"))
        await asyncio.wait_for(task, 5)
        assert seen == ["secondary.invalid"]
    finally:
        await model.client.close()


async def test_guard_bounded_and_auth(tmp_path):
    probe = AsyncMock(side_effect=["listed", "unavailable", "unavailable"])
    sleep = AsyncMock()
    guard = outage.OutageGuard(tmp_path, None, probe=probe, sleep=sleep)
    assert [guard.after({"error": "ConnectError"}) for _ in range(3)] == [None, None, "pause"]
    assert await guard.wait_for_gateway()
    assert guard.after({"error": "APIConnectionError"}) == "pause"
    assert not await guard.wait_for_gateway()
    assert [c.args[0] for c in sleep.await_args_list] == [15, 30, 60]
    assert guard.after({}) is None and guard.probes == guard.consecutive == 0
    assert guard.after({"error": "AuthenticationError"}) == "authentication_failed"


@pytest.mark.parametrize("healthy", [True, False])
async def test_runner_preserves_failed_rows_without_switching(tmp_path, monkeypatch, healthy):
    config = settings(tmp_path)
    monkeypatch.setattr("app.infrastructure.settings.load_settings", lambda **kw: config)
    async def execute(case, strategy, repetition, actual, *args):
        assert not actual.gateway_backup_url and not actual.gateway_backup_key
        raise httpx.ConnectError("secret-failure")
    monkeypatch.setattr(runner, "execute_case", execute)
    guard = outage.OutageGuard
    probe = AsyncMock(return_value="listed" if healthy else "unavailable")
    monkeypatch.setattr(outage, "OutageGuard", lambda path, cfg: guard(path, cfg, probe=probe, sleep=AsyncMock()))
    out = tmp_path / "guard"
    await runner.run_profile("smoke", out, case_ids=runner.load_suite()["profiles"]["smoke"]["cases"][:2],
                             strategies=["current", "gateway_ha"], skip_contracts=True, gateway_guard=True)
    saved = json.loads((out / "results.json").read_text(encoding="utf8"))
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf8"))
    assert len(saved) == (4 if healthy else 3)
    assert all(r["error"] == "ConnectError" for r in saved)
    assert manifest["status"] == ("completed" if healthy else "failed")
    assert "secret-failure" not in (out / "gateway_events.jsonl").read_text()
    assert probe.await_count == (1 if healthy else 3)


async def test_failed_sites_open_independently_and_meter_unknown(tmp_path, monkeypatch):
    from app.infrastructure.budget import init_budget
    from app.infrastructure.operational_metrics import registry
    model = create_chat_model(settings(tmp_path), stream=False)
    calls = []
    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(429, json={"error": {"message": "rate limit"}})
    sessions = await wire(model, monkeypatch, handler)
    budget = init_budget(25000)
    samples = []
    token = context_usage_sink.set(samples.append)
    try:
        with pytest.raises(openai.RateLimitError):
            await model([UserMsg("buyer", "合成")])
        with pytest.raises(GatewayUnavailable):
            await model([UserMsg("buyer", "合成")])
        assert calls == ["primary.invalid", "secondary.invalid"] and sessions[0].is_closed
        assert budget.used > 2048 and budget.reserved == 0
        assert len(samples) == 2 and all(s["input_tokens"] is None for s in samples)
        assert "globex_gateway_backup_opened_total" in registry.prometheus()
    finally:
        context_usage_sink.reset(token)
        init_budget(0)
        await model.client.close()


async def test_cancel_before_read_releases_half_open_lease():
    group = GatewayGroup(1, 10, object(), clock=lambda: 20)
    group.circuits["primary"].until = 40
    backup = group.circuits["backup"]
    backup.until = 20
    closed, ready = asyncio.Event(), asyncio.Event()
    streams = []
    async def partial():
        yield "a"
    async def own():
        client = SimpleNamespace(client=SimpleNamespace(close=AsyncMock(side_effect=closed.set)))
        streams.append(await group.run(None, AsyncMock(return_value=partial()), lambda *_: client))
        ready.set()
        await asyncio.Event().wait()
    task = asyncio.create_task(own())
    await asyncio.wait_for(ready.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(closed.wait(), 2)
    assert not backup.probing and backup.until == 20
    await streams[0].aclose()


async def test_orchestrator_does_not_restart_governed_turn():
    from app.application.agents.orchestrator import MainAgentOrchestrator
    agent = SimpleNamespace(model=SimpleNamespace(_gateway_group=GatewayGroup(3, 30)))
    target = SimpleNamespace(_consume_reply=AsyncMock(side_effect=RuntimeError("connection error")))
    with pytest.raises(RuntimeError, match="connection error"):
        await MainAgentOrchestrator._reply_with_retry(target, "synthetic", agent, [])
    target._consume_reply.assert_awaited_once()


async def test_bounded_mode_does_not_repeat_interrupted_stream():
    from app.infrastructure.model_recovery import recover_response
    async def broken():
        raise httpx.ReadError("connection reset")
        yield
    model = SimpleNamespace(_gateway_group=GatewayGroup(3, 30), _call_once=AsyncMock(return_value=broken()))
    stream = await recover_response(model, [], None, None, {}, enabled=True)
    with pytest.raises(httpx.ReadError):
        await anext(stream)
    model._call_once.assert_awaited_once()


@pytest.mark.parametrize("status,outcome", [(401, "unauthorized"), (302, "unavailable"), (200, "listed")])
async def test_probe_same_site_only(tmp_path, monkeypatch, status, outcome):
    config = settings(tmp_path)
    def handler(request):
        assert str(request.url) == "https://primary.invalid/v1/models"
        assert request.method == "GET" and request.headers["authorization"] == "Bearer site-a"
        return httpx.Response(status, json={"data": [{"id": "fixture"}]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(outage, "gateway_client_options", lambda *_: {"http_client": client})
    assert await outage.probe_models(config) == outcome
    assert client.is_closed
    assert await outage.probe_models(replace(config, llm_base_url="http://primary.invalid")) == "unsupported"

# 异构网关只在显式启用时使用官方地址。所有请求均在进程内拦截。
def openai_config(tmp_path, **changes):
    return replace(settings(tmp_path, gateway_backup_url="https://api.openai.com/v1",
                            gateway_backup_model="gpt-5.4-mini", gateway_failure_threshold=1,
                            llm_enable_thinking=True, llm_fallback_model="qwen-plus"), **changes)


@pytest.mark.parametrize("changes", [
    {"gateway_backup_key":"invalid key"}, {"gateway_backup_key":""}, {"gateway_backup_key":"site-a"},
    {"gateway_backup_url":"https://api.openai.com.example.invalid/v1"},
    {"gateway_backup_model":"qwen-plus"}, {"gateway_backup_window":400001},
    {"gateway_scheduler_enabled":True},
])
def test_openai_reject_invalid_settings(tmp_path, changes):
    with pytest.raises(ValueError):
        openai_config(tmp_path, **changes)


def openai_bound(config, stream=False):
    rt = profile("current-gateway", model_id=config.llm_model, base_url=config.llm_base_url,
                 api_key=config.llm_api_key)
    ctx = ShoppingContext.set(SimpleNamespace(model_runtime=rt, buyer_id="fixture", shopping_session_id="test"))
    try:
        return create_chat_model(config, stream=stream)
    finally:
        ShoppingContext.reset(ctx)


async def test_openai_no_switch_for_unbound_evaluation(tmp_path):
    model = create_chat_model(openai_config(tmp_path), stream=False)
    try:
        assert model._gateway_group is None
    finally:
        await model.client.close()
        await model._fallback.client.close()


@pytest.mark.parametrize("mode", ["chat", "summary", "stream"])
async def test_openai_failover_wire(tmp_path, monkeypatch, mode):
    class Summary(BaseModel):
        goal: str
    config = openai_config(tmp_path)
    model = openai_bound(config, stream=mode=="stream")
    rows, samples = [], []
    def handler(request):
        body = json.loads(request.content)
        rows.append((request.url.host, request.headers["Authorization"], body["model"]))
        if request.url.host == "primary.invalid":
            raise httpx.ConnectTimeout("fixture", request=request)
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert "enable_thinking" not in body and "reasoning_effort" not in body
        assert body["store"] is False and 0 < body["max_completion_tokens"] <= 4096
        if mode=="stream":
            def chunk(delta, reason):
                return "data: "+json.dumps({"id":"chatcmpl-fixture","created":1,"model":body["model"],
                    "object":"chat.completion.chunk","choices":[{"index":0,"delta":delta,"finish_reason":reason}]})+"\n\n"
            return httpx.Response(200,headers={"content-type":"text/event-stream"},
                text=chunk({"role":"assistant","content":"完成"},None)+chunk({},"stop")+"data: [DONE]\n\n")
        return response(body, structured=mode=="summary")
    clients = await wire(model, monkeypatch, handler)
    token = context_usage_sink.set(samples.append)
    try:
        for _ in range(2):
            messages = [UserMsg("buyer", "合成请求")]
            if mode=="summary":
                result = await model.generate_structured_output(messages, Summary)
                assert result.content == {"goal":"背包"}
            elif mode=="stream":
                chunks = [part async for part in await model(messages)]
                assert chunks and chunks[-1].is_last
            else:
                assert (await model(messages)).content[0].text == "完成"
        assert rows == [("primary.invalid","Bearer site-a","fixture"),
                        ("api.openai.com","Bearer site-b","gpt-5.4-mini"),
                        ("api.openai.com","Bearer site-b","gpt-5.4-mini")]
        assert samples[-1]["model_execution"]["requested_model"]=="gpt-5.4-mini"
        assert samples[-1]["model_execution"]["gateway_role"]=="backup"
        assert all(c.is_closed for c in clients)
    finally:
        context_usage_sink.reset(token)
        await model.client.close()


@pytest.mark.parametrize("fault", ["read", "cert", "both", "unauthorized", "limit", "unavailable", "bad_gateway", "timeout", "server", "reset", "proxy", "protocol"])
async def test_openai_no_unsafe_replay(tmp_path, monkeypatch, fault):
    from app.infrastructure.transient import is_transient_error
    model = openai_bound(openai_config(tmp_path))
    attempts = []
    def handler(request):
        attempts.append(request.url.host)
        if request.url.host == "primary.invalid" and fault in ("read", "reset", "proxy", "protocol"):
            raise {"read":httpx.ReadTimeout, "reset":httpx.ReadError, "proxy":httpx.ProxyError,
                   "protocol":httpx.RemoteProtocolError}[fault]("fixture", request=request)
        if fault=="cert":
            raise httpx.ConnectError("tls", request=request) from ssl.SSLCertVerificationError()
        if fault=="both":
            raise httpx.ConnectError("offline", request=request)
        if request.url.host == "primary.invalid":
            return httpx.Response({"unauthorized":401,"limit":429,"unavailable":503,
                                   "bad_gateway":502,"timeout":504,"server":500}[fault],
                                  json={"error":{"message":"fixture"}})
        return response(json.loads(request.content))
    await wire(model, monkeypatch, handler)
    try:
        if fault not in ("cert","both","unauthorized"):
            assert (await model([UserMsg("buyer","合成请求")])).content[0].text=="完成"
        else:
            with pytest.raises(GatewayUnavailable) as caught:
                await model([UserMsg("buyer","合成请求")])
            assert not is_transient_error(caught.value)
        assert attempts==["primary.invalid"]+(["api.openai.com"] if fault not in ("cert","unauthorized") else [])
    finally:
        await model.client.close()

@pytest.mark.parametrize("partial", [False, True])
async def test_openai_first_stream_failure_only(partial, caplog):
    group = GatewayGroup(1, 30, object(), single_pass=True)
    backup = SimpleNamespace(client=SimpleNamespace(close=AsyncMock()))
    attempts = []
    async def invoke(client):
        attempts.append(client)
        async def stream():
            if client is backup:
                yield "backup"
                return
            if partial:
                yield "tool-call-part"
            raise httpx.ReadTimeout("DO_NOT_LOG_BUYER_DATA")
        return stream()
    with caplog.at_level("INFO", logger="app.infrastructure.gateway_ha"):
        stream = await group.run(None, invoke, lambda *_: backup)
        if partial:
            assert await anext(stream) == "tool-call-part"
            with pytest.raises(GatewayUnavailable):
                await anext(stream)
            assert attempts == [None]
            assert "delivered=True" in caplog.text and "gateway_switch" not in caplog.text
        else:
            assert [part async for part in stream] == ["backup"]
            assert attempts == [None, backup]
            backup.client.close.assert_awaited_once()
            assert "target=openai trigger=failure" in caplog.text
            assert "role=backup event=success" in caplog.text
        assert "reason=read_timeout" in caplog.text
        assert "DO_NOT_LOG_BUYER_DATA" not in caplog.text


def test_openai_snapshot_switch_is_scoped_and_deduplicated():
    from ag_ui.core import RunAgentInput
    from app.application.agents.ag_ui_adapter import AGUIRunAdapter
    request = RunAgentInput.model_validate(dict(threadId="test", runId="run", messages=[],
                                               state={}, tools=[], context=[], forwardedProps={}))
    events = []
    adapter = AGUIRunAdapter(request, events.append)
    fallback = SimpleNamespace(type="model.fallback", shopping_session_id="test", payload={"provider":"openai"})
    adapter.on_trade_event(fallback)
    adapter.on_trade_event(fallback)
    snapshots = [e.snapshot for e in events if e.type == "STATE_SNAPSHOT"]
    assert len(snapshots) == 1 and snapshots[0]["openaiFallback"]
    fresh = AGUIRunAdapter(request, events.append, authoritative_state=adapter.state)
    assert not fresh.state.get("openaiFallback")
