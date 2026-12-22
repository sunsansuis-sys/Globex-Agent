"""使用合成配对与 AgentScope 上游替身验证反思合同。"""
import json
from hashlib import sha256

import pytest

from app.application.critic import CriticAgent
from app.domain.critic import PLANS
from app.infrastructure.critic_reviewer import AgentScopeReviewer
from scripts import critic, trajectory

SECRET = "sensitive-input-</script>"
VERDICT = dict(decision="investigate", focus="after", failure_row=2, control_row=1, reason="paired_difference")


def fixture(directory, repetitions=1):
    raw = directory / "source"
    raw.mkdir()
    meta = dict(mode="model", profile="dev", status="completed", repetitions=repetitions, selected_ids=["example"])
    case = dict(id="example", group="revision", split="dev", adapter="model_search", expected={"price_max_major": 12})
    rows = [dict(case_id="example", arm=arm, repetition=i, execution="real_model", passed=arm == "baseline",
                 tool_calls=[dict(tool="product_search_tool", args={"query": SECRET})],
                 violations=[] if arm == "baseline" else ["price_max_major 未保持本轮要求"])
            for i in range(repetitions) for arm in ("baseline", "candidate")]
    for key, data in {"manifest": meta, "suite": {"schema_version": "skill-eval-v2", "cases": [case]},
                      "results": rows}.items():
        (raw / (key + ".json")).write_text(json.dumps(data), encoding="utf8")
    output = directory / "trajectory"
    trajectory.generate(output, manifest=raw / "manifest.json")
    return output


class Fake:
    def __init__(self, response=VERDICT):
        self.calls = []
        self.response = response

    async def review(self, packet):
        self.calls.append(packet)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


async def test_end_to_end_rules_and_provenance(tmp_path):
    directory = fixture(tmp_path, 2)
    out = tmp_path / "report"
    result = await critic.generate(directory, out)
    assert result["routes"] == {"control": 2, "proposal": 2}
    assert not result["learning_allowed"] and result["review_calls"] == 0
    plan, = json.loads((out / "proposals.json").read_bytes())
    assert plan["pairs"] == [[2, 1], [4, 3]] and plan["distinct_cases"] == 1
    assert plan["checks"] == ["price_max_major"] and set(plan["tests"]) == {"positive", "negative"}
    assert not plan["validated"] and not plan["learning_allowed"]
    assert all(SECRET not in f.read_text("utf8") for f in out.iterdir())
    receipt = json.loads((out / "manifest.json").read_bytes())
    assert receipt["trajectory_manifest_sha256"] == sha256((directory / "manifest.json").read_bytes()).hexdigest()
    for name, digest in receipt["outputs"].items():
        assert sha256((out / name).read_bytes()).hexdigest() == digest
    with pytest.raises(FileExistsError):
        await critic.generate(directory, out)


@pytest.mark.parametrize("name", ["trajectories.jsonl", "summary.json", "report.html", "failures.json"])
async def test_modified_bundle_rejected_before_model(tmp_path, name):
    directory = fixture(tmp_path)
    (directory / name).write_text("{}", encoding="utf8")
    fake = Fake()
    with pytest.raises(ValueError):
        await critic.generate(directory, tmp_path / "out", reviewer=fake)
    assert not fake.calls and not (tmp_path / "out").exists()


@pytest.mark.parametrize("problem", [
    "holdout", "mixed_split", "release", "unknown", "partial", "interrupted", "unverified", "pending",
    "stopped", "incomplete", "same_failure", "other_repeat", "different_task", "runtime", "constraint_mismatch",
    "safety", "connection", "execution", "tool", "mixed_signals", "unrecognized_code",
])
async def test_do_not_send_ineligible_pairs(tmp_path, problem):
    summary, rows, _ = critic.load_bundle(fixture(tmp_path))
    base, candidate = rows
    if problem in {"holdout", "unknown"}:
        candidate["split"] = problem
    elif problem == "mixed_split":
        base["split"] = "holdout"
    elif problem == "release":
        summary["profile"] = "release"
    elif problem == "partial":
        summary["missing_runs"] = 1
    elif problem == "interrupted":
        summary["source_status"] = problem
    elif problem in {"unverified", "pending", "stopped", "incomplete"}:
        candidate["outcome"] = problem
    elif problem == "same_failure":
        base["outcome"] = "failed"
    elif problem == "other_repeat":
        base["repetition"] = 1
    elif problem == "different_task":
        base["task"] = "conflict"
    elif problem == "runtime":
        summary["source"] = "ag_ui"
    elif problem == "constraint_mismatch":
        base["constraints"] = []
    elif problem == "unrecognized_code":
        candidate["signals"][0]["code"] = SECRET
    else:
        category = "facts" if problem == "mixed_signals" else problem
        candidate["signals"].insert(0, dict(category=category, code="unknown", seq=None))
        candidate["primary"] = category
    fake = Fake()
    result = await CriticAgent(fake).review(summary, rows)
    assert not fake.calls and not result["proposals"]
    if problem in {"holdout", "mixed_split", "release"}:
        assert result["summary"]["routes"] == {"excluded": 2}
        assert "price_max_major" not in json.dumps(result)
    if problem == "connection":
        assert result["reviews"][1]["route"] == "operations"
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize("response", [
    dict(VERDICT, failure_row=1), dict(VERDICT, control_row=4), dict(VERDICT, focus="uncertain"),
    dict(VERDICT, reason="insufficient_evidence"), dict(VERDICT, control_row=True), dict(VERDICT, publish=SECRET),
    RuntimeError(SECRET), TimeoutError(SECRET), {"text": SECRET},
])
async def test_invalid_review_fails_closed(tmp_path, response):
    summary, rows, _ = critic.load_bundle(fixture(tmp_path))
    result = await CriticAgent(Fake(response)).review(summary, rows)
    assert result["summary"]["incomplete"] and result["reviews"][1]["route"] == "model_error"
    assert result["proposals"] == [] and SECRET not in json.dumps(result)


async def test_abstain_and_no_leak(tmp_path):
    summary, rows, _ = critic.load_bundle(fixture(tmp_path))
    rows[1]["steps"].append(dict(kind="dispatch", agent=SECRET))
    fake = Fake(dict(VERDICT, decision="abstain", focus="uncertain", reason="conflicting_evidence"))
    result = await CriticAgent(fake).review(summary, rows)
    assert not result["proposals"] and result["reviews"][1]["route"] == "abstained"
    assert SECRET not in json.dumps(fake.calls) and rows[1]["ref"] not in json.dumps(fake.calls)


async def test_validation_feedback_only_exposes_known_field_names(tmp_path):
    summary, rows, _ = critic.load_bundle(fixture(tmp_path))
    invalid = {**VERDICT, "failure_row": "2", SECRET: SECRET}
    result = await CriticAgent(Fake(invalid)).review(summary, rows)
    assert result["attempts"][0]["issues"] == [
        {"field": "failure_row", "type": "int_type"}, {"field": "unknown", "type": "extra_forbidden"}]
    assert SECRET not in json.dumps(result)


async def test_bounded_model_review(tmp_path):
    summary, rows, _ = critic.load_bundle(fixture(tmp_path, 9))
    result = await CriticAgent(Fake(), max_reviews=1).review(summary, rows)
    assert result["summary"]["routes"] == {"control": 9, "proposal": 8, "limit": 1}
    assert result["summary"]["incomplete"] and len(result["attempts"]) == 1
    assert len(result["proposals"][0]["pairs"]) == 8


async def test_real_agentscope_with_local_response(tmp_path):
    from agentscope.credential import OpenAICredential
    from agentscope.message import TextBlock
    from agentscope.model import ChatResponse
    from app.infrastructure.context_usage import context_call_kind, context_usage_sink
    from app.infrastructure.llm import ThrottledChatModel
    from app.infrastructure.throttle import GatewayThrottle

    class LocalModel(ThrottledChatModel):
        calls = 0

        async def _invoke_upstream(self, messages, tools, tool_choice, **kwargs):
            self.calls += 1
            assert not tools and SECRET not in str(messages)
            return ChatResponse(content=[TextBlock(text=json.dumps(VERDICT))], is_last=True)

    model = LocalModel(credential=OpenAICredential(api_key="test", base_url="http://test/v1"),
                       model="test", throttle=GatewayThrottle(1, 0), stream=False, max_transient_retries=0)
    reviewer = AgentScopeReviewer(model)
    previous = context_call_kind.get(), context_usage_sink.get()
    summary, rows, _ = critic.load_bundle(fixture(tmp_path))
    try:
        result = await CriticAgent(reviewer).review(summary, rows)
        assert model.calls == 1 and not result["summary"]["incomplete"], result["attempts"]
        assert result["proposals"][0]["inspect"][0] == PLANS["constraint"][2]
        assert (context_call_kind.get(), context_usage_sink.get()) == previous
    finally:
        await reviewer.close()
