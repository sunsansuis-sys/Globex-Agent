"""元优化验收。矩阵替身仅验证编排和决策，不提供模型效果证据。"""
import json

import pytest

from app.application import meta_optimizer as service
from app.domain.learning import canonical, digest
from app.domain.meta_optimization import Plan
from app.infrastructure.trajectory_sources import digest as sha
from scripts import critic, meta_optimizer as meta, skill_optimizer
from tests.test_critic import Fake, SECRET, fixture
from tests.test_skill_optimizer import matrix


def load(path):
    return json.loads(path.read_bytes())


def sequence(monkeypatch, *outcomes):
    calls = []

    async def evaluate(folder, profile):
        documents = {k: load(folder/(k+".json")) for k in ("candidate", "baseline")}
        calls.append(documents)
        evidence = folder/"evaluation"
        evidence.mkdir()
        outcome = outcomes[len(calls)-1]
        matrix(evidence, documents, profile, outcome)
        manifest = load(evidence/"manifest.json")
        manifest["gateway_sha256"] = digest("other" if outcome == "changed" else "unit")
        manifest["source"] = {"sha256": digest("fixture")}
        (evidence/"manifest.json").write_text(canonical(manifest), encoding="utf8")

    monkeypatch.setattr(skill_optimizer, "evaluate", evaluate)
    return calls


def unexpected(*args, **kwargs):
    pytest.fail("不应产生模型调用或写入新版本")


@pytest.mark.parametrize("kwargs", [
    {"max_rounds": 0}, {"max_rounds": 6}, {"max_rounds": True}, {"max_reviews": 0},
    {"max_reviews": 101}, {"evaluate": "release"}, {"with_model": "false"},
])
def test_bounds(kwargs):
    with pytest.raises(ValueError):
        Plan(**kwargs)


async def test_manifest_to_draft_is_offline_and_private(tmp_path, monkeypatch):
    fixture(tmp_path)
    monkeypatch.setattr(service, "AgentScopeReviewer", unexpected)
    monkeypatch.setattr(skill_optimizer, "evaluate", unexpected)
    folder = tmp_path/"run"
    result = await meta.generate(folder, manifest=tmp_path/"source/manifest.json", max_rounds=4)
    assert result["decision"] == "draft" and len(result["rounds"]) == 1
    assert not result["published"] and not result["selected_for_review"]
    assert result["rounds"][0]["checks"] == ["price_max_major"]
    assert all(SECRET not in f.read_text("utf8") for f in folder.rglob("*") if f.is_file())
    assert await meta.verify(folder) == result
    with pytest.raises(ValueError):
        await meta.generate(folder, manifest=tmp_path/"source/manifest.json")


async def test_archived_model_review_is_replayed_without_call(tmp_path, monkeypatch):
    traces = fixture(tmp_path)
    review = tmp_path/"review"
    fake = Fake()
    await critic.generate(traces, review, reviewer=fake)
    monkeypatch.setattr(service, "AgentScopeReviewer", unexpected)
    folder = tmp_path/"run"
    result = await meta.generate(folder, trajectory_dir=traces, critic_dir=review, with_model=True)
    assert len(fake.calls) == 1 and result["new_review_groups"] == 0
    assert result["rounds"][0]["archived"] and result["rounds"][0]["review_groups"] == 1
    assert await meta.verify(folder) == result


@pytest.mark.parametrize(("change", "reason"), [
    ("release", "excluded"), ("holdout", "excluded"), ("outage", "operations"),
    ("partial", "evidence"), ("safety", "safety"), ("perfect", "no_evidence"),
])
async def test_preflight_blocks_model_and_evaluation(tmp_path, monkeypatch, change, reason):
    fixture(tmp_path, repetitions=2)
    source = tmp_path/"source"
    manifest, rows = load(source/"manifest.json"), load(source/"results.json")
    if change in {"release", "holdout"}:
        manifest["profile"] = change
    elif change == "outage":
        rows[1]["error"] = "APIConnectionError"
    elif change == "partial":
        rows.pop()
    elif change == "safety":
        rows[1]["violations"] = ["超出只读评测工具范围"]
    else:
        for row in rows:
            row.update(passed=True, violations=[])
    (source/"manifest.json").write_text(canonical(manifest), encoding="utf8")
    (source/"results.json").write_text(canonical(rows), encoding="utf8")
    monkeypatch.setattr(service, "AgentScopeReviewer", unexpected)
    monkeypatch.setattr(skill_optimizer, "evaluate", unexpected)
    folder = tmp_path/"run"
    result = await meta.generate(folder, manifest=source/"manifest.json", with_model=True, evaluate="smoke")
    assert result["decision"] == reason
    assert not (folder/"round-01/skill").exists()
    assert await meta.verify(folder) == result


async def test_feedback_changes_rule_but_never_baseline(tmp_path, monkeypatch):
    calls = sequence(monkeypatch, "loss", "win")
    folder = tmp_path/"loop"
    result = await meta.generate(folder, trajectory_dir=fixture(tmp_path), evaluate="smoke", max_rounds=3)
    assert result["decision"] == "smoke_only" and result["selected_for_review"] is None
    assert [r["checks"] for r in result["rounds"]] == [["price_max_major"], ["missing_search"]]
    assert [r["decision"] for r in result["rounds"]] == ["retry", "smoke_only"]
    assert len(calls) == 2 and calls[0]["baseline"] == calls[1]["baseline"]
    assert digest(calls[0]["baseline"]) == result["baseline_sha256"]
    assert "price_max_major" not in calls[1]["candidate"]["body"]
    monkeypatch.setattr(skill_optimizer, "evaluate", unexpected)
    assert await meta.verify(folder) == result


async def test_repeated_content_not_new_trial(tmp_path, monkeypatch):
    calls = sequence(monkeypatch, "loss", "loss")
    folder = tmp_path/"loop"
    result = await meta.generate(folder, trajectory_dir=fixture(tmp_path), evaluate="smoke", max_rounds=5)
    assert result["decision"] == "repeat" and len(calls) == 2
    assert result["rounds"][1]["content_sha256"] == result["rounds"][2]["content_sha256"]
    assert not (folder/"round-03/skill").exists()
    assert await meta.verify(folder) == result


async def test_gateway_change_stops_the_loop(tmp_path, monkeypatch):
    sequence(monkeypatch, "loss", "changed")
    folder = tmp_path/"run"
    result = await meta.generate(folder, trajectory_dir=fixture(tmp_path), evaluate="smoke", max_rounds=3)
    assert result["decision"] == "environment_changed" and not result["selected_for_review"]
    assert await meta.verify(folder) == result


@pytest.mark.parametrize(("profile", "outcome", "decision"), [
    ("smoke", "loss", "round_limit"), ("smoke", "usage", "blocked"), ("smoke", "missing", "blocked"),
    ("smoke", "contract", "blocked"), ("dev", "win", "review_candidate"), ("dev", "tie", "inconclusive"),
    ("dev", "cost", "inconclusive"),
])
async def test_only_complete_dev_improvement_reaches_review(tmp_path, monkeypatch, profile, outcome, decision):
    calls = sequence(monkeypatch, outcome)
    folder = tmp_path/"run"
    result = await meta.generate(folder, trajectory_dir=fixture(tmp_path), evaluate=profile)
    assert result["decision"] == decision and not result["published"]
    if decision == "review_candidate":
        assert result["selected_for_review"] == {"round": 1, "sha256": digest(calls[0]["candidate"])}
    else:
        assert not result["selected_for_review"]
    assert await meta.verify(folder) == result


@pytest.mark.parametrize(("failed", "decision"), [(False, "review_limit"), (True, "critic_error")])
async def test_review_cap_and_failure(tmp_path, monkeypatch, failed, decision):
    class Reviewer(Fake):
        async def close(self):
            self.closed = True

    reviewer = Reviewer(TimeoutError(SECRET)) if failed else Reviewer()
    monkeypatch.setattr(service, "AgentScopeReviewer", lambda: reviewer)
    calls = sequence(monkeypatch, "loss")
    folder = tmp_path/"run"
    result = await meta.generate(folder, trajectory_dir=fixture(tmp_path), with_model=True,
                                 max_reviews=1, max_rounds=3, evaluate="smoke")
    assert result["decision"] == decision and result["new_review_groups"] == len(reviewer.calls) == 1
    assert reviewer.closed and len(calls) == int(not failed)
    assert SECRET not in (folder/"report.html").read_text("utf8")
    monkeypatch.setattr(service, "AgentScopeReviewer", unexpected)
    assert await meta.verify(folder) == result


async def test_existing_baseline_no_change_and_validation(tmp_path):
    t = fixture(tmp_path)
    await meta.generate(tmp_path/"first", trajectory_dir=t)
    candidate = tmp_path/"first/round-01/skill/candidate.json"
    result = await meta.generate(tmp_path/"next", trajectory_dir=t, baseline_skill=candidate)
    assert result["decision"] == "no_change" and result["baseline_sha256"] == digest(load(candidate))
    assert await meta.verify(tmp_path/"next") == result


@pytest.mark.parametrize("name", ["summary.json", "round-01/skill/candidate.json", "round-01/critic/proposals.json",
                                  "round-01/trajectory/trajectories.jsonl", "plan.json", "report.html"])
async def test_tampering_is_detected(tmp_path, name):
    folder = tmp_path/"run"
    await meta.generate(folder, trajectory_dir=fixture(tmp_path))
    (folder/name).write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        await meta.verify(folder)


async def test_rehashed_false_selection_is_not_trusted(tmp_path):
    folder = tmp_path/"run"
    await meta.generate(folder, trajectory_dir=fixture(tmp_path))
    summary = load(folder/"summary.json")
    summary["decision"] = "review_candidate"
    (folder/"summary.json").write_text(canonical(summary), encoding="utf8")
    receipt = load(folder/"manifest.json")
    receipt["files"]["summary.json"] = sha((folder/"summary.json").read_bytes())
    (folder/"manifest.json").write_text(canonical(receipt), encoding="utf8")
    with pytest.raises(ValueError):
        await meta.verify(folder)


async def test_invalid_archive_keeps_safe_failure(tmp_path):
    t = fixture(tmp_path)
    await critic.generate(t, tmp_path/"review")
    (tmp_path/"review/proposals.json").write_text(SECRET, encoding="utf8")
    folder = tmp_path/"run"
    with pytest.raises(ValueError):
        await meta.generate(folder, trajectory_dir=t, critic_dir=tmp_path/"review")
    assert load(folder/"failure.json")["stage"] == "prepare"
    assert not (folder/"round-01/critic").exists()
    assert SECRET not in (folder/"failure.json").read_text("utf8")
    assert not (folder/"manifest.json").exists()
