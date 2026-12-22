"""策略漂移和准入路径的离线契约。"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
import random
import secrets

from fastapi import FastAPI
import httpx
import pytest

from app.application.harness.policy_drift import DriftPolicy, PolicyDrift
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyPolicy, latency_scope
from app.infrastructure.parallel_governor import ParallelGovernor, ParallelLimits
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from tests.test_harness_latency_budget import Clock
from tests.test_harness_memory_pressure import runner, step


def monitor(clock=None):
    return PolicyDrift(DriftPolicy(True, 16, 60), ParallelLimits(), clock=clock or Clock())


def sample(kind="lookup", ms=100, tokens=200, status="success", turns=1, reason="admitted", observe=False):
    decision = dict(turns=turns, waiting=0, reason=reason, observe=observe)
    return dict(status=status, elapsed_ms=ms, input_tokens=tokens, output_tokens=0,
                usage_complete=tokens is not None, latency=dict(allocation=dict(kind=kind),
                parallel_control=dict(profile="current", decisions=[decision])))


def feed(d, n=16, **options):
    for _ in range(n):
        d.record(sample(**options))
    return d.snapshot()


@pytest.mark.parametrize("options", [dict(window=15), dict(window=513), dict(enabled=1),
                                     dict(max_age_seconds=True), dict(max_age_seconds=86401)])
def test_validation(options):
    with pytest.raises(ValueError):
        DriftPolicy(**options)


def test_settings_and_default_off(monkeypatch):
    monkeypatch.delenv("POLICY_DRIFT_ENABLED", raising=False)
    assert not load_settings(require_llm_key=False).policy_drift.enabled
    registry = metrics.MetricsRegistry()
    assert "policy_drift" not in registry.latency_report()
    assert "policy_drift" not in registry.prometheus()
    monkeypatch.setenv("POLICY_DRIFT_ENABLED", "1")
    monkeypatch.setenv("POLICY_DRIFT_WINDOW", "32")
    monkeypatch.setenv("POLICY_DRIFT_MAX_AGE_SECONDS", "90")
    assert load_settings(require_llm_key=False).policy_drift == DriftPolicy(True, 32, 90)


def test_confirmation_and_recovery_at_exact_boundary():
    d = monitor()
    assert feed(d)["status"] == "collecting"
    assert feed(d, ms=124, tokens=239)["status"] == "stable"
    assert feed(d, ms=125, tokens=240)["status"] == "watch"
    assert feed(d, 15, ms=125, tokens=240)["active"] == []
    result = feed(d, 1, ms=125, tokens=240)
    assert result["status"] == "alert" and result["counts"]["windows"] == 3
    assert {r["metric"] for r in result["active"]} == {"p95_ms", "mean_tokens"}
    result["baseline"]["groups"].clear()
    result = feed(d, tokens=None)
    assert result["baseline"]["groups"]
    assert [(r["state"], r["after"]) for r in result["active"]] == [("recovering", 100), ("unknown", None)]
    assert feed(d)["active"][0]["state"] == "recovering"
    assert feed(d)["counts"]["recoveries"] == 2
    assert d.snapshot()["status"] == "stable" and not d.snapshot()["benefit_confirmed"]


def test_disjoint_cohorts_and_mix_shift():
    d = monitor()
    feed(d, 8)
    feed(d, 8, kind="comparison", ms=500)
    result = feed(d, 32, kind="comparison", ms=500)
    assert result["latest"]["overall"]["p95_ms"] == 500
    assert result["latest"]["mix"] == .5 and result["latest"]["matched"] == 16
    assert [r["metric"] for r in result["active"]] == ["mix"]
    result = feed(d, 32, kind="comparison", turns=9, ms=900)
    assert result["latest"]["matched"] == 0
    assert [r["metric"] for r in result["active"]] == ["mix"]


def test_sparse_groups_do_not_claim_stability():
    d = monitor()
    for _ in range(3):
        for kind in ("catalog", "comparison", "lookup", "cross_border"):
            feed(d, 4, kind=kind)
    assert d.snapshot()["status"] == "insufficient"


def test_missing_samples_do_not_clear_or_confirm_drift():
    clock = Clock()
    d = monitor(clock)
    feed(d, status="error")
    d.record({"status": "cancelled"})
    d.record(sample(ms=float("nan")))
    assert d.snapshot()["counts"] == dict(rejected_baselines=1, cancelled=1, invalid=1)
    feed(d)
    feed(d, ms=140)
    feed(d, 15)
    clock.ms = 60000
    assert d.snapshot()["status"] == "stale" and d.snapshot()["pending"] == 0
    assert feed(d, ms=140)["status"] == "watch"
    assert feed(d, ms=140)["counts"]["expired"] == 15
    clock.ms += 60000
    assert d.snapshot()["active"][0]["state"] == "unknown"
    assert feed(d, status="error")["active"][0]["after"] is None


def test_rate_guards_and_observation():
    d = monitor()
    feed(d)
    for _ in range(2):
        feed(d, 1, status="error")
        feed(d, 2, status="degraded")
        feed(d, 13, reason="memory_pressure")
    assert {r["metric"] for r in d.snapshot()["active"]} == {
        "error_rate", "degraded_rate", "serial_rate", "limited_rate"}
    result = feed(d, 32, reason="memory_pressure", observe=True)
    assert len(result["active"]) == 2 and all(r["state"] == "unknown" for r in result["active"])


def test_bounded_anonymous_windows_under_threads():
    d = monitor()
    point = sample(kind="private-data")
    point["latency"]["parallel_control"]["profile"] = "private-data"
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(d.record, [point] * 640))
    result = d.snapshot()
    assert result["counts"]["windows"] == 39 and len(result["history"]) == 32
    assert "private-data" not in json.dumps(result)


async def test_turn_settlement_and_signed_report(monkeypatch):
    local = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", local)
    local.policy_drift = monitor()
    policy = LatencyPolicy("enforce", parallel_enabled=True, adaptive_parallel=True, compact_timeline=True)
    for i in range(48):
        with latency_scope(policy) as b:
            _, event = b.governor.acquire("catalog", 0, policy.parallel_limits)
            b.parallel_decisions.append(event)
            obs = metrics.RequestObservation(input_tokens=100 if i < 16 else 200)
            metrics.finish_request(obs, latency=b)
    assert "globex_policy_drift_active 1" in local.prometheus()
    assert any(a["name"] == "policy_drift_mean_tokens" for a in local.alerts())
    api = FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    api.state.metrics_reader_buyers = ("ops",)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        path = "/commerce/rsi/latency"
        assert (await client.get(path)).status_code == 401
        r = await client.get(path, headers={"Authorization":"Bearer " + api.state.identity_policy.issue("ops")})
    assert r.headers["cache-control"] == "no-store"
    result = r.json()["policy_drift"]
    assert result["status"] == "alert" and "trace_id" not in json.dumps(result)
    assert result["latest"]["overall"]["decisions"] == 16


def test_incremental_p95_matches_reference():
    rng, clock, limits = random.Random(71), Clock(), ParallelLimits(min_work_ms=1)
    g = ParallelGovernor(clock)
    g.enter(limits)
    samples = {k: deque(maxlen=32) for k in ("catalog", "hybrid", "preferences")}
    for i in range(1800):
        group = rng.choice(tuple(samples))
        clock.ms += 60000 if i % 500 == 0 else rng.choice([0, 1, 10, 25, 300])
        now = clock()
        valid = sorted(v for t, v in samples[group] if 0 <= now - t < 60)
        ref = valid[ceil(.95 * len(valid))-1] if len(valid) >= 4 else None
        permit, event = g.acquire(group, 500, limits)
        assert event["required_ms"] == (ref or 1)
        duration = rng.choice([5, 5, 5, 30, 90, 101, 201])
        clock.ms += duration
        g.release(permit, "ok")
        samples[group].append((clock(), duration))
        assert len(g._ordered[group]) <= 32
    # 随机起点换算为浮点秒后，两次读数相减可能略小于 60 秒。
    clock.ms += 60001
    assert all(v is None for v in g.snapshot()["p95_ms"].values())
    assert not any(g._ordered.values())


def test_expiration_at_exact_sixty_seconds():
    clock, limits = Clock(), ParallelLimits()
    g = ParallelGovernor(clock)
    g.enter(limits)
    for _ in range(4):
        permit, _ = g.acquire("catalog", 500, limits)
        g.release(permit, "ok")
    clock.ms = 59999
    assert g.snapshot()["p95_ms"]["catalog"] == 0
    clock.ms = 60000
    assert g.snapshot()["p95_ms"]["catalog"] is None and not g._ordered["catalog"]


def test_cached_cap_and_lightweight_sample(monkeypatch):
    local = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", local)
    c = runner("observe").resources
    g, limits = local.parallel_governor, ParallelLimits()
    g.enter(limits)
    g.memory_cap("a", 1)
    g.memory_cap("b", 0)
    assert g.acquire("catalog", 500, limits)[1]["reason"] == "memory_pressure"
    g.memory_cap("b", None)
    assert g.snapshot()["limit"] == 1
    g.memory_cap("a", None)
    assert g.snapshot()["limit"] == 2
    g.waiting("gateway_queue", 2)
    assert g.pressure_load() == (1, 2)
    monkeypatch.setattr(g, "snapshot", lambda: pytest.fail("不应生成完整负载报表"))
    assert "load" in step(c, 50)["signals"]
    g.leave()
