"""实际模型客户端、响应桩与会话快照，验证自适应策略不能绕过预算与身份。"""
import asyncio
from copy import copy
from dataclasses import replace
from hashlib import sha256
import json
from unittest.mock import AsyncMock

import pytest
from agentscope.message import TextBlock, UserMsg
from agentscope.model import ChatResponse, ChatUsage

from app.application.agents.model_selection import close_agent_model
from app.application.harness.adaptive_routing import plan_route
from app.application.harness.agent_latency import simple_target
from app.infrastructure.budget import init_budget
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.context_latency import latency_middlewares
from app.infrastructure.context_usage import context_call_kind, context_diagnostic_sink, context_usage_sink
from app.infrastructure.llm import create_chat_model, StreamClosingOpenAIChatModel
from app.infrastructure.model_routing import select_model
from app.infrastructure.model_transport import gateway_client_options
from app.infrastructure.operational_metrics import begin_request, finish_request
from app.infrastructure.settings import load_settings
from app.infrastructure.throttle import GatewayThrottle
from scripts.eval.harness.contracts import load_suite
from tests.test_retrieval import _settings

SKU = simple_target("核对P1003-S1库存")
ROUTE = plan_route("main", SKU, "catalog")
URL = "https://example.org/v1"
DIRECT = sha256(URL.encode()).hexdigest()
MESSAGES = [UserMsg("synthetic", "核对P1003-S1库存")]


def config(tmp_path, **kwargs):
    return replace(_settings(tmp_path), llm_api_key="synthetic", llm_base_url=URL,
                   llm_model="primary", llm_fallback_model="secondary", llm_direct_gateway_sha256=DIRECT,
                   llm_max_retries=0, **kwargs)


def test_only_explicit_routing(monkeypatch):
    for var in ("ADAPTIVE_ROUTING_ENABLED","AGENT_LATENCY_ENABLED","SEARCH_CONTROLLER_ENABLED",
                "SEARCH_GOVERNANCE_ENABLED","SEARCH_PLANNER_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    settings = load_settings(require_llm_key=False)
    assert not settings.adaptive_routing_enabled and not latency_middlewares(settings,"main")
    monkeypatch.setenv("ADAPTIVE_ROUTING_ENABLED","1")
    settings = load_settings(require_llm_key=False)
    assert settings.search_planning_active and not settings.search_controller_enabled
    assert latency_middlewares(settings, "main")[0].adaptive
    strategies = load_suite()["strategies"]
    assert strategies["adaptive_routing"]["overrides"] == {
        **strategies["agent_latency"]["overrides"], "adaptive_routing_enabled": True}


def test_route_matrix_preserves_protected_paths():
    assert ROUTE.allow_secondary and ROUTE.output_cap == 512
    assert plan_route("main",SKU,"answer").output_cap == 768
    pair = simple_target("推荐两款背包")
    assert plan_route("main",pair,"catalog").allow_secondary
    compare = plan_route("search",pair,"answer")
    assert not compare.allow_secondary and compare.output_cap == 1536
    assert not plan_route("main",pair,"clarify").allow_secondary
    for role,target,mode in [("trade",SKU,"catalog"), ("main",None,"catalog"),
                             ("main",SKU,"normal"), ("search",simple_target("推荐十款背包"),"answer")]:
        route = plan_route(role,target,mode)
        assert route.output_cap is None and not route.allow_secondary


def test_gateway_scope_and_env_rollback(tmp_path, monkeypatch):
    from app.infrastructure import settings
    monkeypatch.setattr(settings, "PROJECT_ROOT",tmp_path)
    monkeypatch.delenv("LLM_DIRECT_GATEWAY_SHA256", raising=False)
    assert settings._direct_gateway_digest() == ""
    (tmp_path/"configs").mkdir()
    (tmp_path/"configs"/"llm-direct.local").write_text(DIRECT,encoding="utf-8")
    assert settings._direct_gateway_digest() == DIRECT
    monkeypatch.setenv("LLM_DIRECT_GATEWAY_SHA256","")
    assert settings._direct_gateway_digest() == ""
    assert gateway_client_options("https://other.test/v1",DIRECT)=={"max_retries":0}
    assert gateway_client_options(URL,"")=={"max_retries":0}
    for url in ("http://example.org","https://user@example.org"):
        assert "http_client" not in gateway_client_options(url,sha256(url.encode()).hexdigest())


@pytest.fixture
async def model(tmp_path):
    init_budget(0)
    m = create_chat_model(config(tmp_path),stream=False,throttle=GatewayThrottle(1,0))
    try:
        yield m
    finally:
        init_budget(0)
        await m.client.close()
        await m._fallback.client.close()


async def test_primary_and_secondary_are_distinct_direct_clients(model):
    assert model.client._client is not model._fallback.client._client
    for m in [model,model._fallback]:
        assert not m.client._client.trust_env and not m.client._client.follow_redirects


async def test_profile_identity_and_capacity(model,monkeypatch):
    primary = {"profile_id":"current-gateway", "quota_group":"same", "fallback":{"fingerprint":"f"}}
    secondary = {"profile_id":"current-fallback","quota_group":"same","fingerprint":"f"}
    model._globex_runtime = primary
    model._fallback._globex_runtime = secondary
    assert (await select_model(model,ROUTE,MESSAGES,[],{})).secondary
    for key,value in (("profile_id","custom-x"),("quota_group","other"),("fingerprint","changed"),
                      ("thinking","on")):
        model._fallback._globex_runtime = {**secondary,key:value}
        assert not (await select_model(model,ROUTE,MESSAGES,[],{})).secondary
    model._fallback._globex_runtime = secondary
    for override in ({"profile_id":"custom-x"},{"thinking":"on"}):
        model._globex_runtime = {**primary,**override}
        result = await select_model(model,ROUTE,MESSAGES,[],{})
        assert result.output_cap is None and not result.secondary
    model._globex_runtime = primary
    monkeypatch.setattr(model._fallback,"count_tokens",AsyncMock(return_value=50000))
    assert (await select_model(model,ROUTE,MESSAGES,[],{})).reason == "secondary_capacity"
    monkeypatch.setattr(model._fallback,"count_tokens",AsyncMock(side_effect=ValueError("counter")))
    assert (await select_model(model,ROUTE,MESSAGES,[],{})).reason == "counter_unavailable"


async def test_mismatched_gateway_or_missing_secondary(model):
    m = copy(model)
    m._fallback = None
    assert (await select_model(m,ROUTE,MESSAGES,[],{})).reason == "no_secondary"
    model._fallback.client.base_url = "https://other.test/v1"
    assert (await select_model(model,ROUTE,MESSAGES,[],{})).reason == "different_gateway"


def response():
    return ChatResponse(content=[TextBlock(text="ok")],is_last=True,
                        usage=ChatUsage(input_tokens=45,output_tokens=5,time=0.1))


@pytest.mark.parametrize("outcome", ["success","timeout","invalid","cancel"])
async def test_attempt_accounting_and_no_replay_after_cancel(model,monkeypatch,outcome):
    seen, samples, events = [], [], []
    async def send(client,messages,tools,choice,**kwargs):
        seen.append((client.model,kwargs.get('max_completion_tokens')))
        if client.model == "secondary":
            if outcome=="timeout":
                raise RuntimeError("connection timeout")
            if outcome=="invalid":
                raise ValueError("bad request")
            if outcome=="cancel":
                raise asyncio.CancelledError
        return response()
    monkeypatch.setattr(StreamClosingOpenAIChatModel,"__call__",send)
    scoped = copy(model)
    scoped._adaptive_route = ROUTE
    sink = context_usage_sink.set(samples.append)
    diagnostics = context_diagnostic_sink.set(events.append)
    meter = begin_request()
    budget = init_budget(20000)
    try:
        if outcome in {"success","timeout"}:
            await scoped(MESSAGES,max_tokens=220)
        else:
            with pytest.raises(ValueError if outcome=="invalid" else asyncio.CancelledError):
                await scoped(MESSAGES,max_tokens=220)
    finally:
        context_usage_sink.reset(sink)
        context_diagnostic_sink.reset(diagnostics)
        record = finish_request(meter)
    assert seen == [("secondary",220)] + ([("primary",220)] if outcome=="timeout" else [])
    assert len(samples)==len(seen)==record["model_calls"]
    assert record["routed_recoveries"] == int(outcome=="timeout")
    assert record["routed_secondary_attempts"] == 1
    assert record["routed_secondary_unknown"] == int(outcome!="success")
    assert record["routed_secondary_tokens_observed"] == (50 if outcome=="success" else 0)
    assert record["fallbacks"] == 0 and budget.reserved == 0
    assert not hasattr(model,"_adaptive_route")
    assert events[0]["output_cap"]==220 and events[0]["secondary"]


async def test_disabled_summary_and_stricter_caps(model,monkeypatch):
    seen=[]
    async def send(client,messages,tools,choice,**kwargs):
        seen.append((client.model,kwargs.get("max_completion_tokens")))
        return response()
    monkeypatch.setattr(StreamClosingOpenAIChatModel,"__call__",send)
    m = copy(model)
    m._adaptive_route=ROUTE
    model.parameters.max_tokens=120
    model._fallback.parameters.max_tokens=100
    await asyncio.gather(model(MESSAGES),m(MESSAGES))
    token=context_call_kind.set("summary")
    try:
        await m(MESSAGES)
    finally:
        context_call_kind.reset(token)
    assert seen.count(("primary",None))==2 and ("secondary",100) in seen
    assert model.parameters.max_tokens==120
    init_budget(1)
    assert (await m(MESSAGES)).metadata["budget_fallback"]
    assert len(seen)==3


@pytest.mark.parametrize("sku", [True,False])
async def test_end_to_end_http_selection_and_limits(tmp_path,monkeypatch,sku):
    """保留模型注册快照、AgentScope、目录与计量，只替换 HTTP 传输。"""
    import httpx
    from app.application.agents import search_agent
    from app.application.harness.search_governance import search_turn
    from app.application.usecases.catalog_search import CatalogSearchUseCase
    from app.infrastructure.eventbus import TradeEventBus
    from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
    from app.infrastructure.resilience import CircuitBreakerRegistry
    from tests.test_model_runtime_counting import mock_client, profile, response as http_response
    def registered(name, model_id, **extra):
        return profile(name, model_id=model_id, quota_group="same", base_url=URL,
                       reasoning_parameters={}, **extra)
    runtime = registered("current-gateway","primary",fallback=registered("current-fallback","secondary"))
    cfg = config(tmp_path, adaptive_routing_enabled=True, search_controller_enabled=True,
                 context_strategy="layered")
    monkeypatch.setattr(search_agent,"create_chat_model",
                        lambda *a,**k: create_chat_model(*a,stream=False,**k))
    owner = ("synthetic","session")
    question = "查询P1003-S1的当前库存" if sku else "推荐两款背包"
    requests, samples = [], []
    def send(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests)>1:
            return http_response(body)
        args = {"sku_id":"P1003-S1"} if sku else {"normalized_query":"背包","product_type":"背包"}
        message = {"role":"assistant","content":None,"tool_calls":[{"id":"call","type":"function",
            "function":{"name":"product_search_tool","arguments":json.dumps(args)}}]}
        return httpx.Response(200,json={"id":"case1","object":"chat.completion","created":1,
            "model":body["model"],"choices":[{"index":0,"message":message,"finish_reason":"tool_calls"}],
            "usage":{"prompt_tokens":60,"completion_tokens":10,"total_tokens":70}})
    token = ShoppingContext.set(ShoppingContextSnapshot("session","synthetic","zh-CN","CNY",
                                                        model_runtime=runtime))
    sink = context_usage_sink.set(samples.append)
    meter = begin_request()
    agent = None
    try:
        agent = search_agent.SearchAgentFactory(cfg,CatalogSearchUseCase(InMemoryProductRepository(),
                hybrid_enabled=True),TradeEventBus(),None,CircuitBreakerRegistry(failure_threshold=3,
                reset_seconds=30),GatewayThrottle(2,0)).build()
        for client in (agent.model,agent.model._fallback):
            assert not client.client._client.trust_env
            await mock_client(client,send)
        with search_turn(request=question,owner=owner):
            await agent.reply(UserMsg(owner[0],question))
        assert not hasattr(agent.model,"_adaptive_route")
        assert agent.model.model=="primary" and agent.model.parameters.max_tokens==4096
    finally:
        summary=finish_request(meter)
        context_usage_sink.reset(sink)
        ShoppingContext.reset(token)
        await close_agent_model(agent)
    expected=["secondary","secondary" if sku else "primary"]
    assert [r["model"] for r in requests]==expected
    assert [r["max_completion_tokens"] for r in requests]==([512,768] if sku else [768,1536])
    assert len(requests[0]["tools"])==1 and not requests[-1].get("tools")
    assert [s["model_execution"]["requested_model"] for s in samples]==expected
    assert all(s["model_execution"]["response_model_matches"] for s in samples)
    assert summary["model_calls"]==2 and summary["routed_secondary_unknown"]==0
    assert summary["routed_secondary_tokens_observed"]==(160 if sku else 70)


async def test_smaller_declared_window_fails_back_before_any_attempt(tmp_path):
    cfg = config(tmp_path, adaptive_routing_enabled=True, llm_fallback_context_size=16384)
    model = create_chat_model(cfg,stream=False)
    try:
        assert model.context_size == 128000 and model._fallback.context_size == 16384
        model._fallback.count_tokens = AsyncMock(return_value=5000)
        selection = await select_model(model,ROUTE,MESSAGES,[],{})
        assert not selection.secondary and selection.reason=="secondary_capacity"
    finally:
        await model.client.close()
        await model._fallback.client.close()


async def test_stream_failure_never_replays_a_started_answer(model,monkeypatch):
    attempts=[]
    async def stream():
        yield ChatResponse(content=[TextBlock(text="第一段")],is_last=False)
        raise RuntimeError("stream timeout")
    async def send(client,*args,**kwargs):
        attempts.append(client.model)
        return stream()
    monkeypatch.setattr(StreamClosingOpenAIChatModel,"__call__",send)
    m=copy(model)
    m._adaptive_route=ROUTE
    budget=init_budget(20000)
    meter=begin_request()
    try:
        result=await m(MESSAGES)
        assert (await anext(result)).content[0].text=="第一段"
        with pytest.raises(RuntimeError,match="stream timeout"):
            await anext(result)
    finally:
        summary=finish_request(meter)
    assert attempts==["secondary"] and budget.reserved==0
    assert summary["model_calls"]==1 and summary["routed_secondary_unknown"]==1


async def test_global_budget_takes_priority(model):
    budget=init_budget(1000)
    budget.charge("previous",900)
    choice=await select_model(model,ROUTE,MESSAGES,[],{})
    assert not choice.secondary and choice.reason=="global_budget"


@pytest.mark.parametrize("failure",["connect","certificate","timeout","write","read","private","changed"])
async def test_dns_handoff_only_before_send(failure,monkeypatch):
    import httpx
    import socket
    import ssl
    from app.infrastructure.model_transport import DirectGatewayTransport
    loop=asyncio.get_running_loop()
    # 纯内存桩，仅检验 DNS 轮换和 HTTP 合同，不建立任何外部连接。
    answers=["127.0.0.1"] if failure=="private" else ["8.8.8.8","1.1.1.1"]
    records=[(socket.AF_INET,socket.SOCK_STREAM,6,"",(ip,443)) for ip in answers]
    monkeypatch.setattr(loop,"getaddrinfo",AsyncMock(return_value=records))
    import httpcore
    calls, writes = [], []

    class Stream(httpcore.AsyncMockStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert server_hostname == "example.org" and ssl_context.check_hostname
            if len(calls) == 1:
                if failure == "certificate":
                    raise httpcore.ConnectError("TLS") from ssl.SSLCertVerificationError("invalid")
                if failure in {"connect", "timeout"}:
                    raise (httpcore.ConnectError if failure == "connect" else httpcore.ConnectTimeout)("failure")
            return self

        async def write(self, buffer, timeout=None):
            writes.append(buffer)
            if failure == "write":
                raise httpcore.WriteTimeout("failure")

        async def read(self, max_bytes, timeout=None):
            if failure == "read":
                raise httpcore.ReadTimeout("failure")
            return await super().read(max_bytes,timeout)

    async def connect(ip, port, **kw):
        calls.append(ip)
        return Stream([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])

    transport=DirectGatewayTransport("example.org",443)
    monkeypatch.setattr(transport.backend.network,"connect_tcp",connect)
    async with httpx.AsyncClient(transport=transport) as client:
        if failure in {"connect","timeout"}:
            result=await client.post(URL,content=b"request")
            assert result.url.host=="example.org" and calls==answers
            assert b"Host: example.org" in writes[0] and writes.count(b"request")==1
        else:
            with pytest.raises(httpx.TransportError):
                await client.post("https://other.test/" if failure=="changed" else URL,content=b"request")
            assert len(calls)==(0 if failure in {"changed","private"} else 1)
            assert len(writes)==0 or failure in {"write","read"}


@pytest.mark.parametrize("stop",["fifth","deadline","cancel"])
async def test_multi_address_tls_only_one_http_body(monkeypatch,stop):
    import httpcore
    import httpx
    from app.infrastructure.model_transport import DirectGatewayTransport
    records=[(2,1,6,"",(f"8.8.8.{i}",443)) for i in range(1,6)]
    monkeypatch.setattr(asyncio.get_running_loop(),"getaddrinfo",AsyncMock(return_value=records))
    opened, closed, sent = [], [], []
    started = asyncio.Event()

    class Stream(httpcore.AsyncMockStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            started.set()
            if self.ip != "8.8.8.5":
                await asyncio.Event().wait()
            return self

        async def aclose(self):
            closed.append(self.ip)
            await super().aclose()

        async def write(self, buffer, timeout=None):
            sent.append((self.ip,buffer))

    async def connect(ip,port,**kw):
        opened.append(ip)
        stream=Stream([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])
        stream.ip=ip
        return stream

    transport=DirectGatewayTransport("example.org",443)
    monkeypatch.setattr(transport.backend.network,"connect_tcp",connect)
    async with httpx.AsyncClient(transport=transport) as client:
        task=asyncio.create_task(client.post(URL,content=b"payload",timeout=.1 if stop=="deadline" else 5))
        await asyncio.wait_for(started.wait(),2)
        if stop=="fifth":
            assert (await task).content==b"ok"
            assert {ip for ip,_ in sent}=={"8.8.8.5"}
            assert [buf for _,buf in sent].count(b"payload")==1
        else:
            if stop=="cancel":
                task.cancel()
            with pytest.raises(asyncio.CancelledError if stop=="cancel" else httpx.ConnectTimeout):
                await task
            assert not sent
    assert sorted(opened)==sorted(closed)
