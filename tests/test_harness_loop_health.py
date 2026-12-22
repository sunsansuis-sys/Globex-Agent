"""事件循环探针、隔离边界、回合结算和隐私契约。"""
import asyncio
from dataclasses import replace
import secrets
from types import SimpleNamespace
import threading
import time

from fastapi import FastAPI
import httpx
import pytest

from app.application.harness.search_governance import begin_search, search_turn
from app.domain.buyer.preference import BuyerPreference
from app.infrastructure import loop_health as health, operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyBudgetExpired, LatencyPolicy, latency_scope, timed
from app.infrastructure.parallel_reads import read_pair
from app.infrastructure.persistence.json_file_stores import JsonFilePreferenceStore
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.loop_tail import repository, verify, wave
from tests.test_harness_latency_budget import Clock

POLICY = LatencyPolicy("enforce", loop_mode="enforce", parallel_enabled=True)


def test_defaults(monkeypatch):
    monkeypatch.delenv("LATENCY_LOOP_MODE", raising=False)
    assert load_settings(require_llm_key=False).latency_policy.loop_mode == "off"
    monkeypatch.setenv("LATENCY_LOOP_MODE","observe")
    assert load_settings(require_llm_key=False).latency_policy.loop_mode == "observe"
    with pytest.raises(ValueError):
        replace(POLICY, loop_mode="custom")
    with latency_scope(POLICY) as b:
        assert not b.loop_turn


def test_clip_to_request_and_exclusive_segments():
    segments = [dict(start_ms=0,end_ms=25,stage="preparation"),dict(start_ms=25,end_ms=100,stage="vector")]
    assert health.correlate([(9,10.040),(10.055,10.064),(10.080,12)],10,100,segments) == (
        40,60,2,{"preparation":25,"vector":35})
    assert health.correlate([(9,9.1),(10.12,11)],10,100,segments)==(0,0,0,{})


@pytest.mark.parametrize("mode,loop,worker", [
    ("off","enforce",False), ("observe","enforce",False), ("enforce","off",False),
    ("enforce","observe",False), ("enforce","enforce",True)])
async def test_double_gate(mode,loop,worker):
    here = threading.get_ident()
    with latency_scope(replace(POLICY,mode=mode,loop_mode=loop)) as b:
        assert (await health.read_only("bm25",threading.get_ident)!=here) == worker
        if b:
            r = b.finish()
            assert ("loop_health" in r) == (loop!="off")
            if b.loop_turn:
                assert r["loop_health"]["offloaded"]==int(worker)
        with pytest.raises(ValueError):
            await health.read_only("write",lambda:None)
    assert asyncio.get_running_loop() not in health._loops


async def test_shared_timer_and_partial_tick():
    with latency_scope(replace(POLICY,loop_mode="observe")) as outer:
        with latency_scope(POLICY) as inner:
            assert inner.loop_turn.sampler is outer.loop_turn.sampler
            assert inner.loop_turn.entry==2
            assert inner.loop_turn.report(0,[])["lag_max_ms"] is None
        with timed("preparation"):
            await health.read_only("preference_file",lambda:time.sleep(.065))
        info=outer.finish()["loop_health"]
        assert info["stalls"]==1 and info["lag_max_ms"]>=30
        assert "preference_file" in info["signals"] and "loop_lag" in info["signals"]
        assert info["affected_ms"]["preparation"]>0
    assert outer.loop_turn.sampler.handle is None


async def test_timer_dispatch_and_overflow():
    with latency_scope(POLICY) as b:
        b.parallel_eligible=True
        await read_pair("preferences",lambda:asyncio.sleep(.04),lambda:asyncio.sleep(0))
        sampler=b.loop_turn.sampler
        assert sampler.ticks>=1
        sampler.ticks+=2
        r=b.finish()["loop_health"]
        assert r["samples"]>=1 and r["dispatch_max_ms"] is not None
        assert r["dropped"]==2 and "incomplete" in r["signals"]


async def test_cancel_does_not_release_running_work_or_admit_waiter():
    loop=asyncio.get_running_loop()
    done=threading.Event()
    started=asyncio.Event()
    def wait():
        loop.call_soon_threadsafe(started.set)
        done.wait(4)
        raise ValueError("late")
    try:
        with latency_scope(POLICY) as b:
            sampler=b.loop_turn.sampler
            for _ in range(health.SLOTS-1):
                await sampler.slots.acquire()
            task=asyncio.create_task(health.read_only("keyword",wait))
            await asyncio.wait_for(started.wait(),2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert sampler.pending==1 and sampler.slots.locked()
            with latency_scope(replace(POLICY,total_ms=2040)) as short:
                with pytest.raises(LatencyBudgetExpired):
                    await health.read_only("bm25",lambda:pytest.fail("超时任务不得启动"))
                assert short.rejected and short.loop_turn.offloaded==0
            for _ in range(health.SLOTS-1):
                sampler.slots.release()
        assert not sampler.handle and loop in health._loops
    finally:
        done.set()
    async with asyncio.timeout(2):
        while loop in health._loops:
            await asyncio.sleep(.005)
    assert not sampler.pending


async def test_worker_failure_and_timeout_propagate():
    with latency_scope(POLICY) as b:
        def fail():
            raise TimeoutError("read")
        with pytest.raises(TimeoutError,match="read"):
            await health.read_only("preference_file",fail)
        assert not b.rejected and not b.loop_turn.sampler.pending
        assert await health.read_only("keyword",lambda:5)==5
    clock=Clock()
    with latency_scope(POLICY,clock=clock) as b:
        def late():
            clock.ms=7000
            return 1
        with pytest.raises(LatencyBudgetExpired):
            await health.read_only("bm25",late)
        assert b.rejected==1


async def test_preference_read_and_locked_writes(tmp_path):
    store=JsonFilePreferenceStore(tmp_path)
    with latency_scope(POLICY) as b:
        await store.append(BuyerPreference("owner","like","one"))
        assert await store.replace("owner","one",BuyerPreference("owner","like","two"))
        assert b.loop_turn.offloaded==0
        assert [p.statement for p in await store.list_by_buyer("owner")]==["two"]
        assert await store.list_by_buyer("other")==[]
        assert await store.delete("owner","two")
        assert b.loop_turn.offloaded==2


async def test_reuse_only_isolates_cache_miss():
    product=SimpleNamespace(product_id="P1")
    with latency_scope(POLICY) as b, search_turn():
        run=begin_search(SimpleNamespace(buyer_id="b",shopping_session_id="s",session_fence=0),"one")
        for _ in range(2):
            assert await run.rank("bm25",("x",),[product]*32,lambda:[(3,product)],run_read=health.read_only)==[(3,product)]
        assert b.loop_turn.offloaded==1 and run.reused==["bm25"]


async def test_wave_and_protected_metrics(monkeypatch):
    repos=[repository() for _ in range(4)]
    a,b=[await wave(mode,4,repos) for mode in ("observe","enforce")]
    verify(a["rows"],b["rows"])
    assert all(r["latency"]["loop_health"]["offloaded"]==0 for r in b["rows"])
    with pytest.raises(ValueError):
        verify(a["rows"],b["rows"][1:])
    registry=metrics.MetricsRegistry()
    monkeypatch.setattr(metrics,"registry",registry)
    assert registry.latency_report()["loop_health"] is None
    with latency_scope(POLICY) as budget:
        obs=metrics.begin_request()
        await health.read_only("keyword", lambda:"secret")
        public=metrics.finish_request(obs,latency=budget)
        assert "loop_health" not in public["latency"]
    api=FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy=IdentityPolicy("hmac",secrets.token_hex(32))
    api.state.metrics_reader_buyers=("ops",)
    path="/commerce/rsi/latency"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
        assert (await client.get(path)).status_code==401
        response=await client.get(path,headers={"Authorization":"Bearer "+api.state.identity_policy.issue("ops")})
        assert response.status_code==200 and response.headers["cache-control"]=="no-store"
        assert response.json()["loop_health"]["offloaded"]==1
        assert response.json()["critical_path"]["traces"][0]["loop_health"]["mode"]=="enforce"
        assert "secret" not in response.text and "trace_id" not in response.text
    assert "globex_loop_offloaded_total 1" in registry.prometheus()


async def test_gc_only_when_intersecting_late_intervals():
    with latency_scope(POLICY) as b:
        monitor=b.loop_turn
        sampler=monitor.sampler
        assert sampler.on_gc in health.gc.callbacks
        start=monitor.start-.2
        monitor.start=start
        sampler.ticks=1
        sampler.history.append((1,start+.02,start+.08))
        sampler.collections.append((start+.09,start+.1))
        assert monitor.report(200,[])["gc_overlap_ms"]==0
        sampler.collections.append((start+.05,start+.12))
        report=monitor.report(200,[])
        assert report["gc_overlap_ms"]==30 and "gc_overlap" in report["signals"]
    assert sampler.on_gc not in health.gc.callbacks


@pytest.mark.parametrize("name",["keyword","bm25"])
async def test_avoid_tiny_rank_dispatch(name):
    with latency_scope(POLICY) as b:
        here=threading.get_ident()
        assert await health.read_only(name,threading.get_ident,size=31)==here
        assert await health.read_only(name,threading.get_ident,size=32)!=here
        assert b.loop_turn.offloaded==1 and name in b.loop_turn.inline
