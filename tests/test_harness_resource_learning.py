"""配对学习、分区隔离、复核拒绝及线上影子边界。"""
from dataclasses import replace
from hashlib import sha256
import secrets
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.application.harness.resource_learning import (
    CONTEXTS, Study, advise, binding, digest, evaluate, limits_for, load_shadow, read_study, train, validate,
)
from app.infrastructure.memory_pressure import MIB
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.resource_learning import LATENCY, RESOURCE, demo, replay, run
from tests.test_harness_memory_pressure import runner


@pytest.fixture(scope="module")
async def study():
    return await demo()


def change(study, key, value):
    data = study.model_dump()
    batch = next(b for b in data["batches"] if b["split"] == "holdout")
    turn = batch["arms"]["joint"]["turns"][0]
    turn[key] = value
    return Study.model_validate(data)


def test_frozen_frontier_and_selection(study):
    frozen = train(study)
    summary = validate(study, frozen)
    assert summary["published"] is summary["benefit_confirmed"] is False
    for key,item in summary["groups"].items():
        expected = "parallel" if key.endswith("busy") else "joint"
        assert item["choice"] == item["recommendation"] == expected
        assert expected in item["frontier"] and item["holdout"]["wins"] == 6
        assert not item["holdout"]["blocked"]
        assert item["holdout"]["base"]["count"] == (96 if key.endswith("busy") else 48)
    assert frozen["normal_low"]["frontier"] == ["joint"]
    frozen["normal_low"]["choice"] = "cache"
    with pytest.raises(ValueError):
        validate(study, frozen)


@pytest.mark.parametrize("key,value,reason", [
    ("safe", False, "safety"), ("success", False, "incomplete"), ("complete", False, "incomplete"),
    ("quality", 99, "quality_loss"), ("quality", None, "quality_unknown"),
    ("tokens", None, "usage_unknown"), ("tokens", 10000, "tokens"),
])
def test_holdout_blocks_without_reselecting(study,key,value,reason):
    modified = change(study,key,value)
    frozen = train(study)
    assert train(modified) == frozen
    group = validate(modified,frozen)["groups"]["normal_low"]
    assert reason in group["holdout"]["blocked"] and group["recommendation"] == "current"
    if value is None:
        assert group["holdout"]["score"] is None


@pytest.mark.parametrize("corrupt",["duplicate","snapshot","mixed","reorder","cross","bool","raw","negative"])
def test_reject_invalid_and_leaked_samples(study,corrupt):
    data = study.model_dump()
    first, second = data["batches"][:2]
    wave = first["arms"]["joint"]
    if corrupt=="duplicate":
        second["family"] = first["family"]
    elif corrupt=="snapshot":
        for arm in second["arms"].values():
            arm["snapshot"] = wave["snapshot"]
    elif corrupt=="mixed":
        wave["snapshot"] = digest("other")
    elif corrupt=="reorder":
        wave["turns"].reverse()
    elif corrupt=="cross":
        for arm in data["batches"][6]["arms"].values():
            arm["turns"][0]["case"] = wave["turns"][0]["case"]
    elif corrupt=="bool":
        wave["turns"][0]["tokens"] = True
    elif corrupt=="raw":
        wave["turns"][0]["text"] = "private"
    else:
        wave["turns"][0]["elapsed_ms"] = -1
    with pytest.raises(ValidationError):
        Study.model_validate(data)


def test_no_holdout_or_insufficient_families(study):
    small = Study.model_validate({**study.model_dump(),"batches":study.batches[:4]})
    assert all(v["choice"]=="current" for v in train(small).values())
    partial = Study.model_validate({**study.model_dump(),"batches":study.batches[:6]})
    result = validate(partial,train(partial))["groups"]["normal_low"]
    assert result["recommendation"]=="current" and result["holdout"]["blocked"]==["insufficient"]


def test_hard_caps_and_all_zero_tokens(study):
    data = study.model_dump()
    for b in data["batches"][:6]:
        for wave in b["arms"].values():
            for turn in wave["turns"]:
                turn["tokens"] = 0
        arm = b["arms"]["joint"]
        arm["peak_bytes"] = 2*b["arms"]["current"]["peak_bytes"]
        arm["wall_ms"] *= 2
        arm["turns"][0]["elapsed_ms"] = arm["wall_ms"]
    batch = Study.model_validate(data).batches[:6]
    trial = evaluate(batch,"joint")
    assert {"memory","tail","batch_tail","throughput"}.issubset(trial["blocked"])
    assert evaluate(batch,"cache")["score"] is not None


def test_critical_missing_and_unmanaged(study):
    report = validate(study,train(study))
    caps = dict(max_idle=1,idle_seconds=1,interval_seconds=2,groups=0)
    assert limits_for(caps,"joint")==caps
    for level,missing in [("critical",False),("normal",True)]:
        decision = advise(report,level,False,missing,caps)
        assert decision["reason"]=="protected" and decision["limits"]==caps
    assert advise(report,"normal",True,False,dict(caps,groups=None))["reason"]=="unmanaged"


def test_pin_binding_and_tamper(tmp_path,study):
    settings = SimpleNamespace(data_dir=tmp_path,resource_policy=RESOURCE,latency_policy=LATENCY,
                               llm_model="fixture",llm_base_url="offline")
    raw = study.model_copy(update=binding(settings)).model_dump_json().encode()
    pin = settings.resource_study_sha256 = sha256(raw).hexdigest()
    folder = tmp_path/"resource_learning"
    folder.mkdir()
    path = folder/(pin+".json")
    assert load_shadow(settings)=={"error":"unavailable"}
    path.write_bytes(raw)
    assert load_shadow(settings)["groups"]["normal_busy"]["recommendation"]=="parallel"
    settings.latency_policy=replace(LATENCY,slow_ms=200)
    assert load_shadow(settings)=={"error":"mismatch"}
    path.write_bytes(raw+b" ")
    assert load_shadow(settings)=={"error":"fingerprint"}
    settings.resource_study_sha256="../study"
    assert load_shadow(settings)=={"error":"fingerprint"}


async def test_shadow_projection_does_not_apply(study,monkeypatch):
    from app.infrastructure import operational_metrics as metrics
    monkeypatch.setattr(metrics,"registry",metrics.MetricsRegistry())
    o = runner()
    c = o.resources
    c.memory.learning = validate(study,train(study))
    c.memory.sample(50*MIB)
    assert c._limits.max_idle == 16 and not c.memory.governor._memory_caps
    api = FastAPI()
    register_rsi_routes(api)
    api.state.identity_policy = IdentityPolicy("hmac",secrets.token_hex(32))
    api.state.metrics_reader_buyers = ("ops",)
    api.state.resources = c
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://local") as client:
        url = "/commerce/rsi/latency"
        assert (await client.get(url)).status_code==401
        response = await client.get(url,headers={"Authorization":"Bearer "+api.state.identity_policy.issue("ops")})
    assert response.headers["cache-control"]=="no-store"
    memory=response.json()["resource_lifecycle"]["memory"]
    assert memory["history"][-1]["advice"]["limits"]["max_idle"]==8
    assert memory["history"][-1]["applied"]["max_idle"]==16
    assert study.batches[0].family not in response.text
    c.memory.sample(110*MIB)
    assert c.memory.snapshot()["history"][-1]["advice"]["reason"]=="protected"
    await c.stop()


async def test_cli_fresh_folder_and_feedback(tmp_path,study):
    path = tmp_path/"feedback.json"
    path.write_text(change(study,"quality",40).model_dump_json(),encoding="utf8")
    out = tmp_path/"evidence"
    result = await run(out,path)
    assert result["groups"]["normal_low"]["recommendation"]=="current"
    assert (out/"report.html").is_file() and (out/"source.json").is_file()
    assert sha256((out/"frozen.json").read_bytes()).hexdigest()==result["frozen_sha256"]
    with pytest.raises(ValueError):
        await run(out,path)


def test_invalid_file_omits_rejected_input(tmp_path):
    path = tmp_path/"bad.json"
    path.write_text('{"unexpected":"private-failure-input"}',encoding="utf8")
    with pytest.raises(ValueError) as exc:
        read_study(path)
    assert "private-failure-input" not in str(exc.value)


async def test_isolated_replay_keeps_global_governor(study,monkeypatch):
    from app.infrastructure import operational_metrics
    monkeypatch.setattr(operational_metrics, "registry", operational_metrics.MetricsRegistry())
    from app.infrastructure.operational_metrics import registry
    before = registry.parallel_governor.snapshot()
    result = validate(study,train(study))
    states = {}
    for key in CONTEXTS:
        await replay(key,result["groups"][key]["recommendation"],12,None,result,states)
    assert set(states)==set(CONTEXTS) and registry.parallel_governor.snapshot()==before
