"""合成配对只检查增量归因、回放和停止条件。"""
import asyncio

import pytest

from app.application import rsi_experiment as exp
from app.domain.rsi_progress import ImprovementHistory
from app.infrastructure.rsi_store import RSIStore
from scripts import meta_optimizer, skill_optimizer
from tests.test_critic import fixture
from tests.test_meta_optimizer import sequence
from tests.test_rsi_experiment import fake, inputs, load, save


def record(history, base, trial, tokens=100, ms=10):
    pairs = [dict(case=str(i//2), repeat=i%2, baseline=b=="1", candidate=c=="1")
             for i, (b, c) in enumerate(zip(base, trial, strict=True))]
    stats = dict(runs=len(pairs), passed=base.count("1"), tokens=100, p95_ms=10)
    return history.observe(pairs, dict(baseline=stats, candidate=dict(stats, tokens=tokens, p95_ms=ms,
                                                                    passed=trial.count("1"))), 2*len(pairs))


def test_repeat_numbers_and_loss_recovery_do_not_inflate_discovery():
    history = ImprovementHistory()
    first = record(history, "0011", "1111")
    snapshot = history.summary()
    assert first["new"] == 2 and first["new_cases"] == 1 and first["tokens_per_new"] == 100
    again = record(history, "0001", "1111")
    assert again["state"] == "stagnant" and again["repeated"] == 2 and again["known"] == 1
    assert again["new"] == again["change_pp"] == 0 and again["quality_pp"] == 75
    loss = record(history, "0001", "0101")
    assert loss["hidden"] == 2 and loss["state"] == "regression" and loss["losses"] == 0
    assert loss["change_pp"] == -50 and loss["active"] == 1
    fixed = record(history, "0011", "1111")
    assert fixed["restored"] == 2 and fixed["new"] == 0 and fixed["state"] == "restored"
    assert fixed["tokens_per_new"] is None
    result = history.summary()
    assert result["tokens_per_active"] == 400 and result["calls"] == 32
    assert len(snapshot["rounds"]) == 1 and not result["benefit_confirmed"] and not result["published"]


def test_efficiency_requires_preserved_coverage_and_no_repeat():
    history = ImprovementHistory()
    assert record(history, "11", "11", 80)["state"] == "efficiency"
    assert record(history, "11", "11", 90)["state"] == "stagnant"
    assert record(history, "11", "11", 80, 11)["state"] == "overhead"
    assert history.stop_reason(max_stagnant=2) == "stagnant"
    assert record(history, "11", "11", 80, 8)["state"] == "efficiency"
    assert not history.stop_reason(max_stagnant=1)
    assert record(history, "11", "10", 50, 5)["state"] == "regression"
    assert history.stop_reason(stop_on_regression=True) == "regression"
    assert history.summary()["tokens_per_active"] is None


def test_mixed_win_and_loss_no_unit_return_or_incompatible_pairs():
    history = ImprovementHistory()
    row = record(history, "10", "01")
    assert row["new"] == row["losses"] == 1 and row["tokens_per_new"] is None
    pair = dict(case="1", repeat=0, baseline=True, candidate=True)
    with pytest.raises(ValueError, match="重复"):
        history.observe([pair, pair], {}, 1)
    with pytest.raises(ValueError, match="集合"):
        history.observe([pair], {}, 1)
    assert len(history.rounds) == 1


async def test_stagnation_survives_replay_and_corrupt_evidence_never_counts(inputs, monkeypatch):
    root, traces = inputs
    calls = fake(monkeypatch, "tie", "win")
    await exp.prepare(root, traces)
    for limit in (0, False, -2, 1.5):
        with pytest.raises(ValueError, match="正整数"):
            await exp.measure(root, "smoke", remaining=True, max_stagnant=limit)
    assert not calls
    for _ in range(2):
        stopped = await exp.measure(root, "smoke", remaining=True, max_stagnant=1)
        assert stopped["stop_reason"] == "stagnant" and len(calls) == 1
    assert not (root/"measurements/g02").exists()
    final = await exp.measure(root, "smoke")
    report = await exp.outcomes(root)
    assert len(calls) == 2 and report["rounds"][-1]["known"] == 1
    assert report["tokens"] == final["total_tokens"] and report["discovered"] == 0
    assert final == await exp.verify(root)
    save(root/"measurements/g01/evaluation/results.json", [])
    with pytest.raises(ValueError):
        await exp.outcomes(root)
    assert (await exp.catalog(root.parent))["skipped"] == 1


def drop_pair(mp, step):
    original = skill_optimizer.evaluate

    async def shifted(work, profile):
        await original(work, profile)
        if step in work.parts:
            path = work/"evaluation/results.json"
            rows = load(path)
            for row in [r for r in rows if "arm" in r][2:4]:
                row.update(tool_calls=[], passed=False, violations=["未实际执行检索"])
            save(path, rows)

    mp.setattr(skill_optimizer, "evaluate", shifted)


async def test_history_gap_blocks_review_and_dashboard(tmp_path, monkeypatch):
    sequence(monkeypatch, "loss", "win")
    drop_pair(monkeypatch, "round-02")
    root = tmp_path/"meta/run"
    result = await meta_optimizer.generate(root, trajectory_dir=fixture(tmp_path), evaluate="dev", max_rounds=2)
    assert result["decision"] == "history_gap" and result["selected_for_review"] is None
    assert result["rounds"][-1]["assessment"]["decision"] == "review_candidate"
    assert await meta_optimizer.verify(root) == result
    dashboard = await asyncio.to_thread(RSIStore(root.parent, tmp_path/"data").dashboard)
    last = dashboard["runs"][0]["rounds"][-1]
    assert last["outcome"]["hidden"] == 1 and not last["eligible"]


async def test_legacy_snapshot_remains_verifiable_but_risk_overrides_signal(inputs, monkeypatch):
    root, traces = inputs
    fake(monkeypatch, "win", "win")
    drop_pair(monkeypatch, "g02")
    await exp.prepare(root, traces, "dev")
    view = await exp.measure(root, "dev", remaining=True)
    assert view == await exp.verify(root)
    assert view["status"] == "regression" and view["stability"]["regressions"] == [2]
    assert view["outcomes"]["rounds"][-1]["hidden"] == 1 and view["break_even_runs"] is None
    assert "outcomes" not in load(root/"checkpoints/g02/summary.json")
    assert (await exp.catalog(root.parent))["experiments"][0]["status"] == "regression"
