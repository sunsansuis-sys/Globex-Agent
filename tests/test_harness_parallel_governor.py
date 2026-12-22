"""进程级并行准入、负载反馈与隔离回归。使用虚拟时钟和内存业务服务。"""
import asyncio
from collections import Counter
from dataclasses import replace
import secrets

from fastapi import FastAPI
import httpx
import pytest

from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyBudgetExpired, LatencyPolicy, latency_scope, timed
from app.infrastructure.parallel_governor import ParallelGovernor, ParallelLimits
from app.infrastructure.parallel_reads import read_pair
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.critical_path import run_turn
from scripts.eval.parallel_load import batch, repository, ReadProbe
from tests.test_harness_latency_budget import Clock

LIMITS = ParallelLimits(max_groups=3, max_turns=8, queue_limit=1, min_work_ms=100, target_ms=300, cooldown_ms=1000)
POLICY = LatencyPolicy("enforce", parallel_enabled=True, adaptive_parallel=True, parallel_limits=LIMITS)


@pytest.fixture
def registry(monkeypatch):
    local = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", local)
    return local


@pytest.mark.parametrize("field,value",[
    ("max_groups",0),("max_groups",True),("max_groups",129),("max_turns",0),
    ("queue_limit",-1),("min_work_ms",.1),("target_ms",0),("cooldown_ms",300001)])
def test_limit_validation(field, value):
    with pytest.raises(ValueError):
        replace(LIMITS, **{field:value})


def test_default_and_opt_in(monkeypatch):
    monkeypatch.delenv("LATENCY_PARALLEL_ADAPTIVE_ENABLED",raising=False)
    assert not load_settings(require_llm_key=False).latency_policy.adaptive_parallel
    monkeypatch.setenv("LATENCY_PARALLEL_ADAPTIVE_ENABLED","1")
    monkeypatch.setenv("LATENCY_PARALLEL_MAX_GROUPS","7")
    policy = load_settings(require_llm_key=False).latency_policy
    assert policy.adaptive_parallel and policy.parallel_limits.max_groups == 7
    with pytest.raises(ValueError):
        replace(POLICY, adaptive_parallel=1)
    with pytest.raises(ValueError):
        replace(POLICY, parallel_limits={})


def test_window_backoff_and_no_stale_growth():
    clock = Clock()
    g = ParallelGovernor(clock)
    g.enter(LIMITS)
    def acquire():
        return g.acquire("preferences",1000,LIMITS)[0]
    a,b=acquire(),acquire()
    assert a and b and not acquire()
    g.release(a,"timeout")
    g.release(a,"ok")
    assert g.snapshot()["limit"]==1 and not acquire()
    clock.ms=1001
    assert not acquire()  # 旧请求还在占用最后一个槽位
    g.release(b,"ok")
    for _ in range(3):
        g.release(acquire(),"ok")
    assert g.snapshot()["limit"]==1
    g.release(acquire(),"ok")
    assert g.snapshot()["limit"]==2
    for _ in range(12):
        g.release(acquire(),"ok")
    assert g.snapshot()["limit"]==3
    g.leave()
    end=g.snapshot()
    assert not end["active"] and not end["turns"] and end["outcomes"]["timeout"]==1
    assert end["adjustments"]=={"timeout":1,"increase":2}


def test_prediction_is_group_specific_and_expires():
    clock=Clock()
    g=ParallelGovernor(clock)
    g.enter(LIMITS)
    for ms in (100,120,160,200):
        ticket,_=g.acquire("catalog",400,LIMITS)
        clock.ms+=ms
        g.release(ticket,"ok")
    assert g.snapshot()["p95_ms"]["catalog"]==200
    permit,e=g.acquire("catalog",150,LIMITS)
    assert permit is None and e["reason"]=="work_budget" and e["required_ms"]==200
    assert g.acquire("preferences",150,LIMITS,observe=True)[1]["reason"]=="admitted"
    clock.ms+=61000
    assert g.snapshot()["p95_ms"]["catalog"] is None
    t,_=g.acquire("catalog",200,LIMITS)
    clock.ms+=301
    g.release(t,"ok")
    assert g.snapshot()["last_cut"]=="slow_read"
    with pytest.raises(ValueError):
        g.acquire("private",500,LIMITS)
    g.leave()


async def ok():
    return 1


@pytest.mark.parametrize("mode,parallel,adaptive", [("off",True,True),("enforce",False,True),("enforce",True,False)])
async def test_disabled_has_no_load_state(registry,mode,parallel,adaptive):
    with latency_scope(replace(POLICY,mode=mode,parallel_enabled=parallel,adaptive_parallel=adaptive)) as b:
        if b:
            b.parallel_eligible=True
        await read_pair("preferences",ok,ok)
    assert registry.latency_report()["parallel_load"] is None


async def test_observe_makes_no_changes(registry):
    policy=replace(POLICY,mode="observe")
    result=await run_turn(True,policy=policy,delay=0,shared_registry=registry)
    stats=registry.parallel_governor.snapshot()
    assert stats["shadow"]=={"admitted":3} and not stats["decisions"]
    assert not stats["peak"] and not stats["outcomes"]
    assert not result["latency"]["parallel_applied"]
    assert [j["mode"] for j in result["latency"]["critical_path"]["joins"]]==["serial","existing"]
    assert all(e["observe"] for e in result["latency"]["parallel_control"]["decisions"])


@pytest.mark.parametrize("stage",["session_wait","gateway_queue"])
async def test_wait_pressure_and_cancel(registry,stage):
    ready=asyncio.Event()
    async def wait():
        with latency_scope(POLICY), timed(stage):
            ready.set()
            await asyncio.Future()
    t=asyncio.create_task(wait())
    await asyncio.wait_for(ready.wait(),2)
    try:
        with latency_scope(POLICY) as b:
            b.parallel_eligible=True
            assert await read_pair("preferences",ok,ok)==(1,1)
            assert b.parallel_decisions[-1]["reason"]=="queue_pressure"
            assert not b.parallel_applied
    finally:
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    snapshot=registry.parallel_governor.snapshot()
    assert snapshot["waiting"][stage]==0 and snapshot["turns"]==0
    assert snapshot["adjustments"]=={"queue_pressure":1}


async def test_gateway_health_and_queue_time(registry):
    clock=Clock()
    registry.parallel_governor=ParallelGovernor(clock)
    with latency_scope(POLICY,clock=clock) as b:
        b.parallel_eligible=True
        metrics.observe_gateway("primary","neutral")
        metrics.observe_gateway("untrusted","failure")
        assert registry.parallel_governor.snapshot()["last_cut"] is None
        metrics.observe_gateway("primary","opened")
        metrics.observe_gateway("backup","failure")
        await read_pair("catalog",ok,ok)
        assert b.parallel_decisions[-1]["reason"]=="cooldown"
        clock.ms+=1100
        with timed("gateway_queue"):
            clock.ms+=301
        assert registry.parallel_governor.snapshot()["adjustments"]=={"gateway_health":1,"queue_delay":1}
        clock.ms+=1100
        await read_pair("catalog",ok,ok)
        assert b.parallel_applied
    assert registry.parallel_governor.snapshot()["turns"]==0


async def test_capacity_atomic_and_no_wait_queue(registry):
    ready,finish=asyncio.Event(),asyncio.Event()
    async def held():
        ready.set()
        await finish.wait()
        return 1
    policy=replace(POLICY,parallel_limits=replace(LIMITS,max_groups=1))
    async def pair():
        with latency_scope(policy) as b:
            b.parallel_eligible=True
            await read_pair("preferences",held,held)
    t=asyncio.create_task(pair())
    await asyncio.wait_for(ready.wait(),2)
    try:
        with latency_scope(policy) as b:
            b.parallel_eligible=True
            await asyncio.wait_for(read_pair("hybrid",ok,ok),2)
            assert b.parallel_decisions[0]["reason"]=="capacity"
            assert b.joins[0][1]=="serial"
            assert registry.parallel_governor.snapshot()["active"]==1
    finally:
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    snapshot=registry.parallel_governor.snapshot()
    assert snapshot["active"]==0 and snapshot["peak"]==1 and snapshot["outcomes"]=={"cancelled":1}
    assert not snapshot["adjustments"]


async def test_serial_fallback_still_enforces_deadline(registry):
    clock = Clock()
    async def late():
        clock.ms=6001
    calls=[]
    async def skipped():
        calls.append("called")
    with latency_scope(POLICY,clock=clock) as b:
        b.parallel_eligible=True
        clock.ms=5950
        with pytest.raises(LatencyBudgetExpired):
            await read_pair("preferences",late,skipped)
        assert not calls and not b.parallel_busy
        assert b.parallel_decisions[-1]["reason"]=="work_budget"
    assert not registry.parallel_governor.snapshot()["active"]


@pytest.mark.parametrize("scenario", ["error","timeout","optional"])
async def test_release_all_failure_modes(registry,scenario):
    async def fail():
        if scenario=="timeout":
            raise TimeoutError()
        raise ValueError("private")
    with latency_scope(POLICY) as b:
        b.parallel_eligible=True
        if scenario=="optional":
            assert await read_pair("catalog",ok,fail)==(1,None)
        else:
            with pytest.raises((ValueError,TimeoutError)):
                await read_pair("preferences",ok,fail)
        assert not b.parallel_busy
    stats=registry.parallel_governor.snapshot()
    assert stats["active"]==0 and stats["turns"]==0
    assert stats["outcomes"]=={"timeout" if scenario=="timeout" else "error":1}
    assert "private" not in str(stats)


async def test_protected_and_bounded_decisions(registry):
    with latency_scope(POLICY) as b:
        await read_pair("preferences",ok,ok)
        assert not b.parallel_decisions
        b.parallel_eligible=True
        await read_pair("preferences",ok,ok,serial_only=True)
        assert not b.parallel_decisions
        for _ in range(67):
            await read_pair("preferences",ok,ok)
        report=b.finish()["parallel_control"]
        assert len(report["decisions"])==64 and report["dropped"]==3


async def test_system_pressure_batch_equivalence(registry):
    repos=[repository() for _ in range(9)]
    before,after=ReadProbe(),ReadProbe()
    baseline=await batch(registry,False,9,repos,0,before)
    adaptive=await batch(registry,True,9,repos,0,after)
    assert before.peak==18 and after.peak<=12 and before.current==after.current==0
    assert all(a["result"]==b["result"] and Counter(a["events"])==Counter(b["events"])
               for a,b in zip(baseline,adaptive))
    load=registry.parallel_governor.snapshot()
    assert load["peak"]<=3 and not load["active"] and load["decisions"]["turn_pressure"]>0
    assert load["turns"]==0 and not sum(load["waiting"].values())
    assert sum(load["outcomes"].values())==load["decisions"]["admitted"]


async def test_rsi_and_prometheus_privacy(registry):
    with latency_scope(POLICY) as b:
        b.parallel_eligible=True
        obs=metrics.begin_request()
        await read_pair("preferences",ok,ok)
        public=metrics.finish_request(obs,latency=b)
        assert "parallel_control" not in public["latency"]
    api=FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy=IdentityPolicy("hmac",secrets.token_hex(32))
    api.state.metrics_reader_buyers=("review",)
    path="/commerce/rsi/latency"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
        assert (await client.get(path)).status_code==401
        response=await client.get(path,headers={"Authorization":"Bearer "+api.state.identity_policy.issue("review")})
        assert response.status_code==200 and response.headers["cache-control"]=="no-store"
        data=response.json()
        assert data["parallel_load"]["decisions"]=={"admitted":1}
        assert "trace_id" not in response.text
        assert data["critical_path"]["traces"][0]["parallel_control"]["decisions"][0]["group"]=="preferences"
    assert "globex_parallel_active 0" in registry.prometheus()
