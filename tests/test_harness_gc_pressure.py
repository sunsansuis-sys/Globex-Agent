"""分代回收、指标窗口内存优化及受保护的 RSI 视图。"""
import asyncio
from dataclasses import replace
import gc
import json
import secrets

from fastapi import FastAPI
import httpx
import pytest

from app.application.harness.trace_storage import PackedRows, expand
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.gc_pressure import GCPressure
from app.infrastructure.latency_budget import LatencyPolicy, latency_scope
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.critical_path import run_turn
from scripts.eval.gc_pressure import trace_window
from tests.test_harness_latency_budget import Clock


POLICY = LatencyPolicy("observe", gc_enabled=True, compact_timeline=True, slow_ms=1)


def test_defaults_and_types(monkeypatch):
    for k in ("LATENCY_GC_ENABLED","LATENCY_COMPACT_TIMELINE"):
        monkeypatch.delenv(k,raising=False)
    p = load_settings(require_llm_key=False).latency_policy
    assert not p.gc_enabled and not p.compact_timeline
    for k in ("LATENCY_GC_ENABLED","LATENCY_COMPACT_TIMELINE"):
        monkeypatch.setenv(k,"1")
    p = load_settings(require_llm_key=False).latency_policy
    assert p.gc_enabled and p.compact_timeline
    with pytest.raises(ValueError):
        replace(p,compact_timeline=1)
    with pytest.raises(ValueError):
        replace(p,gc_enabled="yes")


def test_packed_rows_optional_fields_and_unknown_span():
    rows = [{"stage":"other","span":None},{"stage":"model","detail":"primary","span":3,"ttft_ms":1}]
    packed = PackedRows.pack(rows)
    assert packed.expand()==rows and PackedRows.pack([])==[]
    packed.expand()[0]["stage"]="changed"
    assert packed.expand()==rows
    assert expand({"timeline":[],"critical_path":{"segments":packed}})["critical_path"]["segments"]==rows


def test_shared_event_once_and_turn_clipping():
    now=0
    tracker=GCPressure(lambda:now)
    first=tracker.enter()
    gc.callbacks.remove(tracker._collect)
    try:
        tracker._collect("start",{"generation":2})
        now=50000
        second=tracker.enter()
        try:
            now=180000
            tracker._collect("stop",{"generation":2,"collected":7,"uncollectable":1})
            assert tracker.turn(first)["pause_us"]==180
            assert tracker.turn(second)["pause_us"]==130
            report=tracker.report([],metrics.percentile)
            assert report["events_total"]==1
            assert report["generations"][2]==dict(generation=2,count=1,pause_us=180,max_us=180,
                                                  p95_us=180,collected=7,uncollectable=1)
            assert report["generations"][1]["p95_us"] is None
        finally:
            tracker.leave()
    finally:
        tracker.leave()
    assert tracker._collect not in gc.callbacks


def test_bounded_generation_history_and_incomplete_exclusion():
    # 直接注入固定回调，避免测试运行器自己的垃圾回收污染计数。
    tracker=GCPressure(lambda:1)
    cursor=tracker.enter()
    gc.callbacks.remove(tracker._collect)
    for i in range(520):
        tracker._collect("start",{"generation":i%3})
        tracker._collect("stop",{"generation":i%3,"collected":1,"uncollectable":0})
    tracker.leave()
    turn=tracker.turn(cursor)
    assert turn["dropped"]==8
    groups=[("success",dict(gc_pressure=turn,elapsed_ms=900)),
            ("success",dict(gc_pressure=dict(turn,dropped=0),elapsed_ms=250)),
            ("success",dict(gc_pressure=dict(turn,dropped=0,full=0),elapsed_ms=180)),
            ("error",dict(gc_pressure=dict(turn,dropped=0),elapsed_ms=500))]
    r=tracker.report(groups,metrics.percentile)
    assert r["window"]==512 and r["evicted"]==8 and r["incomplete"]==1
    assert r["with_full"]=={"count":1,"p95_ms":250}
    assert r["without_full"]=={"count":1,"p95_ms":180}


@pytest.mark.parametrize("mode,enabled", [("off",True),("enforce",False),("observe",True)])
async def test_shutdown_and_cancellation(mode,enabled,monkeypatch):
    registry=metrics.MetricsRegistry()
    monkeypatch.setattr(metrics,"registry",registry)
    thresholds=gc.get_threshold()
    hook=registry.gc_pressure._collect
    with pytest.raises(asyncio.CancelledError):
        with latency_scope(replace(POLICY,mode=mode,gc_enabled=enabled)):
            assert (hook in gc.callbacks)==(enabled and mode!="off")
            raise asyncio.CancelledError
    assert hook not in gc.callbacks and thresholds==gc.get_threshold()


def test_detailed_window_roundtrip():
    reports=[]
    for compact in (False,True):
        registry=trace_window(replace(POLICY,compact_timeline=compact))
        raw=registry.samples[0]["latency"]
        assert isinstance(raw["timeline"],PackedRows)==compact
        report=registry.latency_report(3)
        for r in report["slowest"]:
            del r["trace_id"]
        assert registry.latency_report(3,include_slowest=False)["slowest"]==[]
        reports.append(report)
        json.dumps(report)
    assert reports[0]==reports[1]


async def test_signed_projection_and_no_public_details(monkeypatch):
    local=metrics.MetricsRegistry()
    monkeypatch.setattr(metrics,"registry",local)
    assert local.latency_report()["gc_pressure"] is None
    clock=Clock()
    with latency_scope(POLICY,clock=clock) as b:
        obs=metrics.begin_request()
        span=b.start("model_response")
        span.streamed=True
        span.first=5
        clock.ms=100
        b.stop(span)
        public=metrics.finish_request(obs,latency=b)
    assert "gc_pressure" not in public["latency"]
    report=local.latency_report()
    assert report["slowest"][0]["timeline"][0]["ttft_ms"]==5
    assert report["gc_pressure"]["compact_turns"]==1
    assert "globex_gc_observed_turns_total 1" in local.prometheus()
    api=FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy=IdentityPolicy("hmac",secrets.token_hex(32))
    api.state.metrics_reader_buyers=("ops",)
    path="/commerce/rsi/latency"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
        assert (await client.get(path)).status_code==401
        response=await client.get(path,headers={"Authorization":"Bearer "+api.state.identity_policy.issue("ops")})
    assert response.status_code==200 and response.headers["cache-control"]=="no-store"
    assert response.json()["gc_pressure"]["turns"]==1
    trace=response.json()["critical_path"]["traces"][0]
    assert "gc_pressure" in trace and trace["segments"][0]["stage"]=="ttft"
    assert "trace_id" not in response.text and "timeline" not in response.text


async def test_replay_keeps_json_contract():
    row=await run_turn(True,policy=replace(POLICY,mode="enforce",parallel_enabled=True),delay=0)
    assert isinstance(row["latency"]["timeline"],list)
    assert "gc_pressure" in row["latency"]
    json.dumps(row)


def test_real_hook_refcount(monkeypatch):
    local=metrics.MetricsRegistry()
    monkeypatch.setattr(metrics,"registry",local)
    hook=local.gc_pressure._collect
    with latency_scope(POLICY):
        with latency_scope(POLICY):
            assert gc.callbacks.count(hook)==1
        assert hook in gc.callbacks
    assert hook not in gc.callbacks
