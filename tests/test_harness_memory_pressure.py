"""离线控制回归。只注入数字，不耗尽宿主内存。"""
import asyncio
import json
import secrets
import sys

import httpx
import pytest
from fastapi import FastAPI

from app.application.agents.main_agent import SessionRegistry
from app.application.agents.orchestrator import MainAgentOrchestrator
from app.application.harness.parallel_learning import rolling_report
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.gc_pressure import GCPressure
from app.infrastructure.latency_budget import LatencyPolicy, latency_scope
from app.infrastructure.memory_pressure import MemoryPolicy, MIB, process_rss
from app.infrastructure.parallel_reads import read_pair
from app.infrastructure.resource_lifecycle import ResourcePolicy
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from tests.test_harness_resource_lifecycle import seed


@pytest.fixture
def local(monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    return registry


def runner(mode="enforce", *, parallel=True, lifecycle="enforce"):
    policy = ResourcePolicy(mode=lifecycle, max_idle=16, idle_seconds=120, interval_seconds=20,
                            memory=MemoryPolicy(mode=mode, rss_budget_mb=100))
    latency = LatencyPolicy("enforce", parallel_enabled=parallel, adaptive_parallel=parallel)
    return MainAgentOrchestrator(SessionRegistry(None, None), TradeEventBus(), None,
                                 resource_policy=policy, latency_policy=latency)


def step(controller, percent):
    controller.memory.sample(None if percent is None else percent*MIB)
    return controller.snapshot()["memory"]["history"][-1]


@pytest.mark.parametrize("arg", [
    dict(rss_budget_mb=-1), dict(rss_budget_mb=True), dict(mode="observe"), dict(mode="invalid"),
    dict(interval_seconds=0), dict(high_percent=95), dict(critical_percent=101),
    dict(recovery_percent=81), dict(gc_pause_ms=0),
])
def test_reject_invalid_settings(arg):
    with pytest.raises(ValueError):
        MemoryPolicy(**arg)


def test_config(monkeypatch):
    monkeypatch.delenv("MEMORY_PRESSURE_MODE", raising=False)
    assert load_settings(require_llm_key=False).resource_policy.memory.mode == "off"
    monkeypatch.setenv("MEMORY_PRESSURE_MODE", "enforce")
    monkeypatch.setenv("MEMORY_RSS_BUDGET_MB", "512")
    monkeypatch.setenv("RESOURCE_LIFECYCLE_MODE", "observe")
    with pytest.raises(ValueError):
        load_settings(require_llm_key=False)
    monkeypatch.setenv("RESOURCE_LIFECYCLE_MODE", "enforce")
    assert load_settings(require_llm_key=False).resource_policy.memory.rss_budget_mb == 512
    with pytest.raises(ValueError):
        runner("observe", lifecycle="off")
    assert "memory" not in runner("off").resources.snapshot()


def test_current_rss():
    if sys.platform in ("win32", "linux"):
        assert process_rss() > 0


def test_hysteresis_and_missing_samples(local):
    c = runner().resources
    assert [step(c, v)["level"] for v in (80, 79, 80, 80)] == ["normal"]*3+["guarded"]
    assert c._limits == (8,60,10)
    assert step(c,95)["level"] == "critical"
    assert c._limits == (4,30,5)
    assert [step(c, v)["level"] for v in (70,70,85,70,70,70)] == ["critical"]*5+["guarded"]
    assert all(step(c,70)["level"] == "guarded" for _ in range(5))
    assert [step(c,65)["level"] for _ in range(3)] == ["guarded","guarded","normal"]
    step(c,101)
    for i in range(3):
        row = step(c,None)
        assert row["action"] == "unavailable" and row["percent"] is None
        assert row["applied"]["max_idle"] == (4 if i < 2 else 16)
    assert not local.parallel_governor._memory_caps
    for _ in range(65):
        step(c,50)
    assert len(c.snapshot()["memory"]["history"]) == 60


async def test_observe_leaves_idle_and_permits_untouched(local):
    o = runner("observe")
    for i in range(10):
        seed(o, str(i))
    row = step(o.resources, 99)
    await o.resources.sweep()
    assert row["proposed"]["groups"] == 0 and row["applied"]["groups"] == 4
    assert len(o._sessions._agents) == 10 and not local.parallel_governor._memory_caps
    assert step(runner(parallel=False).resources,99)["applied"]["groups"] is None


async def test_expires_only_unlocked_saved_agents_and_rechecks_ttl(local):
    o = runner()
    c = o.resources
    c.clock = lambda: 0
    first = seed(o, "one")
    seed(o, "two")
    seed(o, "three")
    seed(o, "four")
    c.acquire("four")
    c.clock = lambda: 35
    step(c, 98)
    async with o._session_locks.setdefault("three", asyncio.Lock()):
        await c.sweep()
        assert set(o._sessions._agents) == {"three","four"}
    first.model.client.close.assert_awaited_once()
    seed(o, "five")
    c.clock = lambda: 70
    async def recover():
        for _ in range(6):
            step(c,50)
    o._sessions._agents["three"].model.client.close.side_effect = recover
    await c.sweep()
    assert set(o._sessions._agents) == {"four","five"}


def test_support_signals_expire_and_cannot_trigger_without_rss(monkeypatch, local):
    now = 0
    monkeypatch.setattr(metrics, "perf_counter", lambda: now)
    local.gc_pressure = GCPressure(lambda: int(now * 1e9))
    c = runner().resources
    local.track_memory("reader",True)
    for i in range(8):
        metrics.finish_request(metrics.RequestObservation(started=now), "cancelled" if i == 0 else "success")
    assert local.memory_latency() == (7,None)
    obs = metrics.RequestObservation(started=now)
    now = 10
    metrics.finish_request(obs,"success")
    assert local.memory_latency() == (8,10000)
    g = local.gc_pressure
    g.enter()
    try:
        info = dict(generation=2, collected=1, uncollectable=0)
        g._collect("start",info)
        now += 0.1
        g._collect("stop",info)
    finally:
        g.leave()
    assert "gc_pause" in step(c,40)["signals"]
    assert "gc_pause" not in step(c,40)["signals"]
    for i in range(16):
        c.acquire(str(i))
    for _ in range(3):
        assert step(c,50)["level"] == "normal"
    step(c,72)
    row = step(c,72)
    assert row["signals"] == ["slow_p95","load"] and row["level"] == "guarded"
    assert step(c,85)["level"] == "guarded"
    assert step(c,85)["level"] == "critical"
    now += 61
    assert step(c,55)["p95_ms"] is None


async def test_real_read_pair_preserves_results_and_live_permit(local):
    o = runner()
    governor = local.parallel_governor
    policy = o._latency_policy
    with latency_scope(policy) as b:
        b.parallel_eligible = True
        permit, _ = governor.acquire("preferences", 2000, policy.parallel_limits)
        assert permit
        step(o.resources,99)
        assert governor.snapshot()["active"] == 1
        events = []
        async def read(i):
            events.append(i)
            await asyncio.sleep(0)
            events.append(-i)
            return i
        assert await read_pair("preferences",lambda: read(1),lambda: read(2)) == (1,2)
        assert events == [1,-1,2,-2]
        assert b.parallel_decisions[-1]["reason"] == "memory_pressure"
        report = rolling_report([("success",dict(mode="enforce",parallel_control={
            "profile":"current","decisions":b.parallel_decisions}))],"current")
        assert report["ignored"] == 1 and not report["groups"]
        governor.release(permit, "ok")
        await o.resources.stop()
        events.clear()
        assert await read_pair("preferences",lambda: read(1),lambda: read(2)) == (1,2)
        assert events[:2] == [1,2] and governor.snapshot()["active"] == 0


def test_auxiliary_failure_does_not_freeze_caps(local, monkeypatch):
    def failed():
        raise RuntimeError("private-data")
    monkeypatch.setattr(local, "memory_latency", failed)
    c = runner().resources
    assert step(c,101)["level"] == "critical"
    for _ in range(6):
        step(c,50)
    assert c._limits.max_idle == 16 and not local.parallel_governor._memory_caps
    assert c.memory.snapshot()["errors"] == 7 and "private-data" not in json.dumps(c.snapshot())


async def test_controller_shutdown_and_probe_error(local):
    for failed in [False,True]:
        c = runner().resources
        def probe():
            if failed:
                raise OSError("private-text")
            return 99*MIB
        c.memory.probe = probe
        c.start()
        try:
            async with asyncio.timeout(3):
                while not c.memory.snapshot()["history"]:
                    await asyncio.sleep(.005)
            data = c.snapshot()["memory"]
            assert data["errors"] == int(failed) and "private-text" not in json.dumps(data)
            assert bool(local.parallel_governor._memory_caps) != failed
        finally:
            await c.stop()
        assert not local._memory_readers and not local.parallel_governor._memory_caps
        assert c.memory._task is None and c._limits == (16,120,20)


async def test_signed_metrics_only(local):
    api = FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy = IdentityPolicy("hmac",secrets.token_hex(32))
    api.state.metrics_reader_buyers = ("ops",)
    c = runner().resources
    c.acquire("private-test-session")
    step(c,98)
    api.state.resources = c
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        path = "/commerce/rsi/latency"
        assert (await client.get(path)).status_code == 401
        r = await client.get(path,headers={"Authorization":"Bearer "+api.state.identity_policy.issue("ops")})
    assert r.headers["cache-control"] == "no-store" and "private-test-session" not in r.text
    assert r.json()["resource_lifecycle"]["memory"]["history"][-1]["level"] == "critical"
