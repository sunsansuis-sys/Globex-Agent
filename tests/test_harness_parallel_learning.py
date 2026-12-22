"""并行负载策略的恢复隔离、离线学习与复核约束。"""
from dataclasses import replace

import pytest

from app.application.harness.parallel_learning import Episode, PHASES, PROFILES, Wave, rolling_report, train, validate
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyPolicy
from app.infrastructure.parallel_governor import ParallelGovernor, ParallelLimits
from app.infrastructure.settings import load_settings
from scripts.eval.critical_path import run_turn
from scripts.eval.parallel_learning import verified
from tests.test_harness_latency_budget import Clock


def test_default_profile_and_validation(monkeypatch):
    monkeypatch.delenv("LATENCY_PARALLEL_PROFILE", raising=False)
    assert load_settings(require_llm_key=False).latency_policy.parallel_limits.profile == "current"
    monkeypatch.setenv("LATENCY_PARALLEL_PROFILE", "balanced")
    assert load_settings(require_llm_key=False).latency_policy.parallel_limits.profile == "balanced"
    with pytest.raises(ValueError):
        ParallelLimits(profile="external")


def pressure(name="rebound"):
    limits = ParallelLimits(profile=name, max_groups=3, max_turns=4, cooldown_ms=1000)
    clock = Clock()
    g = ParallelGovernor(clock)
    g.enter(limits)
    stale, _ = g.acquire("catalog", 500, limits)
    for _ in range(4):
        g.enter(limits)
    assert g.acquire("catalog", 500, limits)[1]["reason"] == "turn_pressure"
    for _ in range(4):
        g.leave()
    return g, limits, clock, stale


@pytest.mark.parametrize("name", PROFILES)
def test_recovery_is_bounded(name):
    g, limits, clock, stale = pressure(name)
    fast = name in ("rebound", "balanced")
    g.release(stale, "ok")
    assert g.snapshot()["cooldown_ms"] == (250 if fast else 1000)
    clock.ms = 249
    assert not g.acquire("catalog", 500, limits)[0]
    clock.ms = 251
    g.waiting("session_wait", 1)
    assert g.acquire("catalog", 500, limits)[1]["reason"] == "cooldown"
    g.waiting("session_wait", -1)
    g.enter(limits)
    g.enter(limits)
    assert not g.acquire("catalog", 500, limits)[0]
    g.leave()
    g.leave()
    assert g.acquire("catalog", 100, limits)[1]["reason"] == ("work_budget" if fast else "cooldown")
    if not fast:
        clock.ms = 1001
    for _ in range(2):
        token, _ = g.acquire("catalog", 500, limits)
        assert token
        g.release(token, "ok")
    assert g.snapshot()["limit"] == (2 if fast else 1)


@pytest.mark.parametrize("reason", ["gateway", "queue", "wait", "old_error", "slow", "fresh_timeout"])
def test_hard_signals_restore_full_pause(reason):
    g, limits, clock, stale = pressure()
    clock.ms = 50
    if reason == "gateway":
        g.gateway("failure", limits)
    elif reason == "queue":
        g.waiting("gateway_queue", 2)
        g.acquire("catalog", 500, limits)
        g.waiting("gateway_queue", -2)
    elif reason == "wait":
        g.waiting("session_wait", 1)
        g.waiting("session_wait", -1, slow=True)
    elif reason == "old_error":
        g.release(stale, "error")
    elif reason == "slow":
        clock.ms = 301
        g.release(stale, "ok")
    else:
        g.release(stale, "ok")
        clock.ms = 251
        g.release(g.acquire("catalog", 500, limits)[0], "timeout")
    assert not g.snapshot()["rebounding"]
    assert 1000 <= g.snapshot()["cooldown_ms"] <= 1001
    clock.ms += 999
    assert not g.acquire("catalog", 500, limits)[0]


def test_burst_reserves_capacity_at_half_load():
    limits = ParallelLimits(profile="balanced", max_groups=3, max_turns=6)
    g = ParallelGovernor()
    g.enter(limits)
    for _ in range(4):
        g.release(g.acquire("catalog", 500, limits)[0], "ok")
    assert g.snapshot()["limit"] == 3
    first, _ = g.acquire("catalog", 500, limits)
    g.enter(limits)
    second, _ = g.acquire("catalog", 500, limits)
    g.enter(limits)
    assert g.acquire("catalog", 500, limits)[1]["reason"] == "capacity"
    assert g.snapshot()["active"] == g.snapshot()["limit"] == 2
    g.release(first, "ok")
    g.release(second, "ok")


def test_compact_only_at_busy_load_and_shadow_never_acquires():
    limits = ParallelLimits(profile="balanced", max_groups=2, max_turns=3)
    g = ParallelGovernor()
    g.enter(limits)
    assert g.snapshot()["limit"] == 2
    g.enter(limits)
    assert g.snapshot()["limit"] == 1
    permit, _ = g.acquire("catalog", 500, limits)
    assert g.acquire("catalog", 500, limits)[1]["reason"] == "capacity"
    g.release(permit, "ok")
    g.enter(limits)
    g.enter(limits)
    assert g.acquire("catalog", 500, limits, observe=True)[1]["reason"] == "turn_pressure"
    assert not g.snapshot()["cooldown_ms"] and not g.snapshot()["active"]


def episodes(split="train"):
    def make(ms):
        return tuple(Wave(p, (ms,)*5, 7, True) for p in PHASES)
    arms = {"current": make(100), "balanced": make(80)}
    if split == "train":
        arms.update(compact=make(110), rebound=make(90))
    return [Episode(split, f"{split}-{i}", dict(arms)) for i in range(5)]


def test_freeze_and_holdout_no_reselection():
    trained = train(episodes())
    assert trained["choice"] == "balanced"
    test = episodes("holdout")
    result = validate(trained, test)
    assert result["recommendation"] == "balanced"
    assert not result["published"] and not result["benefit_confirmed"]
    test[0] = replace(test[0], key="train-3")
    with pytest.raises(ValueError):
        validate(trained, test)


@pytest.mark.parametrize("reason", ["peak", "integrity", "tail", "pressure", "unstable"])
def test_holdout_veto(reason):
    test = episodes("holdout")
    for e in test:
        waves = e.arms["balanced"]
        if reason == "unstable":
            e.arms["balanced"] = e.arms["current"]
        else:
            changes = {"peak": {"peak": 8}, "integrity": {"verified": False},
                       "tail": {"durations": (108,)*5}, "pressure": {"durations": (111,)*5}}[reason]
            e.arms["balanced"] = waves[:2] + (replace(waves[2], **changes),) + waves[3:]
    decision = validate(train(episodes()), test)
    assert reason in decision["holdout"]["blocked"]
    assert decision["recommendation"] == "current"


def test_no_winner_keeps_current():
    trials = episodes()
    for e in trials:
        for name in PROFILES:
            e.arms[name] = e.arms["current"]
    assert train(trials)["choice"] == "current"


@pytest.mark.parametrize("bad", ["duplicate", "few", "split", "duration", "phase", "pair", "profile"])
def test_reject_invalid_experiments(bad):
    data = episodes()
    e = data[-1]
    waves = e.arms["balanced"]
    if bad == "duplicate":
        data[0] = e
    elif bad == "few":
        data.pop()
    elif bad == "split":
        data[-1] = replace(e, split="holdout")
    elif bad == "phase":
        e.arms["balanced"] = waves[:-1]
    elif bad == "profile":
        e.arms.pop("current")
    else:
        e.arms["balanced"] = (replace(waves[0], durations=(True,)*5 if bad == "duration" else (50,)*4),) + waves[1:]
    with pytest.raises(ValueError):
        train(data)


def sample(limit, ms, status="success", turns=3, observe=False):
    event = dict(limit=limit, reason="admitted", turns=turns, active=limit-1, group="catalog", observe=observe)
    return status, dict(elapsed_ms=ms, mode="enforce", exhausted=False, rejected=0, failovers=0,
                        critical_path=dict(incomplete=False, joins=[{"ok": True}]),
                        parallel_control=dict(profile="current", dropped=0, decisions=[event]))


def test_observation_stratified_and_no_autopromotion():
    rows = [sample(3, 200)]*21 + [sample(2, 165)]*19 + [sample(2, 1, observe=True)]*5
    assert rolling_report(rows, "current")["groups"][0]["replay_limit"] is None
    rows.append(sample(2, 165))
    report = rolling_report(rows, "current")
    assert report["groups"][0]["replay_limit"] == 2 and report["ignored"] == 5
    assert not report["benefit_confirmed"]
    for status in ("cancelled", "error", "degraded"):
        unsafe = rolling_report(rows + [sample(2, 1, status)], "current")["groups"][0]
        assert unsafe["replay_limit"] is None
    assert not rolling_report(rows, "balanced")["groups"]
    many = rolling_report([sample(1, 12, turns=n) for n in range(1, 15)], "current")
    assert len(many["groups"]) == 10 and many["omitted"] == 4


async def test_integrated_observation_and_verification(monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    policy = LatencyPolicy("enforce", parallel_enabled=True, adaptive_parallel=True,
                           parallel_limits=ParallelLimits(profile="rebound"))
    result = await run_turn(True, policy=policy, shared_registry=registry, delay=0)
    assert verified(result, result, "rebound")
    assert not verified(result, dict(result, result="different"), "rebound")
    assert not verified(result, dict(result, events=[]), "rebound")
    assert not verified(result, result, "compact")
    load = registry.latency_report()["parallel_load"]
    assert load["profile"] == "rebound"
    assert load["learning"]["groups"][0]["count"] == 1
    assert "synthetic-owner" not in str(load) and "trace_id" not in str(load)
