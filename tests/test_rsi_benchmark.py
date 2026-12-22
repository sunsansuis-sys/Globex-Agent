"""只使用项目样本和隔离目录，不访问运行日志、真实网关或向量服务。"""
import json
import os

import httpx
import pytest
from fastapi import FastAPI

from app.application import rsi_benchmark as bench
from app.domain.rsi_benchmark import paired_scores, validate_splits
from app.infrastructure.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts import rsi_benchmark as cli


def task(key, split):
    return dict(id=key, family=key, query="query "+key, split=split, kind="direct",
                relevant_canonical_ids=[key], expected_empty=False)


def groups():
    return dict(dev=[task("a","dev")], historical=[task("b","holdout")], unseen=[task("c","holdout")])


@pytest.mark.parametrize("patch", [
    {"family":"a"}, {"id":"b"}, {"query":" Ｑuery　A "}, {"split":"dev"},
    {"relevant_canonical_ids":["b"]}, {"expected_empty":True},
])
def test_split_leaks_and_invalid_gold(patch):
    data = groups()
    validate_splits(data, [])
    data["unseen"][0].update(patch)
    with pytest.raises(ValueError):
        validate_splits(data, [])


def test_previously_exposed_alternate_corpus_rejected():
    with pytest.raises(ValueError, match="历史"):
        validate_splits(groups(), [dict(task("old","holdout"), relevant_canonical_ids=["c"])])


def test_rank_loss_is_not_retained_and_families_are_balanced():
    def sample(key, family, ndcg):
        return dict(id=key, family=family, kind="direct", ndcg_at_5=ndcg, recall_at_5=1,
                    violations={}, error=None, degraded=False)
    base = [sample("a","same",0.5),sample("b","same",0.5),sample("c","other",1)]
    trial = [sample("a","same",1),sample("b","same",1),sample("c","other",0.5)]
    result = paired_scores(base, trial)
    assert result["family_delta_pp"] == 0 and result["losses"] == 1 and result["wins"] == 2
    assert result["retained"] == 2 and result["protected"] == 3 and result["failures"][0]["lost"]
    with pytest.raises(ValueError):
        paired_scores(base, trial[::-1])
    with pytest.raises(ValueError):
        paired_scores(base, trial[:2])


def test_empty_does_not_count_as_rank_gain_and_violations_block_retention():
    empty = dict(id="a", family="a", kind="empty", empty_ok=True, violations={}, error=None, degraded=False)
    out = paired_scores([empty], [dict(empty, violations={"budget":1},empty_ok=False)])
    assert out["lost"] == 1 and out["family_delta_pp"] is None and not out["wins"]
    assert out["failures"][0]["violation"]


def test_missing_duplicate_and_excess_rows_are_rejected():
    data = {"dev":[task("a","dev")]}
    rows = [dict(id="a", arm=a, split="dev",hits=[],elapsed_ms=0) for a in bench.ARMS]
    outcome = bench.analyze(data, {}, rows)["dev"]
    assert outcome["protected"] == 0 and outcome["failures"][0]["missed"]
    for invalid in [rows[:1], rows*2, rows+[dict(rows[0],id="b")], [dict(rows[0],hits=[{}]*6), rows[1]]]:
        with pytest.raises(ValueError):
            bench.analyze(data, {}, invalid)


def test_skill_exposure_counts_dialogues_and_rejects_cross_family_copy():
    suite = bench.load_suite()
    partitions = bench.skill_partitions(suite)
    assert partitions["dev"]["tasks"] == 160 and partitions["dev"]["unique_dialogues"] == 140
    assert partitions["holdout"]["tasks"] == 240 and partitions["holdout"]["families"] == 24
    def first(profile):
        return next(c for c in bench.select_cases(suite, profile) if c["adapter"] == "model_search")
    first("release").update({k:first("dev")[k] for k in ("query","history")})
    with pytest.raises(ValueError, match="泄漏"):
        bench.skill_partitions(suite)


def test_fixed_holdout_preconditions():
    data = bench.load(bench.ROOT/"eval/rsi/unseen-v1.json")
    products = {r["product_id"]:r for r in map(json.loads, (bench.ROOT/"data/catalog-v3.jsonl").read_bytes().splitlines())}
    cases = bench.cases_for_unseen(data, products)
    assert len(cases) == 30 and len({c["family"] for c in cases}) == 9
    assert len({c["product_id"] for c in cases if c["expected_empty"]}) == 10
    data["tasks"][0][2] = "wrong"
    with pytest.raises(ValueError):
        bench.cases_for_unseen(data, products)


async def test_archive_and_api_recompute_and_isolate(tmp_path, monkeypatch):
    data = groups()
    history = dict(selected_dev=[], skill={"unique_cases":1,"rounds":[]})
    history["selected_dev"] = [bench.scorer.evaluate_case(data["dev"][0], [], {})]
    monkeypatch.setattr(bench, "inputs", lambda:(data, {}, {}, history))
    monkeypatch.setattr(cli, "fingerprint", lambda:{"source":"fixture"})

    async def fake(*args):
        return [dict(id=c["id"],arm=a,split=s,hits=[],elapsed_ms=1)
                for s, cs in data.items() for c in cs for a in bench.ARMS]

    monkeypatch.setattr(bench,"measure",fake)
    # 让留出矩阵覆盖所有诊断子组。
    data["unseen"].extend([dict(task("d","holdout"),kind="scenario"),
                           dict(task("e","holdout"),kind="empty",expected_empty=True,relevant_canonical_ids=[])])
    folder = tmp_path/"archive/trial"
    report = await cli.run(folder)
    assert not report["published"] and not report["learning_allowed"] and not report["benefit_confirmed"]
    with pytest.raises(ValueError):
        await cli.run(folder)
    app = FastAPI()
    register_rsi_routes(app, preview=True, root=tmp_path, data_dir=tmp_path/"unused")
    app.state.identity_policy = IdentityPolicy("hmac",os.urandom(32).hex())
    app.state.metrics_reader_buyers = ("ops",)
    headers = {"Authorization":"Bearer "+app.state.identity_policy.issue("ops")}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
        url = "/commerce/rsi/experiments"
        assert (await client.get(url)).status_code == 401
        response = await client.get(url,headers=headers)
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["benchmark"]["local"]["unseen"]["count"] == 3
        assert "query" not in response.text and "failures" not in response.text
        (folder/"summary.json").write_text("{}")
        assert (await client.get(url,headers=headers)).json()["benchmark"] == {"invalid":True}
    (folder/"matrix.json").write_text("[]")
    with pytest.raises(ValueError, match="测量"):
        cli.verify(folder)
