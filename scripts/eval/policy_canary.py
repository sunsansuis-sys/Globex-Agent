"""隔离灰度演练或计算 release 证据指纹。没有生产发布权限。"""
import argparse
import asyncio
import json
from pathlib import Path
from random import Random
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from app.application.harness.policy_canary import STEPS, cohort, release_fingerprint
from app.application.harness.resource_learning import digest
from app.infrastructure.policy_canary import CanaryStore, OnlineCanary
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json
from scripts.eval.critical_path import run_turn
from scripts.eval.resource_learning import LATENCY


def fixture(path):
    store = CanaryStore(path,"demo",digest("isolated"),"normal_low")
    # 独立空库使用固定盐以便复现实验。真实服务仅用随机盐。
    with sqlite3.connect(path) as db:
        db.execute("UPDATE experiments SET salt=? WHERE id='demo'", (b"isolated-demo",))
    db.close()
    return store


def feedback(ms=100, tokens=200, status="success"):
    return dict(status=status, elapsed_ms=ms, input_tokens=tokens, output_tokens=0,
                usage_complete=tokens is not None)


def synthetic_rows(case):
    """固定合成首曝与故障，直接回放统计快照。实际分配、结算和熔断由 simulate 单独覆盖。"""
    rng = Random(20261217)
    rows = []
    for i in range(3200):
        subject, bucket = cohort(b"isolated-demo", "demo", f"synthetic-owner-{i}")
        arm = "B" if bucket < (1500 if case == "imbalance" else 500) else "A"
        probability = .60 if arm == "A" or case == "null" else .35 if case == "harm" else .85
        rows.append(dict(subject=subject, arm=arm, status="success", tokens=200,
                         elapsed=7900 if rng.random() < probability else 8000, limited=arm == "B"))
    if case == "frequent":
        buyer = next(r for r in rows if r["arm"] == "B")
        rows.extend(dict(buyer, elapsed=8000) for _ in range(750))
    elif case == "pending":
        rows[0].update(status=None, elapsed=None, tokens=None, limited=None)
    elif case == "missing":
        rows[0]["tokens"] = None
    return rows


def replay_analysis(path, out):
    snapshots = {}
    expected = dict(null="observe", gain="advance", harm="rollback", frequent="advance",
                    imbalance="rollback", pending="observe", missing="hold")
    with (out/"analysis.jsonl").open("x", encoding="utf8") as log:
        for case, decision in expected.items():
            store = fixture(path/(case+".sqlite3"))
            store.action(0, "start", "simulation")
            rows = synthetic_rows(case)
            # 仅写进独立临时库，模拟读取到异常数据时的保护，不绕开真实服务的结算保护。
            with store._write() as db:
                db.executemany("""INSERT INTO turns VALUES(:request,'demo',1,:subject,:arm,
                    :status,:elapsed,:tokens,:limited,0)""", (dict(r, request=i) for i,r in enumerate(rows)))
            for i,row in enumerate(rows):
                print(json.dumps(dict(case=case, index=i, **row)),file=log)
            state = store.snapshot()
            assert state["inference"]["decision"] == decision and state["revision"] == 1
            snapshots[case] = state
    assert snapshots["frequent"]["inference"]["result"] == snapshots["gain"]["inference"]["result"]
    write_json(out/"analysis.json", snapshots)
    return {case:s["inference"]["decision"] for case,s in snapshots.items()}


def small_effect_rows(bps, rate_a, rate_b):
    """分桶沿用固定盐，组内按预设比例构造边界样本。功效另用独立二项枚举评估。"""
    counts = dict(A=0, B=0)
    for i in range(3800):
        subject, bucket = cohort(b"isolated-demo", "demo", f"synthetic-owner-{i}")
        arm = "B" if bucket < bps else "A"
        rate = rate_b if arm == "B" else rate_a
        n = counts[arm]
        counts[arm] += 1
        timely = round((n+1)*rate) > round(n*rate)
        yield dict(subject=subject, arm=arm, status="success", tokens=200,
                   elapsed=7900 if timely else 8000, limited=arm == "B")


def replay_small_effects(path, out):
    cases = {"five":(2500,.90,.95,"better"), "marginal":(2500,.985,1.,"marginal"),
             "balanced":(5000,.60,.65,"ceiling"), "three":(5000,.60,.63,"inconclusive"),
             "flat":(5000,.60,.60,"below_target"), "loss":(5000,.65,.60,"worse")}
    cases["repeat"] = (5000,.60,.65,"ceiling")
    views = {}
    sequence = {}
    with (out/"small.jsonl").open("x",encoding="utf8") as log:
        for name,(target,a,b,reason) in cases.items():
            store = fixture(path/(name+".sqlite3"))
            version = 0
            for bps in STEPS:
                version = store.action(version,"advance" if version else "start","simulation")
                rows = list(small_effect_rows(bps,a,b)) if bps==target else list(small_effect_rows(bps,.60,.60))[:600]
                if name=="repeat" and bps==target:
                    # 每五次曝光一次重复，固定一个高频买家，不能重复计入首曝成功数。
                    unique=iter(rows)
                    rows=[dict(rows[0], elapsed=8000) if i%5==4 else next(unique) for i in range(4000)]
                start = 0
                checkpoints = (499,500,1499,1500,2300,3949,3950,len(rows)) if bps==target and name=="repeat" else (len(rows),)
                for end in checkpoints:
                    with store._write() as db:
                        db.executemany("""INSERT INTO turns VALUES(:request,'demo',:version,:subject,:arm,
                            :status,:elapsed,:tokens,:limited,0)""",
                            (dict(row,request=f"{version}-{i}",version=version)
                             for i,row in enumerate(rows[start:end],start)))
                    if len(checkpoints)>1:
                        sequence[str(end)] = store.snapshot()
                    start = end
                if bps == target:
                    break
            for i,row in enumerate(rows):
                print(json.dumps(dict(case=name,index=i,**row)),file=log)
            views[name] = store.snapshot()
            assert views[name]["inference"]["reasons"] == [reason]
    assert sequence["2300"]["inference"]["reasons"]==["continue_sampling"]
    assert sequence["3949"]["inference"]["result"] is None
    assert sequence["3950"]["inference"]["result"]==sequence["4000"]["inference"]["result"]
    write_json(out/"sequence.json",sequence)
    write_json(out/"small.json",views)
    return {name:v["inference"]["decision"] for name,v in views.items()}


def simulate(path, out):
    store = fixture(path)
    peer = CanaryStore(path,"demo",digest("isolated"),"normal_low")
    views = []
    rev = 0
    with (out/"exposures.jsonl").open("x", encoding="utf8") as log:
        for bps, count in zip(STEPS,(500,300,140,70)):
            rev = store.action(rev, "start" if not rev else "advance", "simulation")
            for i in range(count):
                visitor = f"synthetic-owner-{i}"
                assignment = peer.assign(visitor, 2)
                limited = assignment.arm=="B" and i%2==0
                row = feedback(100+i%17-(3 if limited else 0), 180+i%9)
                store.settle(assignment,row,limited,False)
                print(json.dumps(dict(stage=rev,index=i,arm=assignment.arm,limited=limited,**row)),file=log)
            state = peer.snapshot()
            assert state["bps"]==bps and not state["stats"]["trips"] and not state["stats"]["blocked"]
            views.append(state)
        rev = peer.action(rev,"pause","simulation")
        assert store.assign("synthetic-owner-6",2) is None
        views.append(store.snapshot())
        rev = store.action(rev,"resume","simulation")
        sample = peer.assign("synthetic-owner-6",2)
        assert sample.arm=="B"
        peer.settle(sample,feedback(status="error"),False,False)
        views.append(store.snapshot())
        assert views[-1]["phase"]=="rolled_back" and store.assign("synthetic-owner-6",2) is None
    return views


async def run(output):
    out = assert_output_path(output)
    out.mkdir(parents=True)
    source = source_manifest()
    write_json(out/"source.json", source)
    with TemporaryDirectory() as temp:
        path = Path(temp)
        recommendations = await asyncio.to_thread(replay_analysis,path,out)
        small = await asyncio.to_thread(replay_small_effects,path,out)
        states = await asyncio.to_thread(simulate,path/"experiment.sqlite3",out)
        write_json(out/"states.json",states)
        store = fixture(path/"business.sqlite3")
        store.action(0,"start","simulation")
        # 隔离夹具用 0 模拟无剩余额度，强制覆盖真实串行回退分支。
        canary = OnlineCanary(store, SimpleNamespace(canary_limits=lambda:("normal_low",0)))
        decisions = []
        for i in (0,6):
            row = await run_turn(True,policy=LATENCY,delay=.001,number=i,canary=canary)
            events = row["latency"]["parallel_control"]["decisions"]
            decisions.append(dict(result=row["result"], decisions=[e["reason"] for e in events]))
        assert decisions[0]["result"]==decisions[1]["result"]
        assert "canary_cap" not in decisions[0]["decisions"] and "canary_cap" in decisions[1]["decisions"]
        write_json(out/"business.json",dict(decisions=decisions,state=store.snapshot()))
    if source_manifest()!=source:
        raise ValueError("源码已变化")
    report = dict(source=source["sha256"], synthetic=True, published=False, benefit_confirmed=False,
                  stages=[dict(target=v["bps"],buyers=v["stats"]["B"]["buyers"]) for v in states[:4]],
                  final=states[-1]["reason"], recommendations=recommendations, small=small)
    write_json(out/"summary.json",report)
    print(json.dumps(report))


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--output",type=Path)
    group.add_argument("--release-fingerprint",type=Path)
    args = parser.parse_args()
    if args.output:
        asyncio.run(run(args.output))
    else:
        print(release_fingerprint(args.release_fingerprint))
