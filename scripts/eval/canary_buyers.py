"""隔离回放。每人连续两次曝光，实验前标记在分组前生成，同一买家两次结果相关。"""
import argparse
from pathlib import Path

import numpy as np

from app.application.harness.canary_design import MAX_STUDY_TURNS, Study, blinded_offset, permutation_p
from app.application.harness.canary_inference import analyze, plan
from app.application.harness.policy_canary import MIN_BUYERS, compare
from scripts.eval.canary_power import fisher_hits
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json


def population(rng, n, bps, delta, strength=.25):
    x = rng.integers(2, size=n)
    arm = rng.random(n) < bps/10000
    prob = .6 + (2*x-1)*strength + delta*arm
    return x, arm, rng.random((2, n)) < prob


def replay(bps, delta, seed, *, extended=False, adjusted=True, small_traffic=False, strength=.25, repeat_cap=3):
    if extended and small_traffic:
        raise ValueError("固定预算不允许扩容")
    rng = np.random.default_rng(seed)
    stage = dict(bps=bps, revision=1, attempt=1)
    budget = MAX_STUDY_TURNS if extended else 4000
    size = plan(bps, 1, 8000, study=Study(budget))["balanced_plan"]["buyers"] if extended else 2000
    x, arm, outcomes = population(rng, size, bps, delta, strength)
    history = {str(i):int(value) for i,value in enumerate(x)} if adjusted else {}
    study = Study(budget) if extended else Study(budget, seed+10000, history,
                                                small_traffic=small_traffic, repeat_cap=repeat_cap)
    rows = [dict(subject=str(i), arm="B" if arm[i] else "A", limited=bool(arm[i]),
                 status="success", elapsed=7900 if hit else 8000, tokens=200)
            for i, pair in enumerate(outcomes.T) for hit in pair]
    stats = compare(rows, bps)
    info = analyze(rows, stats, stage, "running", "start", 8000, study=study)
    return dict(experiment="offline", context="normal_low", contract="0"*64, phase="running",
                revision=1, measured_revision=1, target=bps, bps=bps, events=[], can_operate=False,
                failed=False, stats=stats, inference=info)


def cluster_power(bps, delta, trials, seed, strength=.25, *, small_traffic=False):
    rng = np.random.default_rng(seed)
    study = Study(permutation_seed=seed, small_traffic=small_traffic)
    design = plan(bps, 1, 8000, pilot_unique=250, refit_unique=750, study=study)
    # 相同的两次查看及同一批人，单独比较统计量。只统计拒绝，不模拟运营和人工决策。
    decisions = {name:np.zeros(trials, dtype=int) for name in ("first","cluster","cuped")}
    if small_traffic:
        decisions["blind"] = np.zeros(trials, dtype=int)
    unadjusted = 0
    counts = np.empty((2,4,trials), dtype=int)
    for t in range(trials):
        x, arm, hits = population(rng, 2000, bps, delta, strength)
        score = hits.sum(axis=0)*6
        for j, look in enumerate(design["looks"]):
            n = min(look["turns"]//2, look["buyers"])
            mask = arm[:n]
            b = int(mask.sum())
            counts[j,:,t] = n-b, b, hits[0,:n][~mask].sum(), hits[0,:n][mask].sum()
            if min(n-b,b)<MIN_BUYERS:
                continue
            variants = {"cluster":score, "cuped":score-6*x+3}
            if small_traffic:
                # 只用当前前缀的盲态合并值，不用实验组标签、事后回访或终检结果。
                n1 = int(x[:n].sum())
                total1 = int(score[:n]@x[:n])
                offset = blinded_offset(n-n1, n1, int(score[:n].sum())-total1, total1)
                variants["blind"] = score-offset*(2*x-1)
                unadjusted += int(j==1 and offset==0)
            cache = {}
            for key, values in variants.items():
                if decisions[key][t]:
                    continue
                scores = values[:n]
                total_b = int(scores[mask].sum())
                token = scores.tobytes()
                if token not in cache:
                    cache[token] = permutation_p(scores, b, total_b, [j,1,bps,seed,t],
                                                 look["alpha"], decision_only=True)
                p = cache[token]
                if p is not None and p<=look["alpha"]:
                    decisions[key][t] = 1 if total_b*n > b*scores.sum() else -1
    for j, look in enumerate(design["looks"]):
        a,b,x,y = counts[j]
        active = (decisions["first"]==0) & (np.minimum(a,b)>=MIN_BUYERS)
        decisions["first"][active] = fisher_hits(a[active], b[active], x[active], y[active],
                                                  look["gain_alpha"], look["loss_alpha"])
    result = dict(bps=bps, delta=delta, trials=trials, seed=seed, strength=strength)
    if small_traffic:
        result.update(alpha=design["alpha"], budget=study.budget, final_zero_offset=unadjusted)
    for name, values in decisions.items():
        result[name] = dict(up=int((values>0).sum()), down=int((values<0).sum()),
                            rejection=float((values!=0).mean()))
    return result


def run(output, trials, *, small_traffic=False):
    out = assert_output_path(output)
    out.mkdir(parents=True)
    source = source_manifest()
    write_json(out/"source.json", source)
    if small_traffic:
        demos = {name:replay(bps, delta, seed, small_traffic=True, **opts)
                 for name,bps,delta,seed,opts in (
                     ("small",500,.05,71,{}), ("loss",500,-.05,72,{}),
                     ("weak",1000,.05,73,dict(strength=0)), ("first",1000,.05,74,dict(repeat_cap=1)),
                     ("raw",2500,.05,75,dict(adjusted=False)), ("flat",500,0,76,{}),
                     ("gain",500,.12,77,{}), ("harm",500,-.15,78,{}))}
    else:
        demos = {"small":replay(500, .05, 71, extended=True), "loss":replay(500, -.05, 72, extended=True),
                 "repeat":replay(5000, .05, 53), "raw":replay(5000, .05, 53, adjusted=False),
                 "flat":replay(5000, 0, 107), "harm":replay(5000, -.05, 86)}
    write_json(out/"views.json", demos)
    records = []
    grid = [(.05,.25),(-.05,.25),(0,.25),(.05,0)]
    if small_traffic:
        grid.extend([(-.05,0),(.05,.34),(-.05,.34)])
    for bps in ((500,1000,2500) if small_traffic else (500,5000)):
        for i, (delta, strength) in enumerate(grid):
            row = cluster_power(bps, delta, trials, 230170+bps+i, strength, small_traffic=small_traffic)
            print(row, flush=True)
            records.append(row)
    write_json(out/"buyers.json", records)
    if source != source_manifest():
        raise ValueError("评测期间源码改变")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=1000)
    parser.add_argument("--small-traffic", action="store_true", help="仅回放小流量优先的固定预算方案")
    args = parser.parse_args()
    run(args.output, args.trials, small_traffic=args.small_traffic)


