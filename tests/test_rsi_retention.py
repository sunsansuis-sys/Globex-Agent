"""离线候选、保护门槛与证据复核。单测不读取新留出的检索成绩。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.application import rsi_retention as r
from scripts import rsi_retention as cli


def product(brand="Test", title="便携画架"):
    return SimpleNamespace(title=title, brand=brand, description="户外写生支撑油画木板")


def test_evidence_and_filters():
    index = r.ScenarioTerms([product(),product()])
    spec = r.bench.ProductSearchSpec(normalized_query="Test 野外写生有什么能撑住油画板",
                                     excluded_material_tags=("皮革",), ship_to="CN", price_max_major=130)
    active = index.expand(spec,minimum=3,margin=.2)
    assert active == replace(spec, normalized_query=spec.normalized_query+" 便携画架")
    ambiguous = r.ScenarioTerms([product(), product("Else","折叠支架")])
    plain = replace(spec,normalized_query="户外写生木板")
    assert ambiguous.expand(plain,minimum=3,margin=0)==plain
    assert ambiguous.expand(spec,minimum=3,margin=0)==active


@pytest.mark.parametrize("changes",[
    {"product_id":"P1001"},{"sku_id":"P1001-S1"},{"sku_spec":"蓝色"},
    {"normalized_query":"不要木制的油画支撑板"},{"normalized_query":"找个户外写生木板支撑架９９元"},
    {"normalized_query":"Test Else 户外写生用的木板支撑用品"},
])
def test_exact_or_ambiguous_request_unchanged(changes):
    index = r.ScenarioTerms([product(),product("Else","折叠支架")])
    spec = replace(r.bench.ProductSearchSpec(normalized_query="户外写生支撑木板"),**changes)
    assert index.expand(spec,minimum=3,margin=0) is spec


def test_promotion_preserves_original_order_and_canonical_cards():
    index = r.ScenarioTerms([product()])
    spec = r.bench.ProductSearchSpec(normalized_query="Test 户外写生支撑木板",top_k=3)
    active = index.expand(spec,minimum=3,margin=0)
    def hit(key,title="其他",brand="Test"):
        return dict(product_id=key,title=title,canonical_product_id=key[0],brand=brand)
    old = [hit("A"),hit("B"),hit("C","便携画架")]
    extra = [hit("D"),hit("E","便携画架","Else"),hit("C1","便携画架")]
    assert index.combine(spec,active,old,extra)==[old[2],*old[:2]]
    assert index.combine(spec,active,[],extra)==[extra[-1]]
    wrong = [hit("F"),hit("G"),hit("H")]
    assert index.combine(spec,active,wrong,extra)==wrong
    assert index.combine(spec,active,wrong[:1],extra)==[wrong[0],extra[-1]]
    plain = replace(spec,normalized_query="户外写生支撑木板")
    expanded = index.expand(plain,minimum=3,margin=0)
    ambiguous = [old[0],old[2],extra[1]]
    assert index.combine(plain,expanded,ambiguous,[])==ambiguous
    assert index.combine(plain,expanded,old,[])==[old[2],*old[:2]]


def test_development_without_holdout_and_disjoint_catalog(monkeypatch):
    groups, catalog, extended = r.cohorts()
    assert len(catalog)==3700 and len(extended["blind"])==len(extended["reviewed"])==3712
    assert [len(v) for v in groups.values()]==[18,54,30,48,20,48]
    assert len({q["family"] for q in groups["blind"]})==12
    read = r.bench.read
    def dev_only(path):
        assert "holdout" not in path.name and "unseen" not in path.name
        return read(path)
    monkeypatch.setattr(r.bench,"read",dev_only)
    assert len(r.development()[1])==26


def test_decision_is_veto_only():
    reports = {k:dict(blocked=[],family_delta_pp=3,improved_families=2)
               for k in [*cli.REPLAY,"reviewed","blind","transfer"]}
    assert r.decide("wide",reports)=="offline_signal"
    reports["blind"]["improved_families"]=1
    assert r.decide("wide",reports)=="inconclusive"
    reports["historical"]["blocked"].append("regression")
    assert r.decide("wide",reports)=="blocked"
    assert r.decide("bm25",reports)=="baseline"
    with pytest.raises(ValueError):
        r.decide("wide",{})


def test_one_decline_blocks_two_gains_and_holdout_cannot_select():
    products,cases = r.development()
    cases = [c for c in cases if c["kind"]=="intent"][:3]
    empty = dict(expanded=False,retry=False,hits=[],elapsed_ms=1)
    rows = [dict(empty,id=c["id"],policy=n) for c in cases for n in cli.NAMES]
    results = r.scores(products,cases,cli.NAMES,dict(rows=rows))
    assert r.select(cases,results)["selected"]=="bm25"
    for group in results.values():
        for item in group:
            item["applicable_constraints"]["budget"]=True
            item.update(returned_count=5,ndcg_at_5=.3,recall_at_5=.5,returned_precision=.4)
    trial = results["wide"]
    for item in trial[:2]:
        item.update(ndcg_at_5=1)
    assert r.select(cases,results)["selected"]=="wide"
    for change in (dict(ndcg_at_5=.29),dict(recall_at_5=.4),dict(returned_precision=.39),dict(violations=dict(trial[2]["violations"],budget=1))):
        prev = trial[2]
        trial[2] = dict(prev,**change)
        assert r.select(cases,results)["selected"]=="bm25"
        trial[2] = prev
    with pytest.raises(ValueError):
        r.select([dict(c,split="holdout") for c in cases],results)
    for bad in (rows[1:], rows+rows[:1], [dict(rows[0],expanded=True),*rows[1:]]):
        with pytest.raises(ValueError):
            r.scores(products,cases,cli.NAMES,dict(rows=bad))


def test_changed_choice_rejected_before_assessment(tmp_path,monkeypatch):
    async def fake(products,cases,names):
        return dict(rows=[dict(id=c["id"],policy=n,hits=[],elapsed_ms=1,retry=False,expanded=False)
                          for c in cases for n in names])
    monkeypatch.setattr(r,"measure",fake)
    monkeypatch.chdir(tmp_path)
    folder = cli.Path("dev")
    choice = asyncio.run(cli.select(folder))
    cli.write_json(folder/"choice.json",dict(choice,selected="wide"))
    monkeypatch.setattr(r,"cohorts",lambda:pytest.fail("不应加载留出"))
    with pytest.raises(ValueError,match="开发选择"):
        asyncio.run(cli.assess(tmp_path/"trial",folder))
