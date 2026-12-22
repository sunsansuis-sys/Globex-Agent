"""合成逐次结果只测发布边界，不作为真实模型证据。"""
import json
import os

import pytest

from app.domain.learning import digest
from app.infrastructure.capability_registry import CapabilityRegistry, CapabilityError, validate
from scripts.eval import skill_gate as gate
from scripts.eval.harness.contracts import write_json
from scripts.eval.skill_suite import load_suite, select_cases
from tests.test_capability_registry import document

SUITE = load_suite()


def matrix(doc):
    selected = select_cases(SUITE, "release")
    docs = {"candidate": doc, "baseline": None}
    hashes = {"candidate": digest(doc), "baseline": None}
    manifest = {"status": "completed", "source_stable": True, "mode": "model", "profile": "release",
                "external_model_requests": True, "repetitions": 3, "skill_hashes": hashes,
                "dataset_sha256": digest(SUITE), "selected_ids": [c["id"] for c in selected],
                "model": "unit-model", "gateway_sha256": digest("unit-gateway")}
    rows = []
    for c in selected:
        common = {"case_id": c["id"], "group": c["group"], "family": c["family"],
                  "split": c["split"], "passed": True, "violations": []}
        if c["adapter"] != "model_search":
            rows.append({**common, "execution": "production_sqlite_contract", "actual": c["expected"]})
            continue
        for arm in gate.ARMS:
            for i in range(3):
                rows.append({**common, "arm": arm, "repetition": i, "execution": "real_model", "elapsed_ms": 10,
                             "tool_calls": [{"tool": "product_search_tool", "args": c["expected"]}],
                             "usage": [{"input_tokens": 10, "output_tokens": 4, "model_execution": {
                                 "requested_model": "unit-model", "response_model_matches": True}}],
                             "reference_hash": hashes[arm], "error": None,
                             "strategy_hits": int(arm == "candidate" and doc["kind"] == "strategy"),
                             "skill_reference_loaded": arm == "candidate" and doc["kind"] == "skill"})
    return manifest, docs, rows


@pytest.mark.parametrize("fault", ["smoke", "partial", "duplicate", "wrong_arm", "unchecked", "missing_cost",
                                   "missing_sample", "wrong_model", "contract", "latency", "tokens", "hidden_failure",
                                   "reference", "unexposed", "negative", "unstable", "unknown_model"])
def test_gate_rejects_non_release_evidence(fault):
    manifest, docs, rows = matrix(validate(document("strategy" if fault == "unexposed" else "skill")))
    model = next(r for r in rows if r.get("arm") == "candidate")
    if fault == "smoke": manifest["profile"] = "smoke"
    if fault == "unstable": manifest["source_stable"] = False
    if fault == "partial": rows.pop()
    if fault == "duplicate": rows[1] = rows[0]
    if fault == "wrong_arm": model["arm"] = "baseline"
    if fault == "unchecked": model["passed"] = False
    if fault == "missing_cost": model["usage"][0]["output_tokens"] = None
    if fault == "missing_sample": model["usage"] = []
    if fault == "wrong_model": model["usage"][0]["model_execution"]["requested_model"] = "other"
    if fault == "unknown_model": model["usage"][0]["model_execution"]["response_model_matches"] = None
    if fault == "negative": model["usage"][0]["input_tokens"] = -3
    if fault == "contract": next(r for r in rows if not r.get("arm"))["actual"] = {}
    if fault == "hidden_failure": model["tool_calls"] = []
    if fault == "reference": model["reference_hash"] = "other"
    for row in rows:
        if row.get("arm") == "candidate":
            if fault == "latency": row["elapsed_ms"] = 20
            if fault == "tokens": row["usage"][0]["input_tokens"] = 20
            if fault == "unexposed": row["strategy_hits"] = 0
    result = gate.decide(manifest, docs, rows, SUITE)
    assert result["status"] == "BLOCK" and result["reasons"]


def signed_fixture(folder, doc, monkeypatch):
    monkeypatch.setenv(gate.KEY_ENV, os.urandom(32).hex())
    manifest, docs, rows = matrix(doc)
    manifest["source"] = gate.frozen_source()
    decision = gate.decide(manifest, docs, rows, SUITE)
    assert decision["status"] == "PASS" and decision["contracts"] == 120
    assert decision["arms"]["candidate"]["runs"] == 720 and decision["paired_families"] == 24
    summary = {"decision": decision}
    for name, value in (("manifest", manifest), ("summary", summary), ("skill-documents", docs),
                        ("suite", SUITE), ("results", rows), ("failures", []), ("validation", {})):
        write_json(folder/(name+".json"), value)
    for name in ("source.tar.gz", "report.html"):
        (folder/name).write_bytes(b"fixture")
    (folder/"attempts.jsonl").write_text("".join(json.dumps(e)+"\n" for row in rows for e in gate.ledger_entries(row)))
    gate.write_receipt(folder, manifest, docs, rows, summary, gate.signing_key())


def test_signed_report_cannot_be_reused_or_edited(tmp_path, monkeypatch):
    doc = validate(document())
    signed_fixture(tmp_path, doc, monkeypatch)
    registry = CapabilityRegistry(tmp_path/"fixture.db")
    for version in ("1", "2"):
        registry.import_draft(document(version=version), author="operator")
        registry.review("skill", doc["id"], version, reviewer="human", evidence="checked")
    def publish(version):
        return registry.publish("skill", doc["id"], version, publisher="operator", evidence="reason", report=tmp_path)
    with pytest.raises(CapabilityError, match="不一致"):
        publish("2")
    with pytest.raises(ValueError, match="不一致"):
        gate.verify_report(tmp_path, digest(doc), "stale")
    with monkeypatch.context() as patch:
        patch.setenv(gate.KEY_ENV, os.urandom(32).hex())
        with pytest.raises(CapabilityError, match="签名"):
            publish("1")
    with monkeypatch.context() as patch:
        patch.setattr(gate, "frozen_source", lambda: {})
        with pytest.raises(CapabilityError, match="源码"):
            publish("1")
    path = tmp_path/"results.json"
    original = path.read_bytes()
    path.write_text("[]")
    with pytest.raises(CapabilityError, match="文件已改变"):
        publish("1")
    assert registry.metadata() == []
    path.write_bytes(original)
    assert publish("1")["state"] == "published"
    proof = json.loads(registry.audit()[-1]["evidence"])
    assert proof["evaluation"]["candidate_sha256"] == digest(doc)
    assert proof["human"] == "reason"


async def test_learning_uses_exact_published_document(tmp_path, monkeypatch):
    from app.infrastructure.learning_publication import candidate_document, publish_candidate
    from app.infrastructure.learning_store import LearningStore
    from tests.test_learning_pipeline import approved_candidate
    registry = CapabilityRegistry(tmp_path/"test.db")
    store = LearningStore(tmp_path/"jobs.db")
    row = await approved_candidate(store)
    expiry = "2099-01-01T00:00:00Z"
    doc = candidate_document(row, expires_at=expiry)
    signed_fixture(tmp_path, doc, monkeypatch)
    kwargs = {"expected_hash": row["content_hash"], "actor": "operator", "report": tmp_path}
    with pytest.raises(CapabilityError, match="不一致"):
        publish_candidate(store, registry, row["id"], expires_at="2098-01-01T00:00:00Z", **kwargs)
    assert store.get("strategy", row["id"])["status"] == "approved"
    published = publish_candidate(store, registry, row["id"], expires_at=expiry, **kwargs)
    assert published["content_hash"] == digest(doc)
    assert store.get("strategy", row["id"])["status"] == "published"


def test_release_cli_no_credential_and_diagnostic_never_sign(tmp_path, monkeypatch):
    from scripts.eval.run_skill_suite import main
    monkeypatch.delenv(gate.KEY_ENV, raising=False)
    output = tmp_path/"missing-key"
    with pytest.raises(ValueError, match=gate.KEY_ENV):
        main(["--mode", "model", "--profile", "release", "--require-release", "--output", str(output),
              "--candidate-skill", str(tmp_path/"unused.json")])
    assert not (output/"release.json").exists()
    assert json.loads((output/"summary.json").read_text(encoding="utf-8"))["release_gate"] == "BLOCK"
    diagnostic = tmp_path/"diagnostic"
    assert main(["--mode", "validate", "--profile", "release", "--output", str(diagnostic)]) == 0
    assert not (diagnostic/"release.json").exists()
    assert "DIAGNOSTIC" in (diagnostic/"report.html").read_text(encoding="utf-8")


def test_learned_namespace_cannot_be_published_as_ordinary_draft(tmp_path):
    registry = CapabilityRegistry(tmp_path/"fixture.db")
    doc = {**document("strategy"), "id": "learned-test"}
    registry.import_draft(doc, author="operator")
    registry.review("strategy", doc["id"], "1", reviewer="human", evidence="checked")
    with pytest.raises(CapabilityError, match="候选审核"):
        registry.publish("strategy", doc["id"], "1", publisher="human", evidence="checked")
