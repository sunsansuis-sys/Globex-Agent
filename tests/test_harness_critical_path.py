"""业务回合等待链、分支取消及只读准入契约。"""
import asyncio
from collections import Counter
from dataclasses import replace
import secrets

from fastapi import FastAPI
import httpx
import pytest

from app.application.harness.critical_path import critical_path
from app.application.harness.latency_attribution import Span
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyBudgetExpired, LatencyPolicy, current_budget, latency_scope, timed
from app.infrastructure.parallel_reads import read_pair
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.critical_path import run_turn
from tests.test_harness_latency_budget import Clock

POLICY = LatencyPolicy("enforce", parallel_enabled=True)


def test_default_off(monkeypatch):
    monkeypatch.delenv("LATENCY_PARALLEL_ENABLED", raising=False)
    assert not load_settings(require_llm_key=False).latency_policy.parallel_enabled
    monkeypatch.setenv("LATENCY_PARALLEL_ENABLED", "1")
    assert load_settings(require_llm_key=False).latency_policy.parallel_enabled
    with pytest.raises(ValueError):
        replace(POLICY, parallel_enabled=1)


def test_path_with_nested_stream_and_registered_join():
    spans = [Span("agent", 10, end=160, outcome="ok"),
             Span("search", 10, "catalog_read", 50, "ok", index=1, parent=0),
             Span("search", 10, "embedding", 90, "ok", index=2, parent=0),
             Span("model_response", 100, end=160, outcome="ok", first=130, streamed=True, index=3, parent=0),
             Span("connect", 110, "tls", 120, "ok", index=4, parent=3),
             Span("persistence", 160, end=170, outcome="ok", index=5)]
    p = critical_path(spans, 175, [("catalog","parallel",[1,2])])
    assert p["stage_ms"] == {"other":15,"embedding":80,"agent":10,"ttft":20,"connect":10,
                             "generation":30,"persistence":10}
    assert sum(p["stage_ms"].values()) == 175 and p["covered_ms"] == 160
    assert p["bottleneck"] == "embedding" and not p["incomplete"]
    join = p["joins"][0]
    assert join["last"] == "embedding" and join["overlap_ms"] == 40
    assert [branch["slack_ms"] for branch in join["branches"]] == [40,0]
    assert all(a["end_ms"] == b["start_ms"] for a,b in zip(p["segments"],p["segments"][1:]))


def test_dependent_children_and_unregistered_overlap():
    spans = [Span("tool", 0, end=40, index=0),Span("search", 10, end=50, index=1)]
    p = critical_path(spans, 60, [])
    assert p["stage_ms"] == {"tool":10, "unresolved":30, "search":10, "other":10}
    assert p["incomplete"]
    assert critical_path([],0,[])["segments"] == []
    assert critical_path(spans,60,[],1)["bottleneck"] is None


def test_tie_late_start_and_incomplete():
    a = Span("search",0,"catalog_read",20,"ok",index=0)
    b = Span("search",5,"embedding",20,"ok",index=1)
    groups = [("catalog","parallel",[0,1])]
    p = critical_path([a,b],20,groups)
    assert p["stage_ms"] == {"catalog_read":20} and p["joins"][0]["tied"]
    b.end = 25
    p = critical_path([a,b],25,groups)
    assert p["stage_ms"] == {"other":5,"embedding":20}
    b.end = None
    assert critical_path([a,b],25,groups)["incomplete"]


@pytest.mark.parametrize("mode,enabled,eligible,serial", [
    ("off",True,True,True),("observe",True,True,True),("enforce",False,True,True),
    ("enforce",True,False,True),("enforce",True,True,False)])
async def test_parallel_control_preserves_order(mode,enabled,eligible,serial):
    events = []
    async def first():
        events.append("start")
        await asyncio.sleep(0)
        events.append("finish")
        return 1
    async def second():
        events.append("second")
        return 2
    with latency_scope(replace(POLICY, mode=mode, parallel_enabled=enabled)) as b:
        if b:
            b.parallel_eligible = eligible
        assert await read_pair("preferences", first, second) == (1,2)
        assert (events[-1] == "second") is serial
        if b:
            assert b.parallel_applied is not serial and not b.parallel_busy
            assert b.finish()["critical_path"]["joins"][0]["mode"] == ("serial" if serial else "parallel")
        with pytest.raises(ValueError):
            await read_pair("order", first, second)


async def test_error_cancels_and_drains_sibling():
    ready, stopped = asyncio.Event(), asyncio.Event()
    async def slow():
        try:
            ready.set()
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            stopped.set()
    async def fail():
        await ready.wait()
        raise RuntimeError("failed")
    with latency_scope(POLICY) as b:
        b.parallel_eligible = True
        with pytest.raises(RuntimeError, match="failed"):
            await read_pair("preferences", fail, slow)
        assert stopped.is_set() and not b.parallel_busy
        assert [s.outcome for s in b.spans] == ["error","cancelled"]
        assert b.finish()["critical_path"]["incomplete"]


async def test_outer_cancellation_and_turn_isolation():
    ready = asyncio.Event()
    waiting = set()
    async def wait():
        waiting.add(asyncio.current_task())
        if len(waiting) == 2:
            ready.set()
        try:
            await asyncio.Future()
        finally:
            waiting.remove(asyncio.current_task())
    with latency_scope(POLICY) as parent:
        parent.parallel_eligible = True
        pair = asyncio.create_task(read_pair("catalog", wait, wait))
        await asyncio.wait_for(ready.wait(), 3)
        with latency_scope(POLICY) as other:
            assert not other.parallel_busy and current_budget() is other
        pair.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pair
        assert not waiting and not parent.parallel_busy
        assert all(s.outcome == "cancelled" for s in parent.spans)


async def test_reserve_deadline_and_late_results():
    clock = Clock()
    async def too_late():
        clock.ms = 6100
    async def now():
        return 1
    with latency_scope(POLICY, clock=clock) as b:
        b.parallel_eligible = True
        with pytest.raises(LatencyBudgetExpired):
            await read_pair("preferences", now, too_late)
        assert b.remaining_ms() == 1900 and not b.parallel_busy
        with pytest.raises(LatencyBudgetExpired):
            await read_pair("preferences", now, now)
        assert b.rejected == 2
    async def stall():
        await asyncio.Future()
    with latency_scope(replace(POLICY,total_ms=2060)) as b:
        b.parallel_eligible = True
        with pytest.raises(LatencyBudgetExpired):
            await read_pair("preferences", stall, stall)
        assert b.rejected and not b.parallel_busy
        assert all(s.end is not None for s in b.spans)


async def test_nested_pairs_are_bounded():
    events = []
    async def a():
        await asyncio.sleep(0)
        events.append("a")
    async def b():
        events.append("b")
    with latency_scope(POLICY) as budget:
        budget.parallel_eligible = True
        await read_pair("preferences", lambda:read_pair("preferences",a,b),a)
        assert events.index("a") < events.index("b")
        assert [g[1] for g in budget.joins] == ["serial","parallel"]


async def test_end_to_end_parity_and_fallback():
    baseline = await run_turn(False,delay=.001)
    candidate = await run_turn(True,delay=.001)
    assert baseline["result"] == candidate["result"] and Counter(baseline["events"]) == Counter(candidate["events"])
    assert [b["mode"] for b in candidate["latency"]["critical_path"]["joins"]] == ["parallel","parallel","existing"]
    assert candidate["events"].count("embed") == 1
    degraded = await run_turn(True,delay=.001,failure=True)
    assert degraded["events"].count("embed") == 1 and "vector" not in degraded["events"]
    assert not degraded["latency"]["critical_path"]["joins"][1]["ok"]
    assert len(degraded["latency"]["critical_path"]["joins"]) == 2


async def test_partner_is_required_before_fusion():
    seen = []
    event = asyncio.Event()
    async def load():
        await event.wait()
        seen.append("read")
        return ["catalog"]
    async def embed():
        seen.append("vector")
        event.set()
        return [1]
    with latency_scope(POLICY) as b:
        b.parallel_eligible = True
        result = await asyncio.wait_for(read_pair("catalog", load, embed), 2)
        assert result == (["catalog"], [1]) and seen == ["vector","read"]
        assert not b.parallel_busy


async def test_budget_error_is_not_optional_embedding_failure():
    async def fail():
        raise LatencyBudgetExpired("deadline")
    with latency_scope(POLICY) as b:
        b.parallel_eligible = True
        with pytest.raises(LatencyBudgetExpired, match="deadline"):
            await read_pair("catalog", lambda: asyncio.sleep(0), fail)
        assert not b.parallel_busy and b.spans[1].outcome == "timeout"


@pytest.mark.parametrize("options", [
    {"trade":True},{"query":"请帮我取消订单"},{"query":"查询 P1003-S1 库存"},{"query":"第二个"}])
async def test_protected_turn_never_activates(options):
    result = await run_turn(True,delay=0,**options)
    assert not result["latency"]["parallel_applied"]
    assert all(g["mode"]!="parallel" for g in result["latency"]["critical_path"]["joins"])


async def test_semantic_migration_kept_in_parent():
    result = await run_turn(True,delay=0,semantic=True)
    assert result["latency"]["critical_path"]["joins"][0]["mode"] == "serial"


async def test_signed_latency_projection(monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    api = FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    api.state.metrics_reader_buyers = ("ops",)
    with latency_scope(POLICY,clock=(clock:=Clock())) as b:
        obs = metrics.begin_request()
        with timed("session_wait"):
            clock.ms = 500
        public = metrics.finish_request(obs,latency=b)
        assert "critical_path" not in public["latency"]
    path = "/commerce/rsi/latency"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
        assert (await client.get(path+"?buyer_id=ops")).status_code == 401
        for reader, status in [("other",403), ("ops",200)]:
            r = await client.get(path,headers={"Authorization":"Bearer "+api.state.identity_policy.issue(reader)})
            assert r.status_code == status
        assert r.headers["cache-control"] == "no-store"
        assert "timeline" not in r.text and "trace_id" not in r.text and "ops" not in r.text
        path = r.json()["critical_path"]
        assert path["bottlenecks"] == {"session_wait":1} and path["count"] == 1
        assert path["success"]["baseline"]["p95_ms"] == 500
