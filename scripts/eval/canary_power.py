"""用同一批独立买家比较两版序贯功效，保留定额精确枚举工具，不连接服务、不读取真实买家。"""
import argparse
from functools import lru_cache
import math
from pathlib import Path

from app.application.harness.canary_design import MAX_STUDY_TURNS, Study
from app.application.harness.canary_inference import (plan, horizon, LOOK_TURNS, PILOT_TURNS, REFIT_TURNS, INTERIM_FRACTION)
from app.application.harness.policy_canary import STEPS, MIN_BUYERS
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json


def _coefficients(n):
    values = [1]
    for k in range(n):
        values.append(values[-1] * (n-k) // (k+1))
    return values


def critical_counts(na, nb, alpha):
    """每个 A 成功数对应的最小显著 B 成功数。独立按组合数累加上尾，反转成功与失败得到下尾。"""
    a, b, totals = map(_coefficients, (na, nb, na+nb))
    cuts = [nb+1] * (na+1)
    for total, ways in enumerate(totals):
        tail = 0
        for y in range(min(nb,total), max(0,total-na)-1, -1):
            x = total-y
            tail += a[x] * b[y]
            if 2*tail / ways > alpha:
                break
            cuts[x] = min(cuts[x], y)
    return cuts


def _pmf(n, q):
    def log_prob(i):
        return (math.lgamma(n+1) - math.lgamma(i+1) - math.lgamma(n-i+1)
                + i*math.log(q) + (n-i)*math.log1p(-q))
    values = [math.exp(log_prob(i)) for i in range(n+1)]
    assert abs(math.fsum(values)-1) < 1e-8
    return values


def power(cuts, nb, a, b):
    left = _pmf(len(cuts)-1, a)
    right = _pmf(nb, b)
    tails = [0.] * (nb+2)
    for i in range(nb,-1,-1):
        tails[i] = tails[i+1] + right[i]
    return math.fsum(prob*tails[cut] for prob,cut in zip(left,cuts))


def sequential_bounds(early, final, a, b):
    """不假设两次查看独立。以终检命中事件减去可能被期中反向截停的概率作为下界。"""
    def tails(boundary):
        cuts, nb, coverage = boundary
        return power(cuts,nb,a,b),power(cuts,nb,1-a,1-b),coverage

    ep,en,qe = tails(early)
    fp,fn,qf = tails(final)
    # 未收齐终检而收齐期中的情形只能在期中检出。假设入组与结果独立。
    lower = max(ep, fp-en)
    upper = min(1., ep+fp)
    return dict(early_positive=ep, early_negative=en, final_positive=fp, final_negative=fn,
                positive_lower=lower, positive_upper=upper, fill_probability=qf,
                interim_fill_probability=qe, with_fill_lower=qf*lower+(qe-qf)*ep,
                with_fill_upper=qf*upper+(qe-qf)*ep, rejection_upper=min(1.,ep+en+fp+fn))


# 以下向量化仅用于离线模拟。线上仍用整数权重计算 Fisher 概率。
@lru_cache(maxsize=1)
def _log_factorials():
    import numpy as np
    return np.array([math.lgamma(i+1) for i in range(MAX_STUDY_TURNS+1)])


def fisher_hits(a,b,x,y,up,down):
    import numpy as np
    lf = _log_factorials()
    gain = y*a > x*b
    total = np.where(gain,x+y,a+b-x-y)
    k = np.where(gain,y,b-y)
    limit = np.where(gain,up,down)

    def choose(n,r):
        return lf[n]-lf[r]-lf[n-r]

    mass = np.exp(choose(b,k)+choose(a,total-k)-choose(a+b,total))
    tail = mass.copy()
    # 越过阈值即排除，剩余项的几何上界也低于阈值即接受。
    pending = np.flatnonzero(tail <= limit)
    while pending.size:
        i=pending
        r=k[i]
        t=total[i]-r
        ratio=(b[i]-r)*t/((r+1)*(a[i]-t+1))
        i=i[ratio>0]
        ratio=ratio[ratio>0]
        keep=(limit[i]-tail[i])*(1-ratio) < mass[i]*ratio
        i=i[keep]
        k[i]+=1
        mass[i]*=ratio[keep]
        tail[i]+=mass[i]
        pending=i[tail[i]<=limit[i]]
    return np.where(tail<=limit,np.where(gain,1,-1),0)


def _paired_counts(rng, sizes, rate):
    """同一组各查看节点按人数排序，共用嵌套样本；两个方案的差异不来自另抽结果。"""
    import numpy as np
    values=np.stack(sizes)
    order=np.argsort(values,axis=0)
    added=np.diff(np.take_along_axis(values,order,axis=0),axis=0,prepend=0)
    counts=rng.binomial(added,rate).cumsum(axis=0)
    return np.take_along_axis(counts,np.argsort(order,axis=0),axis=0)


def simulate(bps, q, a, b, trials, seed, *, later=None, attempt=1, fixed_only=False):
    """共用入组、分桶和结果流。固定预算模式不生成任何扩容样本。"""
    import numpy as np
    rng = np.random.default_rng(seed)
    later = q if later is None else later
    first = 1 + rng.binomial(PILOT_TURNS-1, q, trials)
    second = first + rng.binomial(REFIT_TURNS-PILOT_TURNS, later, trials)
    rate = np.minimum(second/REFIT_TURNS, (second-first)/(REFIT_TURNS-PILOT_TURNS))
    candidate = Study(small_traffic=True) if fixed_only else Study(MAX_STUDY_TURNS)
    designs = [plan(bps, 1, 8000, attempt=attempt, study=s) for s in (None, Study(), candidate)]
    targets = [np.array([horizon(i, REFIT_TURNS) for i in range(REFIT_TURNS+1)])[second]]
    deadlines = [np.full(trials, LOOK_TURNS[-1])]
    for design in designs[1:]:
        if design["small_traffic"]:
            targets.append(np.full(trials, design["looks"][-1]["buyers"]))
            deadlines.append(np.full(trials, design["looks"][-1]["turns"]))
            continue
        goal = design["balanced_plan"]["buyers"]
        targets.append(np.full(trials, goal))
        need = np.divide(goal, .95*rate, out=np.full(trials, np.inf), where=rate>0)
        deadlines.append(np.minimum(design["max_turns"], np.ceil(need)).astype(int))
    caps = []
    for i, last in enumerate(deadlines):
        early = np.ceil(last*INTERIM_FRACTION).astype(int) if i else np.full(trials, LOOK_TURNS[0])
        caps.extend([early, last])
    arrivals = _paired_counts(rng, [x-REFIT_TURNS for x in caps], later) + second
    sizes = []
    for i, goal in enumerate(targets):
        sizes.extend([np.minimum(arrivals[2*i], np.maximum(second, np.ceil(goal*INTERIM_FRACTION).astype(int))),
                      np.minimum(arrivals[2*i+1], goal)])
    arms_b = _paired_counts(rng, sizes, bps/10000)
    arms_a = np.asarray(sizes) - arms_b
    xs = _paired_counts(rng, arms_a, a)
    ys = _paired_counts(rng, arms_b, b)
    summary = {}
    hits = []
    for k, name in enumerate(("baseline", "fixed", "candidate")):
        decision = np.zeros(trials, dtype=int)
        for j, look in enumerate(designs[k]["looks"]):
            i = 2*k+j
            na, nb = arms_a[i], arms_b[i]
            active = (np.minimum(na, nb)>=MIN_BUYERS) & (decision==0)
            decision[active] = fisher_hits(na[active], nb[active], xs[i,active], ys[i,active],
                                           look["gain_alpha"], look["loss_alpha"])
            if j == 0:
                stopped = int((decision!=0).sum())
        summary[name] = dict(interim_stop=stopped, positive=float((decision>0).mean()),
                             negative=float((decision<0).mean()), rejection=float((decision!=0).mean()),
                             mean_buyers=float(sizes[i].mean()), mean_deadline=float(deadlines[k].mean()),
                             reached=float((sizes[i]>=targets[k]).mean()))
        hits.append((decision == np.sign(b-a)) if a!=b else (decision!=0))
    if fixed_only:
        if max(int(c.max()) for c in caps)>candidate.budget:
            raise ValueError("固定预算回放越界")
        for name, prior in zip(("baseline", "fixed"), hits[:2]):
            change = hits[2].astype(int)-prior.astype(int)
            summary[name]["paired_gain"] = float(change.mean())
            summary[name]["paired_se"] = float(change.std(ddof=1)/math.sqrt(trials))
    return dict(bps=bps, q=q, later=later, a=a, b=b, trials=trials, seed=seed, attempt=attempt,
                budget=candidate.budget, **summary)


def evaluate(trials=50000, *, fixed_only=False):
    scenarios = [(q, q, .60, b) for q in (.9, .8, .75, .5, .3) for b in (.65, .55, .60)]
    scenarios += [(.9, .60, .60, b) for b in (.65, .55, .60)]
    scenarios += [(.9, .9, .5, b) for b in (.55, .45, .5)]
    for bps in STEPS:
        for i, (q, later, a, b) in enumerate(scenarios):
            yield simulate(bps, q, a, b, trials, 20261218+bps+i, later=later, fixed_only=fixed_only)


def run(output, *, fixed_only=False):
    out = assert_output_path(output)
    out.mkdir(parents=True)
    source = source_manifest()
    write_json(out/"source.json", source)
    records = []
    for row in evaluate(fixed_only=fixed_only):
        records.append(row)
        key = "positive" if row["b"]>row["a"] else "negative" if row["b"]<row["a"] else "rejection"
        print(row["bps"], row["q"], row["later"], row["a"], row["b"],
              *(row[m][key] for m in ("baseline", "fixed", "candidate")), flush=True)
    write_json(out/"power.json", records)
    if source != source_manifest():
        raise ValueError("评测期间源码改变")
    for r in records:
        candidate = r["candidate"]
        if r["a"] == r["b"]:
            alpha = plan(r["bps"], 1, 8000, study=Study(small_traffic=fixed_only))["alpha"]
            if candidate["rejection"] > alpha+4*math.sqrt(alpha*(1-alpha)/r["trials"]):
                raise ValueError("零效应误报率超过离线容差")
        elif fixed_only:
            if r["bps"] != STEPS[-1] and r["q"]==r["later"]==.9 and r["a"]==.6:
                if any(r[k]["paired_gain"] <= 3*r[k]["paired_se"] for k in ("baseline","fixed")):
                    raise ValueError("小流量双向检出改善未超过三倍配对标准误")
        else:
            detection = candidate["positive" if r["b"]>r["a"] else "negative"]
            if detection-1.96*math.sqrt(detection*(1-detection)/r["trials"]) <= .80:
                raise ValueError("扩容设计的双向功效未过 80% 离线门槛")


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--fixed-only", action="store_true", help="与两个原方案同限 4000 回合")
    args = parser.parse_args()
    run(args.output, fixed_only=args.fixed_only)
