"""再学习、回滚与权限的离线契约。测试账本只放在临时目录。"""
import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import secrets
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from app.application.harness.policy_retraining import RetrainPolicy, Retraining, prepare, Rejected
from app.application.harness.resource_learning import binding, digest, load_shadow
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.policy_retraining import run
from scripts.eval.resource_learning import demo, LATENCY, RESOURCE
from tests.test_harness_latency_budget import Clock
from tests.test_harness_memory_pressure import runner, step
from tests.test_harness_policy_drift import monitor, feed


@pytest.fixture(scope="module")
async def fixture():
    return await demo()


def settings(tmp_path):
    return SimpleNamespace(data_dir=tmp_path, resource_policy=RESOURCE, latency_policy=LATENCY,
                           llm_base_url="offline", llm_model="fixture", resource_study_sha256="")


def save(study, cfg, suffix=""):
    folder = cfg.data_dir / "resource_learning"
    folder.mkdir(exist_ok=True)
    data = study.model_dump()
    if suffix:
        data["dataset_sha256"] = digest(suffix)
        for b in data["batches"]:
            b["family"] = digest([suffix, b["family"]])
            for arm in b["arms"].values():
                arm["snapshot"] = digest([suffix, arm["snapshot"]])
                for turn in arm["turns"]:
                    turn["case"] = digest([suffix, turn["case"]])
    # 仅用于隔离测试运行时的指纹绑定与来源检查。
    data.update(binding(cfg), execution="controlled_replay")
    raw = json.dumps(data).encode()
    pin = sha256(raw).hexdigest()
    (folder/(pin+".json")).write_bytes(raw)
    return pin


@pytest.mark.parametrize("pins", [("../path",), ("a"*64,)*2, tuple(digest(i) for i in range(9)), ["a"*64]])
def test_invalid_studies(pins):
    with pytest.raises(ValueError):
        RetrainPolicy(pins)


def test_disabled_and_dependencies(monkeypatch):
    monkeypatch.delenv("POLICY_RETRAIN_STUDIES", raising=False)
    assert not load_settings(require_llm_key=False).policy_retraining.studies
    monkeypatch.setenv("POLICY_RETRAIN_STUDIES", "a"*64)
    monkeypatch.setenv("POLICY_DRIFT_ENABLED", "0")
    with pytest.raises(ValueError):
        load_settings(require_llm_key=False)
    monkeypatch.setenv("POLICY_DRIFT_ENABLED", "1")
    monkeypatch.setenv("RESOURCE_LIFECYCLE_MODE", "observe")
    monkeypatch.setenv("MEMORY_PRESSURE_MODE", "observe")
    monkeypatch.setenv("MEMORY_RSS_BUDGET_MB", "256")
    cfg = load_settings(require_llm_key=False)
    assert cfg.policy_retraining.studies == ("a"*64,)
    with pytest.raises(ValueError):
        replace(cfg, resource_study_sha256="a"*64)


def test_provenance_and_consumption(fixture, tmp_path):
    cfg = settings(tmp_path)
    a = save(fixture, cfg)
    b = save(fixture, cfg, "second")
    folder = tmp_path/"resource_learning"
    with pytest.raises(Rejected, match="mismatch"):
        prepare(folder, (a,), "", dict(binding(cfg), policy_sha256="f"*64))
    raw = fixture.model_copy(update=binding(cfg)).model_dump_json().encode()
    synthetic = sha256(raw).hexdigest()
    (folder/(synthetic+".json")).write_bytes(raw)
    with pytest.raises(Rejected, match="mismatch"):
        prepare(folder, (synthetic,), "", binding(cfg))
    assert prepare(folder, (a,b), "", binding(cfg))["study_sha256"] == a
    assert prepare(folder, (a,b), "", binding(cfg))["study_sha256"] == b
    with pytest.raises(Rejected, match="exhausted"):
        prepare(folder, (a,b), "", binding(cfg))
    c = save(fixture.model_copy(update={"dataset_sha256":digest("different")}), cfg)
    with pytest.raises(Rejected, match="overlap"):
        prepare(folder, (c,a), "", binding(cfg))
    with pytest.raises(Rejected, match="overlap"):
        prepare(folder, (c,), a, binding(cfg))
    path = folder/(c+".json")
    path.write_bytes(path.read_bytes()+b" ")
    with pytest.raises(Rejected, match="fingerprint"):
        prepare(folder, (c,), "", binding(cfg))


def test_replacement_must_also_beat_previous_recommendation(fixture, tmp_path):
    cfg = settings(tmp_path)
    prior = save(fixture, cfg)
    changed = fixture.model_copy(deep=True)
    for batch in changed.batches:
        if batch.split == "train" and batch.context == "normal_low":
            # 训练改选缓存，独立留出中原联合策略占用更低。
            batch.arms["joint"] = batch.arms["current"]
    pin = save(changed, cfg, "independent")
    result = prepare(tmp_path/"resource_learning", (pin,), prior, binding(cfg))
    group = result["groups"]["normal_low"]
    assert not group["holdout"]["blocked"] and group["previous"]["reference"] == "joint"
    assert "previous" in result["blocked"] and group["previous"]["blocked"]


async def test_concurrent_claim_once(fixture, tmp_path):
    cfg = settings(tmp_path)
    pin = save(fixture, cfg)
    def work():
        return prepare(tmp_path/"resource_learning", (pin,), "", binding(cfg))
    results = await asyncio.gather(asyncio.to_thread(work), asyncio.to_thread(work), return_exceptions=True)
    assert sum(isinstance(r, Rejected) for r in results) == 1
    assert sum(isinstance(r, dict) for r in results) == 1


def candidate():
    return dict(blocked=[], study_sha256=digest(1), frozen_sha256=digest(2), execution="synthetic")


async def trigger(d, cycle):
    feed(d)
    feed(d, ms=140)
    cycle.tick()
    assert cycle.snapshot()["phase"] == "armed"
    feed(d, ms=140)
    cycle.tick()
    await asyncio.gather(cycle._job, return_exceptions=True)
    cycle.tick()


async def activate(d, cycle):
    await trigger(d, cycle)
    assert cycle.snapshot()["phase"] == "waiting"
    for _ in range(2):
        feed(d)
        cycle.tick()
    assert cycle.snapshot()["phase"] == "shadow"


async def test_no_mix_only_trigger():
    d = monitor()
    cycle = Retraining(d, None, candidate)
    feed(d)
    feed(d, 32, kind="comparison", ms=400)
    cycle.tick()
    assert cycle.snapshot()["runs"] == 0 and cycle.report is None


@pytest.mark.parametrize("reason", ["stale", "regression", "pressure", "coverage", "manual", "shutdown"])
async def test_rollback_guards(reason):
    clock = Clock()
    d = monitor(clock)
    base = {"study_sha256":digest("previous")}
    cycle = Retraining(d, base, candidate)
    await activate(d, cycle)
    ticket = cycle.snapshot()["ticket"]
    assert cycle.report != base
    if reason == "stale":
        clock.ms += 60000
    elif reason == "regression":
        feed(d, 32, ms=160)
    elif reason == "coverage":
        feed(d, kind="catalog")
    elif reason == "manual":
        assert not cycle.rollback("wrong") and cycle.rollback(ticket)
    elif reason == "shutdown":
        await cycle.stop()
    if reason not in ("manual","shutdown"):
        cycle.tick(protected=reason=="pressure")
    assert cycle.snapshot()["reasons"] == [reason]
    assert cycle.report is base and cycle.snapshot()["rollbacks"] == 1
    assert not cycle.rollback(ticket)
    assert cycle.snapshot()["runs"] == 1


async def test_late_result_never_overwrites_rollback():
    d = monitor()
    cycle = Retraining(d, None, candidate)
    feed(d)
    feed(d, 32, ms=160)
    cycle.tick()
    cycle.tick(protected=True)
    await asyncio.gather(cycle._job)
    cycle.tick()
    assert cycle.snapshot()["phase"] == "blocked" and cycle.report is None
    feed(d, 32)
    cycle.tick()
    assert cycle.snapshot()["phase"] == "armed"
    feed(d, 32, ms=160)
    cycle.tick()
    await asyncio.gather(cycle._job)
    feed(d, 80, ms=160)
    cycle.tick()
    assert cycle.snapshot()["reasons"] == ["timeout"]
    assert cycle.report is None and cycle.snapshot()["runs"] == 2


async def test_fault_is_sanitized_and_deduplicated():
    def broken():
        raise OSError("private-path")
    d = monitor()
    cycle = Retraining(d, None, broken)
    await trigger(d, cycle)
    feed(d, 160, ms=140)
    cycle.tick()
    result = cycle.snapshot()
    assert result["runs"] == 1 and result["reasons"] == ["invalid"]
    assert "private-path" not in json.dumps(result)


async def test_signed_rollback_and_exact_anchor(fixture, tmp_path, monkeypatch):
    cfg = settings(tmp_path)
    cfg.resource_study_sha256 = save(fixture, cfg)
    cfg.policy_retraining = RetrainPolicy((save(fixture, cfg, "fresh"),))
    base = load_shadow(cfg)
    local = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", local)
    c = runner().resources
    d = local.policy_drift = monitor()
    cycle = c.memory.retraining = Retraining.configure(cfg, d, base)
    await activate(d, cycle)
    row = step(c, 50)
    assert c.memory.learning["study_sha256"] != base["study_sha256"]
    assert row["applied"]["max_idle"] == 16 and row["advice"]["limits"]["max_idle"] == 8
    api = FastAPI()
    register_rsi_routes(api)
    api.state.resources = c
    api.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    api.state.metrics_reader_buyers = ("reader", "ops")
    monkeypatch.setenv("POLICY_ROLLBACK_BUYERS", "ops")
    path = "/commerce/rsi/retraining/rollback"
    read = "/commerce/rsi/latency"
    def headers(user):
        return {"Authorization":"Bearer "+api.state.identity_policy.issue(user)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        first = await client.get(read, headers=headers("reader"))
        assert "ticket" not in first.json()["resource_lifecycle"]["memory"]["retraining"]
        ops = await client.get(read, headers=headers("ops"))
        body = {"ticket":ops.json()["resource_lifecycle"]["memory"]["retraining"]["ticket"]}
        assert (await client.post(path,json=body)).status_code == 401
        assert (await client.post(path,json=body,headers=headers("reader"))).status_code == 403
        assert (await client.post(path,json=dict(body, force=True),headers=headers("ops"))).status_code == 422
        r = await client.post(path,json=body,headers=headers("ops"))
        assert r.json()==dict(rolled_back=True,published=False) and r.headers["cache-control"]=="no-store"
        assert (await client.post(path,json=body,headers=headers("ops"))).status_code==409
    assert c.memory.learning is base and "advice" not in c.memory.snapshot()["history"][-1]
    assert c._limits.max_idle==16 and not local.parallel_governor._memory_caps
    await c.memory.stop()
    assert c.memory.retraining is None


async def test_container_starts_and_stops_without_external_services(monkeypatch, tmp_path, fixture):
    from unittest.mock import AsyncMock
    from app import composition
    from app.application.harness.policy_drift import DriftPolicy
    local = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", local)
    for key in ("bootstrap_product_index","bootstrap_category_knowledge"):
        monkeypatch.setattr(composition, key, AsyncMock())
    monkeypatch.setattr(composition, "shutdown_tracing", lambda: None)
    cfg = replace(load_settings(require_llm_key=False), data_dir=tmp_path, resource_policy=RESOURCE,
                  latency_policy=LATENCY, policy_drift=DriftPolicy(True,16), resource_study_sha256="")
    cfg = replace(cfg, policy_retraining=RetrainPolicy((save(fixture, cfg),)))
    orchestrator = runner()
    memory = orchestrator.resources.memory
    memory.probe = lambda: 50*1024**2
    container = composition.Container(cfg, AsyncMock(), orchestrator, AsyncMock(), None, None, None,
                                      None, None, None, None, AsyncMock(), None, None, resources=orchestrator.resources)
    await container.startup()
    try:
        assert local.policy_drift is container.policy_drift
        feed(local.policy_drift)
        feed(local.policy_drift, 32, ms=160)
        memory.sample(50*1024**2)
        assert memory.snapshot()["retraining"]["phase"] == "training"
    finally:
        await container.shutdown()
    assert local.policy_drift is memory.retraining is memory.learning is None
    assert memory._task is None and not local.parallel_governor._memory_caps


async def test_isolated_replay(tmp_path):
    normal = await run(tmp_path/"normal")
    fault = await run(tmp_path/"fault", True)
    assert normal["frozen_sha256"] == fault["frozen_sha256"]
    assert normal["phase"]=="rolled_back" and fault["phase"]=="blocked"
    assert not normal["published"] and not normal["benefit_confirmed"]
    with pytest.raises(ValueError):
        await run(tmp_path/"normal")
