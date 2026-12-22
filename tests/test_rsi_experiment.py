"""多代评测和独立留出校验使用临时合成矩阵，不作为模型收益证据。"""
import json
import os

import httpx
import pytest
from fastapi import FastAPI

from app.application import rsi_experiment as exp
from app.domain.learning import canonical, digest
from app.domain.rsi_benefit import paired_result, signal, summarize
from app.infrastructure.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts import skill_optimizer, trajectory
from scripts.eval import skill_gate as gate
from tests.test_critic import fixture, SECRET
from tests.test_learning_release import matrix as release_matrix, SUITE
from tests.test_skill_optimizer import matrix


def load(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_bytes(canonical(data).encode())


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    traces = [fixture(tmp_path)]
    source = tmp_path/"source"
    rows = load(source/"results.json")
    rows[1].update(tool_calls=[], violations=["未实际执行检索"])
    save(source/"results.json", rows)
    traces.append(tmp_path/"next")
    trajectory.generate(traces[-1], manifest=source/"manifest.json")
    monkeypatch.setenv("LLM_MODEL", "unit")
    monkeypatch.setenv("LLM_BASE_URL", "unit-gateway")
    return tmp_path/"reports/series/trial", traces


def fake(monkeypatch, *mutations):
    calls = []

    async def evaluate(work, profile):
        docs = {arm: load(work/(arm+".json")) for arm in gate.ARMS}
        folder = work/"evaluation"
        folder.mkdir()
        mutation = mutations[len(calls)]
        calls.append(docs)
        matrix(folder, docs, profile, mutation)
        meta = load(folder/"manifest.json")
        meta.update(source=gate.frozen_source(), gateway_sha256=digest("unit-gateway"))
        if mutation == "drift":
            meta["gateway_sha256"] = digest("other-gateway")
        save(folder/"manifest.json", meta)
        for name in gate.ARTIFACTS:
            if not (folder/name).exists():
                (folder/name).write_bytes(b"fixture")

    monkeypatch.setattr(skill_optimizer, "evaluate", evaluate)
    return calls


async def test_preregister_resume_and_replay(inputs, monkeypatch):
    root, traces = inputs
    calls = fake(monkeypatch, "win", "loss")
    start = await exp.prepare(root, traces)
    assert start["status"] == "planned" and not calls
    first = await exp.measure(root, "smoke")
    assert first["status"] == "partial" and len(calls)==1
    second = await exp.measure(root, "smoke")
    assert second["status"] == "smoke_only" and second["break_even_runs"] is None
    assert calls[0]["baseline"] == calls[1]["baseline"]
    assert calls[1]["candidate"]["body"].startswith(calls[0]["candidate"]["body"])
    assert second["lineage"][1]["parent"] == digest(calls[0]["candidate"])
    assert second["points"][1]["forgotten"] == 1
    assert second["points"][1]["ci95_pp"] is None and second["total_tokens"] == 192
    assert await exp.verify(root) == second
    with pytest.raises(ValueError):
        await exp.measure(root, "smoke")
    with pytest.raises(ValueError):
        await exp.audit(root, root)
    assert len(calls)==2 and not second["published"] and not second["benefit_confirmed"]


async def test_plan_rejects_duplicate_and_holdout(inputs):
    root, traces = inputs
    with pytest.raises(ValueError):
        await exp.prepare(root, [traces[0],traces[0]])
    source = traces[0].parent/"source"
    save(source/"manifest.json", {**load(source/"manifest.json"), "profile":"release"})
    trajectory.generate(source/"excluded", manifest=source/"manifest.json")
    with pytest.raises(ValueError):
        await exp.prepare(root.parent/"other", [source/"excluded", traces[1]])


async def test_profile_and_environment_pinned_before_call(inputs, monkeypatch):
    root, traces = inputs
    calls = fake(monkeypatch)
    await exp.prepare(root, traces)
    with pytest.raises(ValueError):
        await exp.measure(root, "dev")
    monkeypatch.setenv("LLM_MODEL", "changed")
    with pytest.raises(ValueError):
        await exp.measure(root, "smoke")
    assert not calls


@pytest.mark.parametrize("mutation", ["drift","usage","missing","ledger","contract"])
async def test_invalid_round_stops_and_preserves_failure(inputs, monkeypatch, mutation):
    root, traces = inputs
    calls = fake(monkeypatch, mutation)
    await exp.prepare(root, traces)
    with pytest.raises(ValueError):
        await exp.measure(root, "smoke", remaining=True)
    assert (root/"measurements/g01/failure.json").exists() and len(calls)==1
    assert not (root/"checkpoints/g01").exists()
    with pytest.raises(ValueError):
        await exp.verify(root)


async def test_aggregate_status_and_tamper_quarantine(inputs, monkeypatch):
    root, traces = inputs
    fake(monkeypatch, "tie", "win")
    await exp.prepare(root, traces)
    await exp.measure(root, "smoke", remaining=True)
    api = FastAPI()
    register_rsi_routes(api, preview=True,root=root.parent.parent,data_dir=root/"unused")
    api.state.identity_policy = IdentityPolicy("hmac", os.urandom(32).hex())
    api.state.metrics_reader_buyers = ("ops",)
    headers = {"Authorization":"Bearer "+api.state.identity_policy.issue("ops")}
    url = "/commerce/rsi/experiments"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 401
        response = await client.get(url,headers=headers)
        assert response.headers["cache-control"] == "no-store"
        assert SECRET not in response.text and "unit-gateway" not in response.text
        assert response.json()["experiments"][0]["points"][1]["wins"] == 1
        (root/"checkpoints/g01/summary.json").write_bytes(b"{}")
        view = (await client.get(url,headers=headers)).json()
        assert view == {"experiments":[], "skipped":1, "older":0}


def signed_release(root, docs, monkeypatch):
    monkeypatch.setenv(gate.KEY_ENV, os.urandom(32).hex())
    root.mkdir()
    meta, _, rows = release_matrix(docs["candidate"])
    meta.update(model="unit", source=gate.frozen_source(), skill_hashes={k:digest(d) for k,d in docs.items()})
    for row in rows:
        if row.get("arm"):
            row["usage"][0]["model_execution"]["requested_model"] = "unit"
            row.update(skill_reference_loaded=True,reference_hash=meta["skill_hashes"][row["arm"]])
    summary = {"decision":gate.decide(meta,docs,rows,SUITE)}
    for k,v in (("manifest",meta),("summary",summary),("skill-documents",docs),
                ("suite",SUITE),("results",rows),("failures",[]),("validation",{})):
        save(root/(k+".json"),v)
    for name in ("source.tar.gz","report.html"):
        (root/name).write_bytes(b"fixture")
    (root/"attempts.jsonl").write_text("".join(canonical(e)+"\n" for row in rows for e in gate.ledger_entries(row)))
    gate.write_receipt(root,meta,docs,rows,summary,gate.signing_key())


async def test_release_bound_to_final_generation(inputs, monkeypatch):
    root, traces = inputs
    calls = fake(monkeypatch,"win","win")
    await exp.prepare(root,traces,"dev")
    result = await exp.measure(root,"dev",remaining=True)
    assert result["status"] == "inconclusive" and result["points"][1]["retained"] == 1
    assert result["points"][0]["families"] == 16 and result["points"][0]["ci95_pp"][0] == 0
    wrong = root.parent/"wrong"
    signed_release(wrong,calls[0],monkeypatch)
    with pytest.raises(ValueError):
        await exp.audit(root, wrong)
    release = root.parent/"release"
    signed_release(release,calls[1],monkeypatch)
    report = await exp.audit(root,release)
    assert report["gate"] == "PASS" and report["holdout"]["families"] == 24
    assert report["signal"] == "inconclusive" and not report["benefit_confirmed"]
    (release/"attempts.jsonl").write_bytes(b"")
    with pytest.raises(ValueError):
        await exp.audit(root,release)


def test_paired_statistics_and_break_even():
    rows = [dict(execution="real_model",family=str(i),case_id=str(i),repetition=0,arm=a,usage=[{}],
                 passed=a=="candidate") for i in range(4) for a in gate.ARMS]
    metrics = {"baseline":{"tokens":40,"runs":4,"p95_ms":50}, "candidate":{"tokens":30,"runs":4,"p95_ms":45}}
    point, wins = paired_result(rows,metrics,"dev")
    assert point["ci95_pp"] == [100,100] and signal(point) == "quality_signal"
    plan = {"lineage":[{"parent":"f"},{}],"profile":"dev"}
    assert summarize(plan,[point,point])["break_even_runs"] == 56
    assert signal({**point,"forgotten":1}) == "regression"
    assert signal({**point,"saved_ms":-1}) == "overhead"
    for row in rows:
        row["passed"] = False
    lost, _ = paired_result(rows,metrics,"dev",set(),wins)
    assert lost["forgotten"] == 0 and lost["lost_from_history"] == 4 and signal(lost) == "regression"
