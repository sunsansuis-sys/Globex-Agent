"""回放验收契约。所有传输测试均使用内存替身，不访问真实网关。"""
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest

from app.application.harness.degradation_acceptance import acceptance, paired_stats
from app.application.harness.degradation_archive import latest, replay_files
from app.application.harness.degradation_learning import Study, digest, evaluate, train
from scripts.eval import degradation_replay as replay
from scripts.eval import degradation_transport as transport
from scripts.eval.degradation_cases import fixtures, cases, REPEATS, WORK

SETTINGS = SimpleNamespace(llm_model="stub", llm_base_url="https://replay.invalid/v1", llm_api_key="dummy")
USAGE = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20, "cost_usd": "0.000123"}


@pytest.fixture(scope="module")
def frames():
    import asyncio
    return asyncio.run(fixtures())


def test_dataset_separation(frames):
    assert len(frames) == 36 and REPEATS == 3
    train_ids, holdout_ids = [set(sku for f in frames if f["split"] == split for sku in f["ranked"])
                              for split in ("train", "holdout")]
    assert not train_ids & holdout_ids
    assert all(len(set(f["ranked"])) == 2 and all(x in f["partial"] for x in f["lines"]) for f in frames)
    assert all("到手价" in f["partial"] for f in frames if f["kind"] == "cross_border")
    assert replay.sequence(0, 0) != replay.sequence(0, 1)


@pytest.mark.parametrize("field,value", [
    ("cost_usd", None), ("cost_usd", "NaN"), ("cost_usd", "-1"), ("cost_usd", "0.0000001"),
    ("cost_usd", "Infinity"), ("total_tokens", 21), ("completion_tokens", True), ("prompt_tokens", 0)])
def test_invalid_usage_is_unknown(field, value):
    result = transport.billing({**USAGE, field:value})
    assert result["cost_microusd" if field == "cost_usd" else "input"] is None


def body():
    return dict(id="one", model="stub", usage=USAGE, choices=[dict(finish_reason="stop",
        message=dict(role="assistant", content='{"ranked":["first","second"]}'))])


@pytest.mark.parametrize("issue", ["model", "id", "tools", "function", "length", "multi", "role"])
def test_forbidden_response(issue):
    data = body()
    item = data["choices"][0]
    if issue in ("model", "id"):
        data[issue] = ""
    elif issue == "tools":
        item["message"]["tool_calls"] = [{"name":"order"}]
    elif issue == "function":
        item["message"]["function_call"] = {"name":"write"}
    elif issue == "multi":
        data["choices"].append(item)
    elif issue == "role":
        item["message"]["role"] = "user"
    else:
        item["finish_reason"] = issue
    with pytest.raises(ValueError):
        transport.measured(data, "stub", 10)


async def test_request_is_one_shot_no_tools():
    async def serve(request):
        assert request.url.path == "/v1/chat/completions"
        assert "tools" not in json.loads(request.content)
        return httpx.Response(200, json=body())
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        obs = await transport.request(client, SETTINGS, [])
    assert obs["cost_microusd"] == 123 and obs["input"] + obs["output"] == 20
    assert "first" not in str(obs) and "dummy" not in str(obs)


@pytest.mark.parametrize("url", ["http://test/v1", "https://user@test/v1", "https://test/v1?key=1"])
def test_invalid_gateway(url):
    with pytest.raises(ValueError):
        replay.identity(SimpleNamespace(llm_base_url=url, llm_model="stub"))


def test_price_order_and_duplicate_receipt(frames):
    f = frames[0]
    record = dict(transport.simulated(f, "compact", 0), response_id="0"*64)
    checked = set()
    result = replay.score(f, "compact", record, True, checked, 0, "a"*64)
    assert result["complete"]
    with pytest.raises(ValueError):
        replay.score(f, "compact", record, True, checked, 0, "a"*64)
    record["answer"] = digest({"ranked": list(reversed(f["ranked"]))})
    result = replay.score(f, "compact", record, True, set(), 0, "a"*64)
    assert not result["complete"] and not result["factual"] and result["quality"] == 0
    with pytest.raises(ValueError):
        replay.score(f, "partial", record, True, set(), 0, "a"*64)


async def test_offline_freeze_and_tamper(tmp_path, frames, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("离线模式不得初始化网络传输")
    monkeypatch.setattr(httpx, "AsyncClient", blocked)
    p = replay.plan_for(frames, None)
    out = tmp_path/"day"/"run"
    out.mkdir(parents=True)
    replay._save(out/"plan.json", p)
    original = replay.simulated
    def inspect(frame, arm, rep):
        assert (out/"training.json").exists() == (frame["split"] == "holdout")
        return original(frame, arm, rep)
    monkeypatch.setattr(replay, "simulated", inspect)
    summary = await replay.collect(out, p, None)
    # 复核阶段应从已冻结的证据开始，不能再要求训练文件不存在。
    monkeypatch.setattr(replay, "simulated", original)
    assert replay.audit(out, p) == summary and not summary["passed"] and not summary["published"]
    assert summary["pairs"] == len(frames)*REPEATS*len(WORK)
    assert all(g["blocked"] == ["offline_only"] and g["p"] == 1/128 for g in summary["groups"].values())
    assert latest(tmp_path)["acceptance"] == summary
    assert "snapshot" not in str(latest(tmp_path))
    with pytest.raises(ValueError):
        replay.audit(out, {**p, "source":"x"})
    ledger = out/"attempts.jsonl"
    lines = ledger.read_text().splitlines()
    assert len(lines) == summary["pairs"]*3
    ledger.write_text("\n".join([lines[1], lines[0], *lines[2:]])+"\n")
    assert latest(tmp_path) == {"invalid":True}
    # 即使重算文件摘要，也必须逐条复核快照、顺序和消耗。
    archive = out/"degradation.json"
    archive.write_text(json.dumps({**json.loads(archive.read_text()), "replay":replay_files(out)}))
    with pytest.raises(ValueError):
        replay.audit(out, p)


async def test_stop_on_missing_charge(tmp_path, frames, monkeypatch):
    p = replay.plan_for(frames, SETTINGS)
    async def missing(client, settings, messages):
        return dict(transport.simulated(frames[0], "normal", 0), response_id="a"*64, cost_microusd=None)
    monkeypatch.setattr(replay, "request", missing)
    with pytest.raises(ValueError):
        await replay.collect(tmp_path, p, SETTINGS)
    assert len((tmp_path/"attempts.jsonl").read_text().splitlines()) == 1
    assert "unknown_cost" in (tmp_path/"failures.jsonl").read_text()
    assert not (tmp_path/"degradation.json").exists()


async def test_request_limit_and_failure_report(tmp_path, frames, monkeypatch):
    from app.infrastructure import settings
    async def fixed():
        return frames
    async def broken(*args):
        raise httpx.ConnectError("不得写入日志的远端信息")
    monkeypatch.setattr(settings, "load_settings", lambda **kw: SETTINGS)
    monkeypatch.setattr(replay, "fixtures", fixed)
    monkeypatch.setattr(replay, "request", broken)
    args = SimpleNamespace(folder=tmp_path/"failed", mode="live", max_requests=1)
    with pytest.raises(ValueError):
        await replay.execute(args)
    assert not args.folder.exists()
    args.max_requests = 864
    with pytest.raises(httpx.ConnectError):
        await replay.execute(args)
    assert (args.folder/"aborted.json").exists() and (args.folder/"report.html").exists()
    assert not (args.folder/"degradation.json").exists()
    for name in ("attempts.jsonl", "failures.jsonl"):
        content = (args.folder/name).read_text(encoding="utf8")
        assert len(content.splitlines()) == 1 and "ConnectError" in content and "远端信息" not in content
    with pytest.raises(ValueError):
        await replay.execute(args)


def test_paired_statistics_and_acceptance(frames):
    # 在内存中测试准入正反例，不写入任何真实验收归档。
    env = replay.plan_for(frames, SETTINGS)["environment"]
    rows = []
    for frame, row, snapshot in cases(frames, env):
        for arm in replay.ARMS:
            raw = (transport.local_partial(frame, False) if arm == "partial" else
                   transport.simulated(frame, arm, row["repetition"]))
            row[arm] = replay.score(frame, arm, raw, False, set(), row["repetition"], snapshot)
        rows.append(row)
    study = Study(**env, rows=rows)
    report = evaluate(study, train(study))
    assert acceptance(study, report)["passed"]
    catalog = [r for r in study.rows if r.kind=="catalog" and r.split=="holdout"]
    pairs = report["groups"]["catalog"]["validation"]["pairs"]
    assert paired_stats(catalog, pairs)["families"] == 7
    with pytest.raises(ValueError):
        paired_stats(catalog, pairs[:-1])
    with pytest.raises(ValueError):
        paired_stats(catalog, pairs[::-1])
    changed = deepcopy(rows)
    for row in changed:
        if row["family"] == catalog[0].family:
            row["compact"]["tokens"] = row["normal"]["tokens"]
    study = Study(**env, rows=changed)
    check = acceptance(study, evaluate(study, train(study)))
    assert not check["passed"] and "insufficient_gain" in check["groups"]["catalog"]["blocked"]
    changed[0]["partial"]["cost_microusd"] = None
    study = Study(**env, rows=changed)
    assert "unknown_usage" in acceptance(study, evaluate(study, train(study)))["groups"]["catalog"]["blocked"]
