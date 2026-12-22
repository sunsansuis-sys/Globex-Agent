"""调度测试使用合成轨迹与临时数据库，不调用外部服务。"""
import asyncio
import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from app.application.rsi_scheduler import Scheduler
from app.infrastructure.rsi_store import RSIStore
from scripts import meta_optimizer, rsi_scheduler
from tests.test_critic import SECRET, fixture
from tests.test_meta_optimizer import sequence, unexpected
from tests.test_trajectory import PRIVATE, harness


def worker(root, **options):
    return Scheduler(root/"inbox", root/"reports", root/"local", **options)


@pytest.fixture
def inbox(tmp_path):
    path = tmp_path/"inbox"
    path.mkdir()
    fixture(path)
    return path


def edit(path, **changes):
    meta = json.loads(path.read_bytes())
    path.write_text(json.dumps({**meta, **changes}), encoding="utf8")


async def test_auto_discovery_dedup_pause_privacy_and_projection(inbox, tmp_path):
    scheduler = worker(tmp_path)
    store = scheduler.store
    assert store.status() is None
    store.pause(True)
    assert (await scheduler.tick())["status"] == "paused"
    store.pause(False)
    with store.exclusive() as locked:
        assert locked and (await scheduler.tick())["status"] == "busy"
    result = await scheduler.tick()
    assert result["decision"] == "draft"
    assert (await worker(tmp_path).tick())["status"] == "idle"
    view = await asyncio.to_thread(RSIStore(tmp_path/"reports", tmp_path/"local").dashboard)
    info = view["schedule"]
    job, = info["jobs"]
    assert info["scan"]["duplicates"] == 1 and job["failures"] == 1
    assert info["modelJobsToday"] == 0 and info["counts"] == {"completed": 1}
    assert view["runs"][0]["id"] == result["run"] == job["run"]
    assert SECRET not in json.dumps(view) and str(tmp_path) not in json.dumps(view)
    assert SECRET.encode() not in store.path.read_bytes()
    assert not (tmp_path/"local/capabilities.db").exists()
    with pytest.raises(ValueError):
        store.retry(job["id"])


async def test_quarantine_and_no_work(inbox, tmp_path, monkeypatch):
    monkeypatch.setattr(meta_optimizer, "generate", unexpected)
    for state in ("release", "holdout", "unstable", "partial", "mixed", "clean"):
        path = shutil.copytree(inbox/"source", inbox/state)
        if state in {"release", "holdout"}:
            edit(path/"manifest.json", profile=state)
        if state == "unstable":
            edit(path/"manifest.json", source_stable=False)
        if state == "mixed":
            suite = json.loads((path/"suite.json").read_bytes())
            suite["cases"][0]["split"] = "holdout"
            edit(path/"suite.json", cases=suite["cases"])
        if state in {"partial", "clean"}:
            rows = json.loads((path/"results.json").read_bytes())
            if state == "clean":
                rows[1].update(passed=True, violations=[])
            else:
                rows.pop()
            (path/"results.json").write_text(json.dumps(rows), encoding="utf8")
    edit(inbox/"source/manifest.json", status="running")
    (inbox/"trajectory/report.html").write_text("tampered", encoding="utf8")
    result = await worker(tmp_path, evaluate="dev", with_model=True).tick()
    assert result["status"] == "idle"
    assert {k: result["scan"][k] for k in ("excluded", "clean", "invalid")} == {
        "excluded": 6, "clean": 1, "invalid": 1}


async def test_one_per_tick_daily_limit_and_review(inbox, tmp_path, monkeypatch):
    calls = sequence(monkeypatch, "win", "tie")
    second = shutil.copytree(inbox/"source", inbox/"second")
    edit(second/"manifest.json", revision=2)
    scheduler = worker(tmp_path, evaluate="dev")
    result = await scheduler.tick()
    assert result["decision"] == "review_candidate" and len(calls) == 1
    assert (await worker(tmp_path, evaluate="dev").tick())["status"] == "daily_limit"
    assert scheduler.store.status()["counts"] == {"completed": 1, "queued": 1}
    view = await asyncio.to_thread(RSIStore(tmp_path/"reports", tmp_path/"local").dashboard)
    assert view["runs"][0]["rounds"][0]["eligible"]
    assert not (tmp_path/"local/capabilities.db").exists()
    monkeypatch.setattr("app.infrastructure.rsi_schedule_store.today", lambda: "2030-01-02")
    assert (await scheduler.tick())["decision"] == "inconclusive"
    assert len(calls) == 2


@pytest.mark.parametrize("complete", [True, False])
async def test_restart_reconciles_without_double_execution(inbox, tmp_path, monkeypatch, complete):
    generate = meta_optimizer.generate
    scheduler = worker(tmp_path)

    async def crash(output, **options):
        if complete:
            await generate(output, **options)
        raise asyncio.CancelledError()

    monkeypatch.setattr(meta_optimizer, "generate", crash)
    with pytest.raises(asyncio.CancelledError):
        await scheduler.tick()
    monkeypatch.setattr(meta_optimizer, "generate", unexpected)
    result = await worker(tmp_path, group="new-group").tick()
    assert result["status"] == "recovered"
    assert result["results"][0]["status"] == ("completed" if complete else "failed")
    assert (await scheduler.tick())["status"] == "idle"


async def test_failure_is_not_retried_without_operator(inbox, tmp_path, monkeypatch):
    scheduler = worker(tmp_path)
    generate = meta_optimizer.generate

    async def fail(output, **options):
        output.mkdir(parents=True)
        (output/"failure.json").write_text("{}")
        raise ValueError(SECRET)

    monkeypatch.setattr(meta_optimizer, "generate", fail)
    result = await scheduler.tick()
    assert result["error"] == "execution" and SECRET not in str(result)
    assert (await scheduler.tick())["status"] == "idle"
    scheduler.store.retry(result["job"])
    monkeypatch.setattr(meta_optimizer, "generate", generate)
    assert (await scheduler.tick())["decision"] == "draft"
    with closing(sqlite3.connect(scheduler.store.path)) as db:
        rows = db.execute("SELECT output,status FROM attempts ORDER BY number").fetchall()
    assert [r[1] for r in rows] == ["failed", "completed"] and rows[0][0] != rows[1][0]
    assert (scheduler.reports/rows[0][0]/"failure.json").is_file()


async def test_watch_polls_and_stops(inbox, tmp_path, monkeypatch):
    scheduler = worker(tmp_path)
    messages = []

    async def stop(delay):
        assert delay == 30
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", stop)
    scheduler.store.pause(True)
    with pytest.raises(asyncio.CancelledError):
        await scheduler.watch(30, messages.append)
    assert messages == [{"status": "paused"}]
    with pytest.raises(ValueError):
        await scheduler.watch(0, messages.append)


async def test_harness_outage_is_not_used_for_learning(tmp_path):
    path = tmp_path/"inbox/harness"
    path.mkdir(parents=True)
    harness(path, error="APIConnectionError")
    rows = json.loads((path/"results.json").read_bytes())
    rows.append({**rows[0], "strategy": "current", "checks": {"facts": True}, "passed": True, "error": None})
    (path/"results.json").write_text(json.dumps(rows), encoding="utf8")
    scheduler = worker(tmp_path)
    result = await scheduler.tick()
    assert result["status"] == "blocked" and result["decision"] == "operations"
    assert all(PRIVATE.encode() not in f.read_bytes() for f in scheduler.output.rglob("*") if f.is_file())


async def test_feedback_and_plan_changes_preserve_original_baseline(inbox, tmp_path, monkeypatch):
    offline = worker(tmp_path)
    initial = await offline.tick()
    baseline, = offline.output.glob("*/round-01/skill/baseline.json")
    calls = sequence(monkeypatch, "loss", "win")
    scheduler = worker(tmp_path, evaluate="smoke", max_rounds=2, baseline_skill=baseline)
    result = await scheduler.tick()
    assert result["decision"] == "smoke_only" and result["job"] != initial["job"]
    assert len(calls) == 2 and calls[0]["baseline"] == calls[1]["baseline"] == json.loads(baseline.read_bytes())
    assert calls[0]["candidate"]["body"] != calls[1]["candidate"]["body"]
    assert (await scheduler.tick())["status"] == "idle"
    assert scheduler.store.status()["modelJobsToday"] == 1


async def test_verification_failure_never_links_a_run(inbox, tmp_path, monkeypatch):
    generate = meta_optimizer.generate

    async def corrupt(output, **options):
        await generate(output, **options)
        (output/"summary.json").write_text("{}")

    monkeypatch.setattr(meta_optimizer, "generate", corrupt)
    scheduler = worker(tmp_path)
    result = await scheduler.tick()
    assert result["error"] == "verification" and result["run"] is None
    assert (await scheduler.tick())["status"] == "idle"


def test_cli_controls_and_bounds(inbox, tmp_path, capsys):
    args = ["--data-dir", str(tmp_path/"local")]
    for command, paused in (("pause", True), ("resume", False)):
        assert rsi_scheduler.main(args+[command]) == 0
        assert json.loads(capsys.readouterr().out)["paused"] is paused
    for opts in ({"daily_limit": 0}, {"evaluate": "release"}, {"max_rounds": 8}, {"group": ".."}):
        with pytest.raises(ValueError):
            worker(tmp_path, **opts)
