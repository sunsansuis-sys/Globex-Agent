"""共享版本、灰度分配、危险状态与业务回合隔离契约。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import math
import secrets
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from app.application.harness.policy_canary import (
    CanaryPolicy, MAX_AGE, approved_contract, cohort, compare, release_fingerprint, verify_release,
)
from app.application.harness.canary_inference import analyze, estimate, fisher_p, plan
from app.application.harness.resource_learning import binding, digest
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.policy_canary import CanaryStore, Conflict, OnlineCanary
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.critical_path import run_turn
from scripts.eval.policy_canary import fixture, feedback, small_effect_rows, synthetic_rows
from scripts.eval.resource_learning import LATENCY, RESOURCE
from tests.test_harness_memory_pressure import runner, step


@pytest.fixture
def store(tmp_path):
    return fixture(tmp_path/"trial.db")


@pytest.mark.parametrize("params", [("bad id","normal_low","0"*64),("demo","unknown","0"*64),
                                    ("demo","normal_low",""),("demo","normal_low","../bad")])
def test_invalid(params):
    with pytest.raises(ValueError):
        CanaryPolicy(*params)


def test_disabled_and_missing_evidence(tmp_path, monkeypatch):
    monkeypatch.delenv("POLICY_CANARY_ID",raising=False)
    monkeypatch.delenv("POLICY_CANARY_RELEASE_SHA256",raising=False)
    cfg = load_settings(require_llm_key=False)
    assert not cfg.policy_canary.experiment
    cfg = replace(cfg, data_dir=tmp_path, identity_mode="hmac",output_guard_enabled=True,
                  resource_policy=RESOURCE,latency_policy=LATENCY,
                  policy_canary=CanaryPolicy("demo","normal_busy","a"*64))
    with pytest.raises(ValueError,match="受控"):
        approved_contract(cfg)
    assert not (tmp_path/"policy_canary.sqlite3").exists()


def test_smoke_or_empty_ledger_not_a_release(tmp_path):
    for name, value in (("manifest.json",dict(profile="smoke",strategies=["current","candidate"])),
                        ("results.json",[])):
        (tmp_path/name).write_text(json.dumps(value))
    ledger = tmp_path/"attempts.jsonl"
    ledger.touch()
    before = release_fingerprint(tmp_path)
    with pytest.raises(ValueError,match="不符"):
        verify_release(tmp_path,load_settings(require_llm_key=False))
    ledger.write_text("{}\n")
    assert before != release_fingerprint(tmp_path)


def test_shared_state_revision_and_identity(store,tmp_path):
    other = CanaryStore(tmp_path/"trial.db","demo",digest("isolated"),"normal_low")
    assert store.snapshot()["inference"] is None
    assert store.assign("unknown",2) is None
    with pytest.raises(Conflict):
        CanaryStore(tmp_path/"trial.db","demo",digest("different"),"normal_low")
    def start(s):
        try:
            return s.action(0,"start","test")
        except Conflict:
            return None
    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(start,[store,other])) == {None,1}
    assert other.snapshot()["bps"] == 500
    buyer = "synthetic-owner-6"
    a = store.assign(buyer,2)
    b = other.assign(buyer,2)
    assert a.arm == b.arm == "B" and a.request != b.request
    other.settle(a,feedback(),True,False)
    store.settle(a,feedback(status="error"),False,True)
    result=store.snapshot()
    assert result["phase"]=="running" and result["stats"]["B"]["buyers"]==1
    assert result["stats"]["B"]["completed"]==1 and result["stats"]["B"]["pending"]==1
    assert result["inference"]["used"] == {"A":0,"B":1}
    assert "pending" in result["inference"]["reasons"]
    assert buyer not in json.dumps(result) and buyer.encode() not in (tmp_path/"trial.db").read_bytes()
    with pytest.raises(Conflict):
        other.action(1,"advance","test")
    store.action(1,"pause","test")
    assert not other.assign(buyer,2)
    with pytest.raises(Conflict):
        other.action(2,"resume","test")
    store.settle(b,feedback(),True,False)
    assert store.snapshot()["inference"]["decision"] == "hold"
    other.action(2,"resume","test")
    other.settle(b,feedback(status="error"),False,True)
    resumed = store.snapshot()
    assert resumed["stats"]["B"]["turns"]==0 and resumed["phase"]=="running"
    assert resumed["inference"]["used"] == {"A":0,"B":0}
    assert resumed["inference"]["plan"]["alpha"] < result["inference"]["plan"]["alpha"]
    assert store.assign(buyer,2).arm=="B"
    assert store.action(3,"rollback","test")==4
    with pytest.raises(Conflict):
        store.action(4,"start","test")


def test_release_recomputed_and_bound_to_ledger(tmp_path,monkeypatch):
    # 仅测试核验逻辑，使用虚构源码和单测小矩阵，不能用于实际配置。
    from scripts.eval.harness import contracts
    from tests.test_harness_evaluation import manifest, rows
    cfg=load_settings(require_llm_key=False)
    m=manifest()
    m.update(model=cfg.llm_model, gateway_sha256=binding(cfg)["gateway_sha256"],runtime={},suite_sha256="test")
    suite=dict(profiles={"release":m}, strategies={k:dict(overrides={}) for k in m["strategies"]},
               gates=m["gates"],pricing=m["pricing"],runtime={},_dataset_sha256="test",_suite_sha256="test")
    monkeypatch.setattr(contracts,"load_suite",lambda:suite)
    monkeypatch.setattr(contracts,"source_manifest",lambda:{"sha256":"test"})
    dataset=rows()
    (tmp_path/"manifest.json").write_text(json.dumps(m))
    (tmp_path/"results.json").write_text(json.dumps(dataset))
    ledger=tmp_path/"attempts.jsonl"
    lines=[json.dumps(dict(case_id=r["case_id"],strategy=r["strategy"],repetition=r["repetition"],
                           sample=u)) for r in dataset for u in r["usage"]]
    ledger.write_text("\n".join(lines))
    verify_release(tmp_path,cfg)
    ledger.write_text("\n".join(lines[:-1]))
    with pytest.raises(ValueError,match="账本"):
        verify_release(tmp_path,cfg)
    with pytest.raises(ValueError,match="不符"):
        verify_release(tmp_path,replace(cfg,llm_model="changed-model"))


async def test_failure_cannot_kill_memory_guard_or_keep_assigning(store,monkeypatch):
    store.action(0,"start","test")
    ctrl=OnlineCanary(store,SimpleNamespace(canary_limits=lambda:("normal_low",2)))
    budget=SimpleNamespace(exposure=await ctrl.enter("synthetic-owner-6"),
                           canary_limited=False, canary_unsafe=False)
    await ctrl.finish(budget,{})
    assert ctrl.failed and store.snapshot()["reason"]=="settlement_failed"
    def fail(*args):
        raise OSError("private")
    monkeypatch.setattr(store,"trip",fail)
    await ctrl.protect()
    assert await ctrl.enter("synthetic-owner-6") is None


@pytest.mark.parametrize("reason",["candidate_error","safety","usage_unknown","expired","pressure","late"])
def test_circuit_breaker(store,reason):
    store.action(0,"start","test")
    exposure=store.assign("synthetic-owner-6",1)
    if reason=="expired":
        now=store.clock()
        store.clock=lambda:now+MAX_AGE+1
    elif reason=="pressure":
        store.trip("pressure")
    else:
        if reason=="late":
            store.action(1,"pause","test")
        store.settle(exposure,feedback(tokens=None if reason=="usage_unknown" else 1,
                     status="error" if reason in ("candidate_error","late") else "success"),
                     False,reason=="safety")
    state=store.snapshot()
    assert state["phase"]=="rolled_back" and not state["bps"]
    assert state["reason"]==("candidate_error" if reason=="late" else reason)
    assert state["inference"]["decision"] == "hold" and state["inference"]["result"] is None
    assert state["inference"]["reasons"] == [state["reason"]]
    assert store.assign("synthetic-owner-6",1) is None


def measurements():
    return [dict(subject=str(i),arm="A" if i<100 else "B",status="success",tokens=200,
                 elapsed=100,limited=i>=100) for i in range(200)]


@pytest.mark.parametrize("reason",["degraded_rate","error_rate","mean_tokens","p95_ms","imbalance","cancelled"])
def test_trip_thresholds(reason):
    rows=measurements()
    assert not compare(rows,5000)["blocked"]
    for r in rows[100:120]:
        if reason=="mean_tokens":
            r["tokens"]=400
        elif reason=="p95_ms":
            r["elapsed"]=130
        else:
            r["status"]={"cancelled":"cancelled","degraded_rate":"degraded","error_rate":"error"}.get(reason,"success")
    assert reason in compare(rows,500 if reason=="imbalance" else 5000)["trips"]


def test_cannot_advance_on_repeat_buyers_or_no_effect():
    rows=measurements()
    for r in rows:
        r.update(subject=r["arm"],limited=False)
    assert set(compare(rows,5000)["blocked"])=={"insufficient","no_effect"}


def test_buckets_are_nested():
    keys=[cohort(b"isolated-demo","demo",str(i))[1] for i in range(1000)]
    assert {i for i,x in enumerate(keys) if x<500} < {i for i,x in enumerate(keys) if x<1000}
    assert cohort(b"isolated-demo","demo","0")!=cohort(b"isolated-demo","other","0")


async def test_actual_read_only_branch_and_protected_turns(store,monkeypatch):
    local=metrics.MetricsRegistry()
    monkeypatch.setattr(metrics,"registry",local)
    c=runner().resources
    step(c,50)
    assert c.memory.canary_limits()==("normal_low",2)
    store.action(0,"start","test")
    controller=OnlineCanary(store, SimpleNamespace(canary_limits=lambda:("normal_low",0)))
    opts=dict(policy=LATENCY,canary=controller,delay=.001)
    a=await run_turn(True,number=0,**opts)
    b=await run_turn(True,number=6,**opts)
    await run_turn(True,number=6,trade=True,**opts)
    assert a["result"]==b["result"]
    assert "canary_cap" in [r["reason"] for r in b["latency"]["parallel_control"]["decisions"]]
    assert all(r["reason"]!="canary_cap" for r in a["latency"]["parallel_control"]["decisions"])
    result=store.snapshot()["stats"]
    assert result["A"]["turns"]==result["B"]["turns"]==1 and result["B"]["limited"]==1
    step(c,98)
    controller.memory=c.memory
    assert await controller.enter("synthetic-owner-6") is None
    assert store.snapshot()["reason"]=="pressure"


async def test_signed_controls_and_stale_page(store,monkeypatch):
    api=FastAPI()
    register_rsi_routes(api)
    api.state.canary=OnlineCanary(store,None)
    api.state.identity_policy=IdentityPolicy("hmac",secrets.token_hex(32))
    api.state.metrics_reader_buyers=("operator","reader")
    monkeypatch.setenv("POLICY_CANARY_OPERATORS","operator")
    path="/commerce/rsi/canary"
    def headers(name):
        return {"Authorization":"Bearer "+api.state.identity_policy.issue(name)}
    ops=headers("operator")
    body=dict(experiment="demo",contract=store.contract,revision=0,action="start")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test") as client:
        assert (await client.post(path,json=body)).status_code==401
        assert (await client.post(path,json=body,headers=headers("reader"))).status_code==403
        assert (await client.post(path,json=dict(body,bps=10000),headers=ops)).status_code==422
        assert (await client.post(path,json=dict(body,contract="a"*64),headers=ops)).status_code==409
        first=await client.post(path,json=body,headers=ops)
        assert first.json()=={"revision":1} and first.headers["cache-control"]=="no-store"
        assert (await client.post(path,json=body,headers=ops)).status_code==409
        view=await client.get("/commerce/rsi/latency",headers=headers("reader"))
        state=view.json()["canary"]
        assert not state["can_operate"] and state["bps"]==500 and "operator" not in view.text
        assert "salt" not in view.text and "subject" not in view.text
        assert state["inference"]["decision"] == "observe"
        assert state["inference"]["plan"]["required"] == {"A":3377,"B":178}
        api.state.canary.failed=True
        failed=await client.get("/commerce/rsi/latency",headers=ops)
        assert failed.json()["canary"]["inference"] is None
        assert (await client.post(path,json=dict(body,revision=1,action="rollback"),headers=ops)).status_code==200
    assert store.snapshot()["phase"]=="rolled_back"


def infer(rows, bps=500, revision=1):
    return analyze(rows, compare(rows,bps), dict(bps=bps,revision=revision), "running","start",8000)


@pytest.mark.parametrize("case,decision,reason", [
    ("null","observe","continue_sampling"), ("gain","advance","better"), ("harm","rollback","worse"),
    ("pending","observe","pending"), ("imbalance","rollback","imbalance"), ("missing","hold","usage_unknown"),
])
def test_sequential_inference(case,decision,reason):
    rows = synthetic_rows(case)
    report = infer(rows)
    assert report["decision"] == decision and reason in report["reasons"]
    assert not compare(rows,500)["benefit_confirmed"]
    assert rows[0]["subject"] not in json.dumps(report)
    result = report["result"]
    if case in ("gain","harm"):
        assert sum(result["required"].values())==2280
        assert result["significant"] and result["p_value"]<=result["alpha"]
        assert not result["low"] <= 0 <= result["high"]
        if case == "gain":
            assert result["difference"] == pytest.approx(.2276909033)
            assert result["low"] == pytest.approx(.0770398225)
            assert result["p_upper"] == pytest.approx(3.261450038e-8)
    else:
        assert result is None


def test_first_exposure_only_and_frozen_prefix():
    rows = synthetic_rows("gain")
    baseline = infer(rows)
    assert infer(synthetic_rows("frequent"))["result"] == baseline["result"]
    # 新买家在固定样本外，也不能改变已出具的结论。
    assert infer(rows+[dict(rows[0],subject="extra",elapsed=1)])["result"] == baseline["result"]
    good = next(r for r in rows if r["arm"]=="B" and r["elapsed"]<8000)
    for status in ("cancelled","degraded","success"):
        first = dict(good, status=status, elapsed=8000 if status=="success" else 1)
        report = infer([first]+rows)
        assert baseline["result"]["B"]-report["result"]["B"] == pytest.approx(1/137)
    for r in rows:
        r["limited"] = False
    assert "no_effect" in infer(rows)["reasons"]
    assert infer(rows+[dict(good,limited=True)])["reasons"] == ["untreated"]


def test_no_early_look_and_maximum_stage():
    rows = synthetic_rows("gain")
    assert infer(rows[:1750])["result"] is None
    assert infer(rows[:1750])["decision"] == "observe"
    repeated = [rows[0]] * 4000
    assert infer(repeated)["reasons"] == ["unreachable"]
    rows = list(small_effect_rows(5000,0,1))
    last = infer(rows,5000,4)
    assert last["reasons"] == ["ceiling"] and last["decision"] == "hold"
    assert last["result"]["high"] == 1 and last["result"]["significant"]
    # 同档首次运行与暂停恢复分开计量。
    assert infer(rows,5000,2)["plan"] == plan(5000,2,8000,pilot_unique=500,refit_unique=1500)
    assert sum(plan(500,r,8000)["alpha"] for r in range(1,1000)) < .05


def test_snapshot_order_and_critical_path(store,monkeypatch):
    from app.infrastructure import policy_canary
    store.action(0,"start","test")
    first = store.assign("synthetic-owner-6",2)
    second = store.assign("synthetic-owner-6",2)
    calls = []
    def inspect(rows,*args):
        # 统计开始时，其他实例能拿到写锁。
        with store._write():
            calls.append([r["elapsed"] for r in rows])
        return analyze(rows,*args)
    monkeypatch.setattr(policy_canary,"analyze",inspect)
    store.settle(second,feedback(ms=1),True,False)
    store.settle(first,feedback(ms=8000),True,False)
    assert not calls
    assert store.snapshot() == store.snapshot()
    assert calls == [[8000,1],[8000,1]]


def test_exact_tails_against_direct_enumeration():
    from scripts.eval.canary_power import critical_counts, power
    for na,nb in [(6,4),(12,9),(19,5)]:
        cuts = critical_counts(na,nb,.05)
        expected = 0.
        for x in range(na+1):
            for y in range(nb+1):
                weights = [math.comb(nb,k)*math.comb(na,x+y-k) if 0<=x+y-k<=na else 0 for k in range(nb+1)]
                direct = min(1, 2*min(sum(weights[:y+1]),sum(weights[y:]))/sum(weights))
                assert fisher_p(na,nb,x,y) == direct == fisher_p(nb,na,y,x)
                assert (y>=cuts[x]) == (direct<=.05 and y*na>x*nb)
                if direct<=.05 and y*na>x*nb:
                    expected += (math.comb(na,x)*.4**x*.6**(na-x) *
                                 math.comb(nb,y)*.65**y*.35**(nb-y))
        assert power(cuts,nb,.4,.65)==pytest.approx(expected)


@pytest.mark.parametrize("bps,r,counts,mde", [
    (500,1,(3377,178),.135),(1000,2,(3199,356),.105),
    (2500,3,(2666,889),.075),(5000,4,(1777,1778),.05),
])
def test_fixed_budget_planning(bps,r,counts,mde):
    d=plan(bps,r,8000)
    assert d["required"]==dict(zip(("A","B"),counts)) and d["mde"]==mde
    assert sum(counts)<=d["max_turns"]*d["unique_fraction"]
    assert [t["effect"] for t in d["targets"]]==[.02,.03,.05,.1]
    totals=[sum(t["required"].values()) for t in d["targets"]]
    assert all(x>y for x,y in zip(totals,totals[1:]))
    assert d["targets"][2]["fits"]==(r==4) and d["targets"][3]["fits"]==(r>=3)
    assert plan(bps,r+10,8000)["alpha"] < d["alpha"]
    assert plan(bps,r+10,8000)["required"] == d["required"]


@pytest.mark.parametrize("bps,a,b,decision,reason,significant", [
    (2500,.90,.95,"advance","better",True), (2500,.985,1,"hold","marginal",True),
    (5000,.60,.65,"hold","ceiling",True), (5000,.60,.63,"hold","inconclusive",False),
    (5000,.60,.60,"hold","below_target",False), (5000,.65,.60,"rollback","worse",True),
])
def test_small_gain_decisions(bps,a,b,decision,reason,significant):
    r=3 if bps==2500 else 4
    rows=list(small_effect_rows(bps,a,b))
    info=infer(rows,bps,r)
    assert info["decision"]==decision and info["reasons"]==[reason]
    assert info["buyers_left"]==0 and info["turns_left"]==200
    result=info["result"]
    assert result["significant"] is significant
    assert result["difference"] == pytest.approx(b-a,abs=.001)
    assert infer(rows[:-1],bps,r)["result"] is None
    assert info["result"]==infer(rows+[rows[-1]],bps,r)["result"]
    assert infer(rows[:2000],bps,r)["result"] is None
    # 同一主指标足以显著，硬风险仍有优先权。
    for row in rows:
        if row["arm"]=="B":
            row["tokens"]=500
    assert infer(rows,bps,r)["reasons"]==["mean_tokens"]


def test_extremes_and_symmetry():
    for x,y in [(0,0),(1750,1750),(0,1750),(1701,1720)]:
        r=estimate(1750,1750,x,y,.02)
        opposite=estimate(1750,1750,y,x,.02)
        assert r["low"]==pytest.approx(-opposite["high"])
        assert -1<=r["low"]<=r["difference"]<=r["high"]<=1
        assert 0<r["p_value"]<=1
        if x==y:
            assert r["p_value"]==1 and not r["significant"]
    with pytest.raises(ValueError):
        plan(0,0,8000)


def test_spending_across_stages_and_restarts(store):
    spent = 0.
    for index,bps in enumerate((500,1000,2500,5000),1):
        for attempt in range(1,101):
            d=plan(bps,index+2*(attempt-1),8000,attempt=attempt)
            assert sum(look["alpha"] for look in d["looks"])==pytest.approx(d["alpha"])
            assert d["looks"][0]["alpha"] < d["looks"][1]["alpha"]
            spent += d["alpha"]
    assert .0499 < spent < .05
    rev=store.action(0,"start","t")
    for _ in range(13):
        rev=store.action(rev,"pause","t")
        rev=store.action(rev,"resume","t")
    snapshot=store.snapshot()
    assert len(snapshot["events"])==24
    assert snapshot["inference"]["plan"]["attempt"]==14
    assert snapshot["inference"]["plan"]["alpha"]==plan(500,rev,8000,attempt=14)["alpha"]


def test_pilot_freezes_without_outcome_or_refresh_selection():
    rows=list(small_effect_rows(5000,.60,.65))
    first=rows[:400]+rows[:100]
    initial=infer(first[:499],5000,4)
    assert initial["plan"]["pilot_unique"] is None and not initial["history"]
    draft=infer(first,5000,4)["plan"]
    assert draft["pilot_unique"]==400 and draft["refit_unique"] is None
    later=first+rows[400:1400]
    frozen=infer(later,5000,4)["plan"]
    assert frozen["refit_unique"]==1400 and frozen["required"]!=draft["required"]
    assert infer(later+rows[1400:],5000,4)["plan"]==frozen
    assert infer([dict(row,status=None,elapsed=None) for row in later],5000,4)["plan"]==frozen
    with pytest.raises(ValueError):
        plan(5000,4,8000,pilot_unique=400,refit_unique=1401)


def test_interim_continue_then_final_and_no_peeking():
    rows=list(small_effect_rows(5000,.60,.65))
    before=infer(rows[:2063],5000,4)
    assert not before["history"] and before["result"] is None
    interim=infer(rows[:2300],5000,4)
    assert interim["decision"]=="observe" and interim["reasons"]==["continue_sampling"]
    assert len(interim["history"])==1 and not interim["history"][0]["significant"]
    assert interim["result"] is None
    # 收齐期中目标后反复查看不增加检验次数，直接跳到终检也复现相同的期中样本。
    for end in (2500,2800,3400,3800):
        info=infer(rows[:end],5000,4)
        assert info["history"][0]==interim["history"][0]
        assert len(info["history"])==(2 if end==3800 else 1)
    assert info["result"]["alpha"]==pytest.approx(.0345*42/43)
    assert info["result"]["difference"]==pytest.approx(.05,abs=.001) and info["result"]["significant"]


@pytest.mark.parametrize("positive",[True,False])
def test_interim_stopping_survives_reversal_but_not_hard_trip(positive):
    rows=list(small_effect_rows(5000,.60,.80) if positive else small_effect_rows(5000,.80,.60))
    original=infer(rows[:2300],5000,4)
    assert original["reasons"]==(["ceiling"] if positive else ["worse"])
    for row in rows[2300:]:
        row["elapsed"]=8000 if (row["arm"]=="B")==positive else 7900
    last=infer(rows,5000,4)
    assert last["history"]==original["history"]==[original["result"]]
    assert last["decision"]==original["decision"]
    rows[-1]["status"]=None
    assert infer(rows,5000,4)["result"] is None
    for row in rows:
        if row["arm"]=="B":
            row.update(tokens=500,status="success")
    assert infer(rows,5000,4)["reasons"]==["mean_tokens"]


def test_sequential_bounds_contain_direct_joint_enumeration():
    from scripts.eval.canary_power import critical_counts, sequential_bounds
    from itertools import product
    cuts=[critical_counts(n,n,alpha) for n,alpha in ((4,.05),(8,.15))]
    q=sequential_bounds((cuts[0],4,1.),(cuts[1],8,1.),.4,.6)
    exact=0.
    for a,b,c,d in product(range(5),repeat=4):
        gain=b>=cuts[0][a]
        loss=4-b>=cuts[0][4-a]
        if gain or (not loss and b+d>=cuts[1][a+c]):
            exact+=math.prod(math.comb(4,x)*p**x*(1-p)**(4-x)
                             for x,p in zip((a,b,c,d),(.4,.6,.4,.6)))
    assert q["with_fill_lower"]<=exact<=q["with_fill_upper"]


def test_weighted_fisher_controls_both_tails_at_every_margin():
    for a,b in [(16,4),(15,15),(55,9)]:
        for total in range(a+b+1):
            weights=[(k,math.comb(a,total-k)*math.comb(b,k)) for k in range(max(0,total-a),min(b,total)+1)]
            for share in (.8,.5,.25):
                for alpha in (.01,.04):
                    hi=lo=0
                    for k,w in weights:
                        if fisher_p(a,b,total-k,k,share)<=alpha:
                            if k*a>(total-k)*b:
                                hi+=w
                            else:
                                lo+=w
                    assert hi/math.comb(a+b,total)<=alpha*share+1e-12
                    assert lo/math.comb(a+b,total)<=alpha*(1-share)+1e-12


def test_vectorized_simulation_agrees_with_exact_runtime():
    import numpy as np
    from scripts.eval.canary_power import fisher_hits
    rng=np.random.default_rng(45)
    a=rng.integers(20,1900,160)
    b=rng.integers(20,1950,160)
    x=rng.binomial(a,.6)
    y=rng.binomial(b,.65)
    for up,down in [(.006,.0015),(.027,.0075),(.0025/43,.0005/43)]:
        hits=fisher_hits(a,b,x,y,up,down)
        for i,hit in enumerate(hits):
            p=fisher_p(int(a[i]),int(b[i]),int(x[i]),int(y[i]),up/(up+down))
            assert (hit!=0)==(p<=up+down)
            if hit:
                assert (hit>0)==(y[i]*a[i]>x[i]*b[i])


@pytest.mark.parametrize("bps",[500,1000,2500,5000])
def test_repeat_deadline_uses_every_unique_buyer_and_freezes(bps):
    unique=list(small_effect_rows(bps,.60,.60))
    rows=[unique[i//5*4+i%5] if i%5!=4 else unique[0] for i in range(4000)]
    version=(500,1000,2500,5000).index(bps)+1
    assert infer(rows[:3949],bps,version)["result"] is None
    info=infer(rows[:3950],bps,version)
    assert info["plan"]["refit_unique"]==1200
    assert info["result"]["turns"]==3950 and sum(info["result"]["required"].values())==3160
    assert info["result"]==infer(rows,bps,version)["result"]
    assert len(info["history"])==2


def test_poor_early_supply_cannot_trigger_before_refit():
    unique=list(small_effect_rows(5000,.6,.6))
    rows=[unique[0]]*500+unique[1:1001]
    assert not infer(rows[:1499],5000,4)["history"]
    assert not infer(rows,5000,4)["history"]
    later=rows+unique[1001:2200]
    assert len(infer(later,5000,4)["history"])==1


def test_weighted_budgets_and_repeated_single_buyer():
    total=0
    for i,bps in enumerate((500,1000,2500,5000),1):
        for j in range(1,150):
            d=plan(bps,i+2*(j-1),8000,attempt=j)
            for look in d["looks"]:
                assert 0<look["loss_alpha"]<look["gain_alpha"]
                total+=look["gain_alpha"]+look["loss_alpha"]
    assert .0499<total<.05
    x=next(small_effect_rows(5000,.6,.6))
    assert infer([x]*3950,5000,4)["result"] is None


@pytest.mark.parametrize("bps", [500,1000,2500,5000])
def test_balanced_study_is_separate_and_blind(bps):
    from app.application.harness.canary_design import Study, MAX_STUDY_TURNS
    old=plan(bps,1,8000)
    assert old["method"]=="fisher_weighted" and old["max_turns"]==4000
    assert old["balanced_plan"]["estimated_turns"]>4000
    new=plan(bps,1,8000,study=Study(MAX_STUDY_TURNS))
    assert new["method"]=="fisher_balanced" and new["alpha"]==old["alpha"]
    assert new["balanced_plan"]["fits"] and new["max_age_s"] is None
    assert all(k["gain_alpha"]==k["loss_alpha"] for k in new["looks"])
    assert new["looks"][1]["buyers"]==old["balanced_plan"]["buyers"]
    slow=plan(bps,1,8000,study=Study(100000),pilot_unique=450,refit_unique=950)
    assert slow["balanced_plan"]["rate"]==.5
    assert slow["looks"][1]["turns"]>new["looks"][1]["turns"]
    assert slow["looks"][1]["buyers"]==new["looks"][1]["buyers"]


def test_study_rejects_invalid_inputs_and_freezes_baseline():
    from app.application.harness.canary_design import Study
    for kwargs in (dict(budget=3999),dict(budget=100001),dict(permutation_seed=-1),
                   dict(history={"x":0}),dict(history={"x":2},permutation_seed=0)):
        with pytest.raises(ValueError):
            Study(**kwargs)
    before={"x":1}
    study=Study(permutation_seed=44,history=before)
    before.clear()
    assert study.history["x"]==1
    with pytest.raises(TypeError):
        study.history["x"]=0


def test_cluster_scores_equal_weight_missing_history_and_cap():
    from app.application.harness.canary_design import Study, cluster_test
    study=Study(permutation_seed=47,history={"a":1,"b":0})
    design=plan(5000,4,8000,study=study)
    rows=[dict(subject=k,arm=k[0].upper(),limited=k=="b",elapsed=7000 if x else 8000,status="success")
          for k,flags in (("a",[1,1,0,0]),("aa",[0]),("b",[1,0]),("bb",[1])) for x in flags]
    r=cluster_test(rows,study,design,design["looks"][1],dict(turns=len(rows)),1)
    assert r["A"]==pytest.approx(1/3) and r["B"]==.75
    assert r["difference"]==pytest.approx(.75-1/3+.25)
    assert r["covered"]==2 and r["exposures"]==7 and r["treated"]
    assert "subject" not in json.dumps(r)


def test_permutation_is_replayable_and_matches_small_exact_tail():
    from app.application.harness.canary_design import permutation_p
    scores=[0]*5+[12]*5
    p=permutation_p(scores,5,60,567,.0008)
    assert p==permutation_p(scores,5,60,567,.0008)
    assert abs(p-2/math.comb(10,5))<.002
    assert permutation_p([6]*10,5,30,567,.01)==1
    assert permutation_p(scores,5,60,567,.0008,decision_only=True) is None


def test_offline_study_replay_guards_and_futility():
    from app.application.harness.canary_design import Study
    rows=list(small_effect_rows(5000,.6,.6))
    stage=dict(bps=5000,revision=4,attempt=1)
    def read(batch):
        return analyze(batch,compare(batch,5000),stage,"running","start",8000,study=Study(permutation_seed=7))
    assert read(rows[:1000])["history"]==[]
    assert read(rows+[rows[0]]*201)["reasons"]==["budget_exceeded"]
    assert read([rows[0]]*3990)["reasons"]==["futile"]
    assert read(rows+[dict(rows[0],arm="A" if rows[0]["arm"]=="B" else "B")])["reasons"]==["invalid_group"]
    assert read(rows+[dict(rows[0],status=None)])["result"] is None
    stage["attempt"]=8
    last=read(rows+[rows[0]]*200)
    assert last["reasons"]==["resolution"] and last["history"][0]["resolution"]


@pytest.mark.parametrize("direction", [-1,1])
def test_cluster_early_lock_and_risk_override(direction):
    from app.application.harness.canary_design import Study
    rows=list(small_effect_rows(5000,.6,.6+.25*direction))
    batch=[y for x in rows[:2000] for y in (x,dict(x))]
    study=Study(permutation_seed=67)
    def read(items):
        return analyze(items,compare(items,5000),dict(bps=5000,revision=4),"running","start",8000,study=study)
    early=read(batch[:2400])
    assert early["result"]["exposures"]==2400 and early["result"]["significant"]
    assert early["reasons"]==(["ceiling"] if direction==1 else ["worse"])
    assert read(batch)["history"]==early["history"]
    assert read([dict(r,tokens=600) if r["arm"]=="B" else r for r in batch])["reasons"]==["mean_tokens"]


def test_power_replay_large_margins_matches_exact_test():
    import numpy as np
    from scripts.eval.canary_power import fisher_hits
    a,b=27750,1460
    y=np.array([796,818,932,945])
    cut=.0075*42/43
    decisions=fisher_hits(np.full(4,a),np.full(4,b),np.full(4,16650),y,cut/2,cut/2)
    for hit,k in zip(decisions,y.tolist()):
        assert bool(hit)==(fisher_p(a,b,16650,k)<=cut)


@pytest.mark.parametrize("bps,alpha", [(500,.016),(1000,.011),(2500,.009),(5000,.012)])
def test_small_traffic_plan_boundaries_and_budget(bps,alpha):
    from app.application.harness.canary_design import Study
    study=Study(small_traffic=True)
    d=plan(bps,1,8000,study=study)
    assert d["alpha"]==alpha and d["gain_share"]==.5
    assert [r["turns"] for r in d["looks"]]==[2400,4000]
    assert d["fixed_preview"]["mde"]==d["mde"]
    old=plan(bps,1,8000)
    assert not old["small_traffic"] and d["fixed_preview"]==old["fixed_preview"]
    assert all(r["gain_alpha"]==r["loss_alpha"] for r in d["looks"])
    assert sum(r["alpha"] for r in d["looks"])==pytest.approx(alpha)
    stopped=plan(bps,1,8000,study=study,pilot_unique=100,refit_unique=100)
    assert stopped["fixed_preview"]["A"]+stopped["fixed_preview"]["B"]==100
    assert stopped["looks"][-1]["turns"]==4000


def test_fixed_budget_family_and_incompatible_designs():
    from app.application.harness.canary_design import Study
    for kwargs in [dict(budget=4001,small_traffic=True),dict(repeat_cap=0),
                   dict(repeat_cap=1,permutation_seed=1),dict(repeat_cap=1,small_traffic=True)]:
        with pytest.raises(ValueError):
            Study(**kwargs)
    spent=sum(plan(bps,1,8000,attempt=j,study=Study(small_traffic=True))["alpha"]
              for j in range(1,201) for bps in (500,1000,2500,5000))
    assert .04998 < spent < .05


def test_blinded_offset_weak_reversed_and_sparse():
    from app.application.harness.canary_design import blinded_offset
    assert blinded_offset(1000,1000,7100,7200)==0
    assert blinded_offset(19,1000,0,12000)==0
    assert blinded_offset(1000,1000,3000,9000)==3
    assert blinded_offset(1000,1000,9000,3000)==-3


def test_blind_adjustment_invariant_to_assignment_and_suffix():
    from app.application.harness.canary_design import Study, cluster_test
    rows=list(small_effect_rows(1000,.6,.6))[:2400]
    history={r["subject"]:int(i%2==0) for i,r in enumerate(rows)}
    for i,r in enumerate(rows):
        r["elapsed"]=7900 if i%2==0 else 8000
    study=Study(permutation_seed=117,small_traffic=True,history=history,repeat_cap=1)
    d=plan(1000,1,8000,study=study)
    assert d["metric"]=="first_timely_success"
    def sample(items):
        return cluster_test(items,study,d,d["looks"][0],dict(turns=2400),0)
    initial=sample(rows)
    flipped=[dict(r,arm="A" if r["arm"]=="B" else "B") for r in rows]
    assert initial["coefficient"]==sample(flipped)["coefficient"]==1
    assert initial==sample(rows+flipped)
    assert initial["p_value"]==1 and not initial["significant"]


@pytest.mark.parametrize("seed,delta,reason",[(77,.12,"better"),(78,-.15,"worse"),(71,.05,"inconclusive")])
def test_small_traffic_read_only_advice(seed,delta,reason):
    from scripts.eval.canary_buyers import replay
    v=replay(500,delta,seed,small_traffic=True)
    assert v["can_operate"] is False and v["phase"]=="running"
    assert v["inference"]["reasons"]==[reason]
    assert v["inference"]["result"]["exposures"]<=4000
    assert "subject" not in json.dumps(v) and "permutation_seed" not in json.dumps(v)


def test_no_look_before_fixed_endpoint_and_no_extended_simulation():
    from app.application.harness.canary_design import Study
    from scripts.eval.canary_power import simulate
    rows=list(small_effect_rows(500,.6,.6))
    rows+=rows[:200]
    def read(batch):
        return analyze(batch,compare(batch,500),dict(bps=500,revision=1),"running","start",8000,
                       study=Study(small_traffic=True))
    assert not read(rows[:2399])["history"]
    assert read(rows[:2400])["history"]==read(rows[:3999])["history"]
    assert read(rows)["result"]["turns"]==4000
    assert read(rows+[rows[0]])["reasons"]==["budget_exceeded"]
    state=simulate(500,.9,.6,.65,500,521,fixed_only=True)
    assert state["budget"]==state["candidate"]["mean_deadline"]==4000
    assert state["candidate"]["mean_buyers"]<=4000
