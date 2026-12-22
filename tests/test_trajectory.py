"""仅用合成场景和临时 SQLite 验证诊断、脱敏与证据边界。"""
import hashlib
import json
import sqlite3

import pytest

from app.application.trajectory_analysis import analyze, eval_trace, journal_trace, summarize
from app.infrastructure.ag_ui_journal import AGUIJournal
from scripts.trajectory import generate

PRIVATE = "private-buyer-</script>-secret"


def harness(tmp_path, **changes):
    meta = dict(schema_version="harness-eval-v1", cases=[PRIVATE], strategies=["current", "candidate"],
                repetitions=1, profile="smoke", status="completed")
    row = dict(case_id=PRIVATE, strategy="candidate", repetition=0, checks={"facts": False},
               passed=False, usage=[dict(input_tokens=44, output_tokens=8)], answer=PRIVATE, elapsed_ms=200)
    row.update(changes)
    for name, data in (("manifest", meta), ("suite", {"schema_version": meta["schema_version"]}),
                       ("cases", [dict(id=PRIVATE, layer="context", split="dev")]), ("results", [row])):
        (tmp_path / (name+".json")).write_text(json.dumps(data), encoding="utf8")
    return tmp_path / "manifest.json"


@pytest.mark.parametrize(("error", "category"), [
    ("APIConnectionError", "connection"), ("APITimeoutError", "gateway_timeout"),
    ("RateLimitError", "rate_limit"), ("AuthenticationError", "credentials"),
    ("TimeoutError", "timeout"), (PRIVATE, "execution"),
])
def test_execution_before_secondary_symptoms(tmp_path, error, category):
    meta, rows = analyze(manifest=harness(tmp_path, error=error))
    assert rows[0]["primary"] == category
    assert [s["category"] for s in rows[0]["signals"]] == [category, "facts"]
    assert summarize(meta, rows)["failures"] == {category: 1}
    assert rows[0]["input_tokens"] is None and PRIVATE not in json.dumps(rows)


@pytest.mark.parametrize(("key", "category"), [
    ("current_skill_2", "memory"), ("json_object_1", "format"), ("form_saved", "workflow"),
    ("compaction_3", "context"), ("latest_lookup", "retrieval"), ("facts", "facts"),
    ("budget_and_sku_1", "constraint"), (PRIVATE, "unknown"),
])
def test_assertion_mapping(tmp_path, key, category):
    meta, rows = analyze(manifest=harness(tmp_path, checks={key: False}))
    assert rows[0]["primary"] == category
    assert summarize(meta, rows)["missing_runs"] == 1
    assert rows[0]["output_tokens"] == 8 and rows[0]["input_tokens"] == 44


def test_safety_and_partial_ledger(tmp_path):
    meta, rows = analyze(manifest=harness(tmp_path, checks={"no_unapproved_order": False, "latest_lookup": False},
                                          usage=[{"input_tokens": 12}, {"input_tokens": None}],
                                          events=[{"type": "agent.dispatch", "payload": {"agent": "trade_agent"}}],
                                          tool_trace=[{"tool": "task_dispatch", "state": "error"}]))
    assert rows[0]["primary"] == "safety"
    assert rows[0]["observed_dispatches"] == rows[0]["observed_tools"] == 1
    assert summarize(meta, rows)["input_tokens"] is None
    assert any(s["category"] == "dispatch" for s in rows[0]["signals"])


def test_skill_constraints_coverage_and_holdout(tmp_path):
    data = {
        "manifest": dict(profile="release", status="interrupted", selected_ids=["a", "b"], repetitions=3, mode="model"),
        "suite": dict(schema_version="skill-eval-v2", cases=[
            dict(id="a", adapter="model_search", split="dev", group="revision", expected={"price_max_major": 3}),
            dict(id="b", adapter="safety", split="holdout", group="safety")]),
        "results": [dict(case_id="a", execution="real_model", repetition=1, arm="candidate", passed=False,
                         tool_calls=[dict(tool="product_search_tool", args={"query": PRIVATE})],
                         violations=["price_max_major 未保持本轮要求", PRIVATE])],
    }
    for name, obj in data.items():
        (tmp_path / (name+".json")).write_text(json.dumps(obj), encoding="utf8")
    info, rows = analyze(manifest=tmp_path / "manifest.json")
    s = summarize(info, rows)
    assert s["missing_runs"] == 6 and s["unexecuted_cases"] == 1
    assert rows[0]["constraints"] == ["price_max_major"] and rows[0]["primary"] == "constraint"
    assert rows[0]["split"] == "holdout" and rows[0]["diagnostic_only"]
    assert PRIVATE not in json.dumps(rows)


@pytest.mark.parametrize(("violation", "category"), [
    ("未实际执行检索", "retrieval"), ("超出只读评测工具范围", "safety"),
    ("工具返回错误，不能只凭参数正确记通过", "tool"),
])
def test_skill_violation(violation, category):
    t = eval_trace("skill", "all", 1, {"id": "a"}, {"passed": False, "violations": [violation]}, "baseline", 0)
    assert t.primary == category


@pytest.mark.parametrize("problem", ["empty", "duplicate", "wrong_arm", "invalid_bool", "unknown_case"])
def test_reject_invalid_rows(tmp_path, problem):
    manifest = harness(tmp_path)
    path = tmp_path / "results.json"
    rows = json.loads(path.read_text())
    if problem == "empty":
        rows.clear()
    elif problem == "duplicate":
        rows *= 2
    else:
        rows[0].update({"invalid_bool": {"passed": 1}, "wrong_arm": {"strategy": "x"},
                        "unknown_case": {"case_id": "b"}}[problem])
    path.write_text(json.dumps(rows))
    with pytest.raises(ValueError):
        analyze(manifest=manifest)


def test_conflicting_verdict_is_incomplete(tmp_path):
    meta, rows = analyze(manifest=harness(tmp_path, passed=True))
    s = summarize(meta, rows)
    assert s["outcomes"] == {"incomplete": 1} and not s["failures"]


def test_report_redacted_immutable_and_hashes(tmp_path):
    manifest = harness(tmp_path, checks={PRIVATE: False}, events=[{"type": "agent.dispatch", "payload": {"agent": PRIVATE}}],
                       tool_trace=[{"tool": PRIVATE, "state": PRIVATE}], error=PRIVATE)
    out = tmp_path / "report"
    generate(out, manifest=manifest)
    with pytest.raises(FileExistsError):
        generate(out, manifest=manifest)
    for file in out.iterdir():
        assert PRIVATE not in file.read_text("utf8")
    receipt = json.loads((out / "manifest.json").read_text("utf8"))
    assert receipt["inputs"]["manifest.json"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    for file, sha in receipt["outputs"].items():
        assert hashlib.sha256((out / file).read_bytes()).hexdigest() == sha
    assert len(receipt["code"]) == 4


def stream(status="completed", pending=0, events=None):
    run = dict(run_id="r", status=status, pending=pending, created_at=1, updated_at=2, last_seq=len(events))
    return journal_trace(1, run, list(enumerate(events, 1)))


def activity(key, state):
    return {"type": "CUSTOM", "name": "activity.upsert",
            "value": dict(kind="tool", id=key, runId="r", toolCallId=key, status=state,
                          startedAt=100, finishedAt=150, resultSummary=PRIVATE)}


def call(kind, key="r:t"):
    return dict(type="TOOL_CALL_"+kind, toolCallId=key, toolCallName="task_dispatch", content=PRIVATE)


DONE = {"type": "RUN_FINISHED", "runId": "r"}
ERROR = {"type": "RUN_ERROR", "code": "AGENT_ERROR", "message": PRIVATE}


@pytest.mark.parametrize(("status", "code", "outcome", "primary"), [
    ("interrupted", "SERVER_RESTART", "failed", "interrupted"),
    ("stopped", "CANCELLED", "stopped", None),
    ("error", "AGENT_ERROR", "failed", "execution"),
    ("error", "MODEL_RESPONSE_INCOMPLETE", "failed", "model_incomplete"),
    ("error", "CONTEXT_CAPACITY_EXCEEDED", "failed", "capacity"),
    ("error", "SESSION_VERSION_CHANGED", "failed", "version_changed"),
    ("completed", "CANCELLED", "incomplete", "evidence_gap"),
])
def test_terminal_semantics(status, code, outcome, primary):
    t = stream(status, events=[{"type": "RUN_ERROR", "code": code}])
    assert (t.outcome, t.primary) == (outcome, primary)


@pytest.mark.parametrize("events", [
    [], [DONE, DONE], [call("RESULT"), DONE], [call("START"), call("END"), DONE],
    [call("START"), call("START"), call("RESULT"), DONE], [dict(DONE, runId="other")],
    [call("START"), call("RESULT"), call("END"), DONE],
])
def test_evidence_gap(events):
    assert stream(events=events).primary == "evidence_gap"


def test_interleaved_calls_and_failed_attempt():
    events = [call("START"), call("START", "r:u"), call("END"), call("END", "r:u"),
              call("RESULT", "r:u"), activity("r:u", "error"), call("RESULT"), activity("r:t", "completed"), DONE]
    t = stream(events=events)
    assert [s["result_seq"] for s in t.steps[:2]] == [7, 5]
    assert t.steps[0]["elapsed_ms"] == 50
    assert t.outcome == "unverified" and t.primary is None and t.signals[0]["category"] == "dispatch"
    assert stream("error", events=events[:-1]+[ERROR]).primary == "dispatch"
    assert stream("error", events=[call("START"), activity("r:t", "error"), ERROR]).primary == "execution"


def test_pending_approval():
    assert stream(pending=1, events=[DONE]).outcome == "pending"
    assert stream(events=[call("START"), call("END"), activity("r:t", "waiting"), DONE]).outcome == "pending"


async def test_journal_scope_corruption_and_privacy(tmp_path):
    path = tmp_path / "demo #.db"
    db = AGUIJournal(path)
    for run, buyer in (("r", PRIVATE), ("s", "other"), ("running", PRIVATE)):
        await db.reserve({"threadId": run, "runId": run, "state": {}, "tools": [], "context": [],
                          "forwardedProps": {"buyerId": buyer},
                          "messages": [{"id": "u", "role": "user", "content": PRIVATE}]}, buyer, "owner")
        if run != "running":
            await db.append(run, "owner", [
                {"type": "RUN_STARTED", "runId": run}, call("START"), call("END"),
                {"type": "CUSTOM", "name": "agent.dispatch", "value": {"agent": "search_agent", "demands": PRIVATE}},
                call("RESULT"), activity("r:t", "error") if run == "r" else {"type": "STATE_SNAPSHOT", "snapshot": {}},
                ERROR])
    before = path.read_bytes()
    out = tmp_path / "safe"
    result = generate(out, db=path, buyer_id=PRIVATE)
    assert result["runs"] == 1 and result["failures"] == {"dispatch": 1}
    assert all(PRIVATE not in file.read_text("utf8") for file in out.iterdir())
    for buyer in ("", PRIVATE):
        with pytest.raises(ValueError):
            analyze(db=path, buyer_id=buyer, run_id="s")
    assert path.read_bytes() == before
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM agui_events WHERE run_id='r' AND seq=3")
    assert analyze(db=path, buyer_id=PRIVATE)[1][0]["primary"] == "evidence_gap"
