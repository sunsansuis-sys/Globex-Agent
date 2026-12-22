"""第十五阶段：临时收件箱、实际调度账本和签名 HTTP，模型评测仅使用合成矩阵。"""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.application.harness.policy_canary import MAX_AGE
from app.application.skill_optimizer import distill
from scripts import critic, meta_optimizer, trajectory
from scripts.eval.policy_canary import fixture as canary_fixture
from tests.test_critic import SECRET, fixture
from tests.test_meta_optimizer import sequence
from tests.test_rsi_center import URL, body, center, sign
from tests.test_rsi_experiment import exp, fake, inputs
from tests.test_rsi_scheduler import worker, edit


@pytest.mark.parametrize("stable", [False, None, 0, "false"])
async def test_unstable_input_cannot_reenter_via_export(tmp_path, stable):
    inbox = tmp_path/"inbox"
    inbox.mkdir()
    fixture(tmp_path)
    path = (tmp_path/"source").rename(inbox/"source")/"manifest.json"
    edit(path, source_stable=stable)
    trace = inbox/"converted"
    trajectory.generate(trace, manifest=path)
    assert critic.load_bundle(trace)[0]["source_status"] == "unstable"
    result = await worker(tmp_path).tick()
    assert result["status"] == "idle" and result["scan"]["excluded"] == 2
    assert not (tmp_path/"reports").exists()
    review = tmp_path/"diagnosis"
    await critic.generate(trace, review)
    with pytest.raises(ValueError, match="稳定性"):
        await distill(review, trace)
    with pytest.raises(ValueError, match="稳定性"):
        await meta_optimizer.generate(tmp_path/"blocked", trajectory_dir=trace)


async def test_signed_full_chain_and_broken_receipts(center, inputs, tmp_path, monkeypatch):
    app, client = center
    _, traces = inputs
    inbox = tmp_path/"inbox"
    inbox.mkdir()
    first = traces[0].rename(inbox/"first")
    scheduler = worker(tmp_path, evaluate="dev")
    calls = sequence(monkeypatch, "win")
    result = await scheduler.tick()
    assert result["decision"] == "review_candidate"
    assert (await scheduler.tick())["status"] == "idle" and len(calls) == 1
    headers = sign(app, "reviewer")

    async def get(suffix=""):
        response = await client.get(URL+suffix, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        data = response.json()
        assert SECRET not in response.text and str(tmp_path) not in str(data)
        return data

    dashboard = await get()
    run, = dashboard["runs"]
    job, = dashboard["schedule"]["jobs"]
    assert job["evidence"] == "linked" and job["id"] == run["task"] == result["job"]
    assert job["run"] == run["id"] and run["source"] == job["source"]
    row, = run["rounds"]
    assert row["failures"] and row["changes"] and row["eligible"] and row["cost"]
    assert (await client.post(URL+"/reviews", headers=headers, json=body(run))).status_code == 201
    assert (await get())["runs"][0]["rounds"][0]["review"]["decision"] == "accept"

    flat = tmp_path/"reports/flat"
    archived, = scheduler.output.glob("*/round-01/trajectory")
    assert critic.load_bundle(first)[2] == critic.load_bundle(archived)[2]
    await exp.prepare(flat, [archived, traces[1]])
    fake(monkeypatch, "win", "loss")
    await exp.measure(flat, "smoke", remaining=True)
    trial, = (await get("/experiments"))["experiments"]
    g1, g2 = trial["lineage"]
    assert g1["trace"] == row["trajectory_sha256"] and g1["parent"] == run["baseline"]
    assert g1["candidate"] == row["candidate_sha256"] == g2["parent"]
    assert trial["status"] == "smoke_only" and not trial["benefit_confirmed"] and not trial["published"]
    assert not (tmp_path/"local/capabilities.db").exists()
    print("signed integration", run["source"], row["trajectory_sha256"], g1["candidate"],
          job["evidence"], trial["status"], len(trial["points"]), "published", trial["published"])

    with closing(sqlite3.connect(scheduler.store.path)) as db, db:
        db.execute("UPDATE jobs SET source=?", ("0"*64,))
    conflict, = (await get())["schedule"]["jobs"]
    assert conflict["evidence"] == "conflict" and conflict["run"] is None
    (archived/"failures.json").write_bytes(b"[]")
    broken = await get()
    assert not broken["runs"] and broken["skipped"] == 1
    assert broken["schedule"]["jobs"][0]["evidence"] == "unverified"
    assert (await client.post(URL+"/reviews", headers=headers, json=body(run))).status_code == 409
    assert len((await get("/experiments"))["experiments"]) == 1


async def test_expired_control_commits_rollback_before_conflict(center, tmp_path, monkeypatch):
    app, client = center
    monkeypatch.setenv("POLICY_CANARY_OPERATORS", "ops")
    store = canary_fixture(tmp_path/"demo.db")
    app.state.canary = SimpleNamespace(store=store, failed=False)
    headers = sign(app, "ops")
    data = dict(experiment=store.experiment, contract=store.contract, revision=0, action="start")
    assert (await client.post(URL+"/canary", json=data, headers=headers)).status_code == 200
    start = store.clock()
    store.clock = lambda: start + MAX_AGE
    for rev, action in [(1, "pause"), (2, "resume")]:
        data.update(revision=rev, action=action)
        assert (await client.post(URL+"/canary", json=data, headers=headers)).status_code == 409
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT revision,phase,bps,reason FROM experiments").fetchone() == (
            2, "rolled_back", 0, "expired")
    view = (await client.get(URL+"/latency", headers=headers)).json()["canary"]
    assert view["phase"] == "rolled_back" and view["bps"] == 0
    assert store.assign("isolated", 1) is None
