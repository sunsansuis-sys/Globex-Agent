"""动态选站的隔离合同。仅使用虚拟时钟、合成任务和内存 HTTP 客户端。"""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from agentscope.message import UserMsg

from app.application.harness.adaptive_routing import Route
from app.infrastructure.context_usage import context_call_kind, context_diagnostic_sink, context_usage_sink
from app.infrastructure.gateway_ha import GatewayGroup, GatewayUnavailable
from app.infrastructure.gateway_scheduler import GatewayScheduler, Workload, estimate_usd, workload_for
from app.infrastructure.llm import create_chat_model
from app.infrastructure.settings import load_settings
from app.infrastructure.throttle import GatewayThrottle
from tests.test_harness_gateway_ha import response, settings, wire


TASK = Workload(1000, 100)
TOOLS = [{"type": "function", "function": {"name": "product_search_tool", "parameters": {"type": "object"}}}]


def ready(primary=None, backup=None, elapsed=(500, 500)):
    scheduler = GatewayScheduler(primary, backup, 128000)
    group = GatewayGroup(3, 30, object(), clock=lambda: 10, scheduler=scheduler)
    for site, delay in zip(scheduler.sites.values(), elapsed):
        for _ in range(2):
            site.record(1, True, delay)
    return group


def choose(group, task=TASK, now=10):
    return group.scheduler.order(group.circuits, task, now)[0]


@pytest.mark.parametrize("price", ["1", "1,2,3", "1,inf", "-1,2", "NaN,3", "1,a", "1e309,0"])
def test_rates_and_rollback(monkeypatch, price):
    monkeypatch.setenv("LLM_GATEWAY_PRIMARY_USD_PER_MILLION", price)
    monkeypatch.setenv("LLM_GATEWAY_HA_ENABLED", "1")
    monkeypatch.setenv("LLM_GATEWAY_SCHEDULER_ENABLED", "1")
    with pytest.raises(ValueError, match="LLM_GATEWAY_PRIMARY"):
        load_settings(require_llm_key=False)
    monkeypatch.setenv("LLM_GATEWAY_SCHEDULER_ENABLED", "0")
    cfg = load_settings(require_llm_key=False)
    assert cfg.gateway_primary_price is None and not cfg.gateway_scheduler_enabled


def test_nominal_cost_requires_known_usage_and_price(monkeypatch):
    monkeypatch.setenv("LLM_GATEWAY_HA_ENABLED", "1")
    monkeypatch.setenv("LLM_GATEWAY_SCHEDULER_ENABLED", "1")
    monkeypatch.setenv("LLM_GATEWAY_PRIMARY_USD_PER_MILLION", "2.5, 5")
    cfg = load_settings(require_llm_key=False)
    assert estimate_usd(cfg.gateway_primary_price, 1000, 500) == pytest.approx(.005)
    assert estimate_usd((0, 0), 1, 1) == 0
    assert estimate_usd(None, 5, 2) is None
    assert estimate_usd((1, 1), None, 5) is None
    assert estimate_usd((1, 1), 5, -1) is None
    assert estimate_usd((1, 1), True, 3) is None


def test_cost_depends_on_request_shape_and_missing_is_not_free():
    group = ready((5, 1), (1, 5))
    assert choose(group) == "backup"
    assert choose(group, Workload(100, 1000)) == "primary"
    assert choose(ready((5, 1), None)) == "primary"
    assert choose(ready((0, 0), (0, 0))) == "primary"
    assert choose(ready(None, None, (500, 300))) == "backup"


def test_latency_guard_hysteresis_health_and_expiration():
    assert choose(ready((100, 100), (0, 0), (500, 770))) == "primary"
    group = ready((5, 5), (1, 1))
    assert choose(group) == "backup"
    scheduler = group.scheduler
    scheduler.prices["backup"] = (5.1, 5.1)
    assert choose(group) == "backup"
    site = scheduler.sites["backup"]
    site.record(10, False, 0)
    assert choose(group) == "primary"
    assert choose(group, now=131) == "primary"
    assert not site.successes and site.latency_ms is None and not site.failure_rate


def test_latency_shift_uses_next_request_and_ignores_neutral():
    group = ready((4, 8), (1, 2))
    assert choose(group) == "backup"
    s = group.scheduler
    s.finish("backup", s.begin("backup", 10), 12, "success")
    assert choose(group, now=12) == "primary" and s.refresh is None
    for result in ("stale", "neutral"):
        s.finish("backup", s.begin("backup", 12), 20, result)
    assert s.sites["backup"].latency_ms == 2000
    assert not s.sites["backup"].active


def test_warmup_limits_parallel_sampling():
    group = ready()
    site = group.scheduler.sites["backup"]
    site.initialized = False
    site.successes = 0
    assert choose(group) == "backup"
    started = group.scheduler.begin("backup", 10)
    assert choose(group) == "primary"
    group.scheduler.finish("backup", started, 11, "success")
    assert choose(group, now=11) == "backup"


def test_expired_slow_site_refreshed_once_per_window():
    group = ready((4, 8), (1, 2), (500, 900))
    primary, backup = group.scheduler.sites.values()
    primary.record(115, True, 500)
    assert choose(group, now=122) == "backup"
    assert backup.latency_ms is None and backup.successes == 0
    backup.record(123, True, 900)
    assert choose(group, now=124) == "primary"
    assert backup.successes == 1 and backup.latency_ms == 900


def fake_backup(*_):
    return SimpleNamespace(client=SimpleNamespace(close=AsyncMock()))


async def test_circuit_precedes_rank_and_half_open_single_flight():
    group = ready((10, 10), (0, 0))
    group.circuits["backup"].until = 11
    invoke = AsyncMock(return_value="ok")
    await group.run("primary", invoke, fake_backup, workload=TASK)
    invoke.assert_awaited_once_with("primary")
    group.circuits["primary"].until = 20
    with pytest.raises(GatewayUnavailable):
        await group.run("primary", invoke, fake_backup, workload=TASK)
    group.clock = lambda: 11
    entered, release = asyncio.Event(), asyncio.Event()
    async def wait(_):
        entered.set()
        await release.wait()
        return "ok"
    task = asyncio.create_task(group.run("primary", wait, fake_backup, workload=TASK))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(GatewayUnavailable):
        await group.run("primary", invoke, fake_backup, workload=TASK)
    release.set()
    assert await task == "ok"
    assert not group.circuits["backup"].until and not group.scheduler.sites["backup"].active


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("timeout"), asyncio.CancelledError(), ValueError("bad")])
async def test_uncertain_backup_error_never_replays(failure):
    group = ready((3, 3), (1, 1))
    invoke = AsyncMock(side_effect=failure)
    with pytest.raises(type(failure)):
        await group.run("primary", invoke, fake_backup, workload=TASK)
    assert invoke.await_count == 1 and invoke.await_args.args[0] != "primary"
    assert group.scheduler.sites["backup"].active == 0


async def test_stream_settles_at_end_and_cannot_restart_on_other_site():
    group = ready((3, 3), (1, 1))
    async def completed():
        yield "part"
    async def broken():
        yield "part"
        raise httpx.ConnectError("mid-stream")
    invoke = AsyncMock(side_effect=[completed(), broken()])
    result = await group.run("primary", invoke, fake_backup, workload=TASK)
    assert group.scheduler.sites["backup"].active == 1
    group.clock = lambda: 12
    assert [part async for part in result] == ["part"]
    assert group.scheduler.sites["backup"].latency_ms == 2000
    result = await group.run("primary", invoke, fake_backup, workload=TASK)
    with pytest.raises(httpx.ConnectError):
        _ = [part async for part in result]
    assert invoke.await_count == 2
    assert all(s.active == 0 for s in group.scheduler.sites.values())


async def test_other_business_can_report_failure_without_latency_bias():
    group = ready((1, 1), (3, 3))
    invoke = AsyncMock(side_effect=httpx.ReadTimeout("synthetic"))
    with pytest.raises(httpx.ReadTimeout):
        await group.run("primary", invoke, fake_backup)
    assert choose(group) == "backup"
    assert group.scheduler.sites["primary"].latency_ms == 500


async def test_eligibility_and_window():
    model = SimpleNamespace(_globex_runtime={}, extra_body=None, context_size=128000,
                            parameters=SimpleNamespace(max_tokens=8192), _fallback=None,
                            model="test", count_tokens=AsyncMock(return_value=100))
    async def check(tools=TOOLS, window=64000):
        return await workload_for(model, [], tools, {"max_completion_tokens": 1536}, window)
    assert await check() == Workload(150, 1536)
    assert await check([]) is None
    for name in ("place_order_tool", "cancel_order_tool", "approval", "unknown", [], None):
        assert await check(TOOLS + [{"type": "function", "function": {"name": name}}]) is None
    for kind in ("summary", "continuation"):
        token = context_call_kind.set(kind)
        try:
            assert await check() is None
        finally:
            context_call_kind.reset(token)
    model._adaptive_route = Route("protected", "trade")
    assert await check() is None
    model._adaptive_route = Route("simple", "sku_answer", 512, True)
    assert await check([]) == Workload(150, 512)
    model._fallback = object()
    assert await check([]) is None
    model._fallback = None
    model.extra_body = {"enable_thinking": True}
    assert await check() is None
    model.extra_body = None
    model.count_tokens.return_value = 6000
    assert await check(window=16384) is None
    model.count_tokens.side_effect = OSError("unavailable")
    assert await check() is None


async def test_sdk_backup_first_safe_recovery_accounting_and_privacy(tmp_path, monkeypatch):
    cfg = settings(tmp_path, gateway_scheduler_enabled=True, gateway_primary_price=(4, 8),
                   gateway_backup_price=(1, 2))
    model = create_chat_model(cfg, stream=False, throttle=GatewayThrottle(1, 0))
    group = model._gateway_group
    group.clock = lambda: 10
    for site in group.scheduler.sites.values():
        site.record(1, True, 500)
        site.record(2, True, 500)
    calls, events, samples = [], [], []
    def handler(request):
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "synthetic"}})
        return response(json.loads(request.content))
    sessions = await wire(model, monkeypatch, handler)
    usage = context_usage_sink.set(samples.append)
    diag = context_diagnostic_sink.set(events.append)
    try:
        result = await model([UserMsg("buyer", "合成查询")], tools=TOOLS)
        assert result.content[0].text == "完成"
        assert calls == ["secondary.invalid", "primary.invalid"]
        assert sessions[0].is_closed
        assert [s["model_execution"]["estimated_cost_usd"] for s in samples] == [None, .0004]
        decision = next(e for e in events if e["type"] == "gateway_schedule")
        assert decision["preferred"] == "backup" and decision["price_comparable"]
        assert all(x not in str(events) for x in ("合成查询", "site-a", "site-b", "invalid"))
        assert choose(group) == "primary"
    finally:
        context_usage_sink.reset(usage)
        context_diagnostic_sink.reset(diag)
        await model.client.close()


async def test_requires_ha_and_two_sites_and_separates_price_config(tmp_path):
    cfg = settings(tmp_path, gateway_scheduler_enabled=True)
    throttle = GatewayThrottle(1, 0)
    models = []
    def build(**kwargs):
        model = create_chat_model(replace(cfg, **kwargs), stream=False, throttle=throttle)
        models.append(model)
        return model._gateway_group
    try:
        assert build(gateway_ha_enabled=False) is None
        assert build(gateway_backup_url="", gateway_backup_key="").scheduler is None
        assert build(gateway_scheduler_enabled=False).scheduler is None
        group = build()
        assert group.scheduler is build().scheduler
        assert group.scheduler is not build(gateway_primary_price=(1, 2)).scheduler
    finally:
        for model in models:
            await model.client.close()
