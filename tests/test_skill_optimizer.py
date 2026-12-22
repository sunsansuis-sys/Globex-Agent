"""Skill 优化器的合成合同。模型结果替身只验证比较程序，不提供效果证据。"""
import json

import pytest

from app.application.skill_optimizer import compare, distill
from app.domain.learning import canonical, digest
from app.domain.skill_optimization import RULES, SEARCH, build_documents, extract_rules
from app.infrastructure.capability_registry import CapabilityError, CapabilityRegistry
from app.infrastructure.trajectory_sources import digest as file_digest
from scripts import critic, skill_optimizer, trajectory
from scripts.eval.skill_gate import ARMS, ledger_entries
from scripts.eval.skill_suite import load_suite, select_cases
from tests.test_critic import Fake, SECRET, VERDICT, fixture


async def inputs(tmp_path, reviewer=None):
    source = fixture(tmp_path, 2)
    folder = tmp_path/"critic"
    await critic.generate(source, folder, reviewer=reviewer)
    return dict(critic=folder, trajectory=source)


@pytest.mark.parametrize("with_model", [False, True])
async def test_offline_draft_is_reproducible_and_unpublished(tmp_path, with_model):
    fake = Fake() if with_model else None
    args = await inputs(tmp_path, fake)
    out = tmp_path/"result"
    first = await skill_optimizer.generate(**args, output=out)
    second = await skill_optimizer.generate(**args, output=tmp_path/"again")
    assert first == second and len(first["changes"]) == 1
    assert first["lifecycle"]["baseline_restored"] and first["assessment"]["decision"] == "not_run"
    assert first["published"] is False and first["learning_allowed"] is False
    assert first["critic_mode"] == ("model" if with_model else "rules")
    if fake:
        assert len(fake.calls) == 1
    assert not any(SECRET in f.read_text("utf8") for f in out.iterdir())
    assert skill_optimizer.verify(out)["status"] == "draft"
    doc = json.loads((out/"candidate.json").read_bytes())
    assert doc["allowed_tools"] == [SEARCH] and "price_max_major" in doc["body"]
    assert "12" not in doc["body"] and "例外处理" in doc["body"]
    registry = CapabilityRegistry(tmp_path/"test.db")
    registry.import_draft(doc, author="test")
    assert registry.metadata() == []
    registry.review("skill", doc["id"], doc["version"], reviewer="test", evidence="合成验证")
    with pytest.raises(CapabilityError):
        registry.publish("skill", doc["id"], doc["version"], publisher="test", evidence="未签名", report=out)
    with pytest.raises(ValueError):
        await skill_optimizer.generate(**args, output=out)
    again = await skill_optimizer.generate(**args, output=tmp_path/"no-op", baseline_skill=out/"candidate.json")
    assert again["status"] == "no_change" and not (tmp_path/"no-op"/"candidate.json").exists()


@pytest.mark.parametrize("reason", ["holdout", "connection", "no_control_tool", "abstained"])
async def test_ineligible_rows_produce_no_skill(tmp_path, reason):
    original = fixture(tmp_path)
    source = tmp_path/"source"
    if reason == "holdout":
        suite = json.loads((source/"suite.json").read_bytes())
        suite["cases"][0]["split"] = "holdout"
        (source/"suite.json").write_text(canonical(suite), encoding="utf8")
    rows = json.loads((source/"results.json").read_bytes())
    if reason == "connection":
        rows[1]["error"] = "APIConnectionError"
    if reason == "no_control_tool":
        rows[0]["tool_calls"] = []
    (source/"results.json").write_text(canonical(rows), encoding="utf8")
    new = original.parent/"new"
    trajectory.generate(new, manifest=source/"manifest.json")
    fake = Fake(dict(VERDICT, decision="abstain", focus="uncertain", reason="insufficient_evidence"))
    await critic.generate(new, tmp_path/"crit", reviewer=fake if reason == "abstained" else None)
    result = await skill_optimizer.generate(critic=tmp_path/"crit", trajectory=new, output=tmp_path/"out")
    assert result["status"] == "no_evidence" and not result["documents"]


@pytest.mark.parametrize("problem", ["trajectory", "manifest", "changed_proposal", "forged_hash", "model_failure"])
async def test_reject_corrupt_critic_and_incomplete_reviews(tmp_path, problem):
    args = await inputs(tmp_path, Fake(TimeoutError()) if problem == "model_failure" else None)
    folder = args["critic"]
    if problem == "trajectory":
        (args["trajectory"]/"trajectories.jsonl").write_bytes(b"")
    elif problem == "manifest":
        (folder/"manifest.json").write_bytes((args["trajectory"]/"manifest.json").read_bytes())
    elif problem in {"changed_proposal", "forged_hash"}:
        path = folder/"proposals.json"
        items = json.loads(path.read_bytes())
        items[0]["hypothesis"] = SECRET
        path.write_text(canonical(items), encoding="utf8")
        if problem == "forged_hash":
            receipt = json.loads((folder/"manifest.json").read_bytes())
            receipt["outputs"][path.name] = file_digest(path.read_bytes())
            (folder/"manifest.json").write_text(canonical(receipt), encoding="utf8")
    with pytest.raises(ValueError):
        await distill(**args)


async def test_tampered_candidate_cannot_verify(tmp_path):
    args = await inputs(tmp_path)
    out = tmp_path/"out"
    await skill_optimizer.generate(**args, output=out)
    (out/"candidate.json").write_bytes((out/"baseline.json").read_bytes())
    with pytest.raises(ValueError):
        skill_optimizer.verify(out)


def test_retrieval_requires_search_difference_and_supported_source():
    proposal = {"task": "revision", "category": "retrieval", "id": "r",
                "checks": ["missing_search"], "pairs": [[2, 1]]}
    called = {"steps": [{"kind": "tool", "tool": SEARCH}]}
    rows = [called, {"steps": []}]
    assert extract_rules([proposal], rows, "skill")[0]["missing_search"]
    assert extract_rules([proposal], rows, "harness") == ({}, ["r"])
    assert extract_rules([proposal], [called, called], "skill") == ({}, ["r"])


def test_extension_preserves_existing_skill_and_scope():
    base = build_documents({"missing_search": []}, "a"*64)[0]["candidate"]
    base.update(scope="shopping:travel", id="trusted")
    docs, additions = build_documents({"missing_search": [], "sku_id": []}, "b"*64, base)
    assert len(additions) == 1 and "sku_id" in additions[0]
    candidate = docs["candidate"]
    assert candidate["body"].startswith(base["body"]) and base["version"] != candidate["version"]
    assert (candidate["scope"], candidate["id"]) == ("shopping:travel", "trusted")
    assert candidate["evidence"][0] == base["evidence"][0]


@pytest.mark.parametrize("patch", [
    {"allowed_tools": []}, {"allowed_tools": ["create_order_tool"]}, {"allowed_tools": [SEARCH, "query_order_tool"]},
    {"expires_at": "2020-01-01T00:00:00Z"}, {"body": "a"*12000}, {"kind": "strategy"},
])
def test_no_tool_expansion_or_silent_truncation(patch):
    base = build_documents({"missing_search": []}, "a"*64)[0]["baseline"]
    with pytest.raises(ValueError):
        build_documents({"price_max_major": []}, "b"*64, {**base, **patch})


def matrix(folder, docs, profile, mutation):
    suite = load_suite()
    selected = select_cases(suite, profile)
    hashes = {k: digest(v) for k, v in docs.items()}
    repeats = 1 if profile == "smoke" else suite["repetitions"]
    meta = dict(mode="model", profile=profile, repetitions=repeats, status="completed", source_stable=True,
                model="unit", external_model_requests=True, selected_ids=[c["id"] for c in selected],
                skill_hashes=hashes, dataset_sha256=digest(suite))
    rows, ledger = [], []
    for c in selected:
        fields = dict(case_id=c["id"], family=c["family"], group=c["group"], split=c["split"],
                      passed=True, violations=[])
        if c["adapter"] != "model_search":
            rows.append(dict(fields, execution="production_sqlite_contract", actual=c["expected"]))
            continue
        for n in range(repeats):
            for a in ARMS:
                usage = dict(input_tokens=10, output_tokens=2,
                             model_execution=dict(requested_model="unit", response_model_matches=True))
                row = dict(fields, execution="real_model", arm=a, repetition=n, usage=[usage], error=None,
                           elapsed_ms=12, reference_hash=hashes[a], skill_reference_loaded=True, strategy_hits=0,
                           tool_calls=[dict(tool=SEARCH, args=c["expected"])])
                rows.append(row)
    models = [r for r in rows if "arm" in r]
    if mutation in {"win", "loss", "cost"}:
        models[int(mutation == "loss")].update(tool_calls=[], passed=False, violations=["未实际执行检索"])
        if mutation == "cost":
            models[1]["usage"][0]["output_tokens"] += 1
    elif mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows.append(models[0])
    elif mutation == "identity":
        models[0]["reference_hash"] = "x"
    elif mutation == "usage":
        models[0]["usage"][0]["input_tokens"] = None
    elif mutation == "fake_pass":
        models[0]["tool_calls"] = []
    elif mutation == "contract":
        next(r for r in rows if "arm" not in r)["actual"] = {}
    elif mutation == "model":
        models[0]["usage"][0]["model_execution"]["response_model_matches"] = False
    for row in models:
        ledger.extend(ledger_entries(row))
    if mutation == "ledger":
        ledger.pop()
    for name, obj in {"manifest": meta, "results": rows, "suite": suite, "skill-documents": docs}.items():
        (folder/(name+".json")).write_text(canonical(obj), encoding="utf8")
    (folder/"attempts.jsonl").write_text("".join(canonical(v)+"\n" for v in ledger), encoding="utf8")


@pytest.mark.parametrize(("problem", "profile", "decision"), [
    ("win", "smoke", "smoke_only"), ("loss", "smoke", "regression"), ("win", "dev", "review_candidate"),
    ("cost", "dev", "inconclusive"), ("tie", "dev", "inconclusive"), ("usage", "smoke", "blocked"),
    ("model", "smoke", "blocked"), ("contract", "smoke", "blocked"),
])
def test_pair_selection(tmp_path, problem, profile, decision):
    docs, _ = build_documents(RULES, "d"*64)
    matrix(tmp_path, docs, profile, problem)
    result = compare(tmp_path, docs, profile)
    assert result["decision"] == decision
    if problem == "usage":
        assert result["metrics"]["baseline"]["tokens"] is None


@pytest.mark.parametrize("problem", ["ledger", "identity", "duplicate", "missing", "fake_pass"])
def test_partial_or_unbound_evaluation_fails(tmp_path, problem):
    docs, _ = build_documents(RULES, "d"*64)
    matrix(tmp_path, docs, "smoke", problem)
    with pytest.raises(ValueError):
        compare(tmp_path, docs, "smoke")


async def test_evaluation_error_retains_draft_and_blocks(tmp_path, monkeypatch):
    async def fail(*args):
        raise TimeoutError(SECRET)
    monkeypatch.setattr(skill_optimizer, "evaluate", fail)
    out = tmp_path/"out"
    result = await skill_optimizer.generate(**await inputs(tmp_path), output=out, evaluate_profile="smoke")
    assert result["assessment"]["decision"] == "blocked" and (out/"candidate.json").exists()
    assert SECRET not in (out/"report.html").read_text("utf8")
