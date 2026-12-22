"""成本归因只重放本地证据，覆盖互斥分类、配对对账和分位点陷阱。"""
import asyncio
import json

import pytest

from app.application import cost_attribution as cost, rsi_experiment as exp
from app.infrastructure.rsi_store import RSIStore
from scripts import cost_attribution as command, meta_optimizer as meta, skill_optimizer
from tests.test_critic import fixture, SECRET
from tests.test_meta_optimizer import sequence, unexpected
from tests.test_rsi_experiment import fake, inputs


def sample(arm, *, elapsed=70, case="one", usages=((30, 4, 25),), calls=()):
    return dict(case_id=case, split="dev", group="negative", family="negative:test", arm=arm,
                repetition=0, execution="real_model", error=None, elapsed_ms=elapsed,
                usage=[dict(input_tokens=i,output_tokens=o,elapsed_ms=ms) for i,o,ms in usages],
                tool_calls=[dict(tool="product_search_tool", args=x) for x in calls])


def metrics(a=34,b=34,ap=70,bp=70,n=1):
    return {"baseline":{"tokens":a,"runs":n,"p95_ms":ap},"candidate":{"tokens":b,"runs":n,"p95_ms":bp}}


def test_additive_attribution_and_non_adjacent_repeat():
    args = {"category":SECRET,"top_k":5}
    changed = {**args,"top_k":9,"private-key":SECRET}
    rows = [sample("baseline",calls=[args]),
            sample("candidate",usages=((31,2,25),(50,3,10)),calls=[args,changed,dict(reversed(list(args.items())))]),
            {"execution":"production_sqlite_contract"}]
    result = cost.analyze(rows,metrics(b=86),details=True)
    d = result["totals"]["delta"]
    assert d["tokens"] == d["first_input"]+d["later_input"]+d["output"] == 52
    assert d["aligned_tokens"] == -1 and d["extra_request_tokens"] == 53
    assert d["searches"] == 2 and d["repeated"] == d["revised"] == 1
    assert result["totals"]["candidate"]["changes"] == {"other":1,"top_k":1}
    assert SECRET not in json.dumps(result) and "private-key" not in json.dumps(result)
    assert result["p95"]["candidate"]["residual_ms"] == 35
    assert result["same_p95_pair"]


def test_fewer_requests_and_mismatched_tail_owners():
    rows = [sample("baseline", elapsed=112,usages=((12,1,9),(11,5,12))),sample("candidate"),
            sample("baseline",case="two"),sample("candidate",case="two",elapsed=120,usages=((30,4,95),))]
    result = cost.analyze(rows, metrics(63,68,112,120,2))
    assert not result["same_p95_pair"]
    assert result["p95"]["baseline"]["model_ms"] == 21
    assert result["p95"]["candidate"]["case"] == "two"
    assert result["totals"]["delta"]["extra_request_tokens"] == -16
    assert result["totals"]["delta"]["aligned_tokens"] == 21
    assert "records" not in result


def test_rank_is_not_max_and_repeats_do_not_cross_executions():
    rows = [sample(a,elapsed=n+1,case=str(n),calls=[{"category":"same"}])
            for n in range(20) for a in cost.ARMS]
    result = cost.analyze(rows,metrics(680,680,19,19,20))
    assert result["p95"]["baseline"]["case"] == "18"
    assert result["totals"]["candidate"]["repeated"] == 0


@pytest.mark.parametrize("ms", [None,-5,True,float("inf"),90])
def test_no_fake_tool_time(ms):
    result = cost.analyze([sample("baseline"),sample("candidate",usages=((30,4,ms),))],metrics())
    assert result["p95"]["candidate"]["residual_ms"] is None
    assert result["totals"]["delta"]["residual_ms"] is None


@pytest.mark.parametrize("fault",["duplicate","missing","tokens","duration","wrong_total","holdout","empty"])
def test_invalid_matrix_is_blocked(fault):
    rows = [sample("baseline"),sample("candidate")]
    if fault == "duplicate":
        rows.append(rows[-1])
    if fault == "missing":
        rows.pop()
    if fault == "tokens":
        rows[-1]["usage"][0]["input_tokens"] = None
    if fault == "duration":
        rows[-1]["elapsed_ms"] = 90
    if fault == "holdout":
        rows[-1]["split"] = "holdout"
    if fault == "empty":
        rows[-1]["usage"] = []
    with pytest.raises(ValueError):
        cost.analyze(rows,metrics(b=35 if fault=="wrong_total" else 34))


async def test_replay_without_calls_and_summary_binding(inputs,monkeypatch):
    root,traces = inputs
    fake(monkeypatch,"tie","win")
    await exp.prepare(root,traces)
    initial = await exp.measure(root,"smoke",remaining=True)
    monkeypatch.setattr(skill_optimizer,"evaluate",unexpected)
    out = root.parent/"cost"
    result = await command.build(root,out)
    assert len(result["sections"]) == 2
    assert result["sections"][1]["candidate"] == initial["lineage"][1]["candidate"]
    assert await command.build(root,out,verify=True) == result
    assert await exp.verify(root) == initial
    projected = (await exp.catalog(root.parent.parent))["experiments"][0]
    assert projected["points"] == initial["points"]
    assert projected["costs"][0]["totals"]["baseline"]["tokens"] == 48
    assert all("records" not in part for part in projected["costs"])
    assert SECRET not in (out/"report.html").read_text("utf8")
    with pytest.raises(ValueError):
        await command.build(root,out)
    (out/"summary.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        await command.build(root,out,verify=True)
    (root/"measurements/g01/evaluation/attempts.jsonl").write_bytes(b"")
    with pytest.raises(ValueError):
        await cost.report(root)


async def test_meta_projection_and_blocked_usage(tmp_path,monkeypatch):
    sequence(monkeypatch,"tie","usage")
    traces=fixture(tmp_path)
    for folder in ("first","incomplete"):
        await meta.generate(tmp_path/folder,trajectory_dir=traces,evaluate="smoke")
    monkeypatch.setattr(skill_optimizer,"evaluate",unexpected)
    snapshot=await asyncio.to_thread(RSIStore(tmp_path,tmp_path/"data").dashboard)
    assert len(snapshot["runs"]) == 2
    usable=next(r for r in snapshot["runs"] if r["decision"]=="smoke_only")
    assert usable["rounds"][0]["cost"]["agents"]["learning_search_eval"]["calls"] == 8
    assert "cost" not in next(r for r in snapshot["runs"] if r["decision"]=="blocked")["rounds"][0]
    with pytest.raises(ValueError):
        await cost.report(tmp_path/"incomplete")


def test_critic_missing_samples_and_archive(tmp_path):
    path=tmp_path/"round-01/critic/attempts.jsonl"
    path.parent.mkdir(parents=True)
    item={"number":1,"critic_mode":"model","archived":True}
    def read(samples):
        path.write_text(json.dumps({"usage":samples}),encoding="utf8")
        files={"round-01/critic/attempts.jsonl":cost.file_hash(path.read_bytes())}
        return cost.round_cost(tmp_path,item,files)["agents"]["failure_critic"]
    assert read([])["tokens"] is None
    usage=read([dict(input_tokens=12,output_tokens=3,elapsed_ms=1)])
    assert usage["archived"] and usage["tokens"]==15 and usage["calls"]==1
