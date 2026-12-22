"""按预先登记的买家指标检验按时成功率。只返回聚合证据和建议，不执行阶段变更。"""
from __future__ import annotations

import math
from statistics import NormalDist

from app.application.harness.canary_design import (
    PERMUTATIONS, SMALL_TRAFFIC_ALPHA, Study, cluster_test, forecast,
)
from app.application.harness.policy_canary import MAX_AGE, MAX_TURNS, MIN_BUYERS, STEPS

FAMILY_ALPHA = .05
# 每档首次运行独立分配，余下 0.2% 用于各档恢复。均分档为确认性阶段。
STAGE_ALPHA = (.0075, .003, .003, .0345)
GAIN_ALPHA = (.006, .0025, .0025, .027)
REFIT_TURNS = 1500
LOOK_TURNS = (2300, MAX_TURNS-50)
PILOT_TURNS = 500
INTERIM_SHARE = 1 / 43
INTERIM_FRACTION = .60
POWER = .80
UNIQUE_FRACTION = .90
TARGET = .05
MIN_GAIN = .02
NORMAL = NormalDist()


def _sample_size(effect, fraction, z):
    # 两组方差均按上限 1/4，带连续性校正。解 d = z·sqrt(s)/2 + s/2，s = 1/A + 1/B。
    root = 4 * effect / (math.sqrt(z*z + 8*effect) + z)
    effective = 1 / (root*root)
    return dict(A=math.ceil(effective / fraction), B=math.ceil(effective / (1-fraction)))


def horizon(unique, turns):
    # 只用入组数据。预留 100 人以减少低估到达率时的样本浪费。
    forecast = (LOOK_TURNS[-1]*unique + turns-1)//turns
    return min(3800, max(1000, forecast+100))


def _fixed_preview(rate, fraction, alpha, observed):
    """同一档的首曝规划，不读取组间效果，不对现有结果做第二次检验。"""
    n = max(observed, math.ceil(MAX_TURNS * rate))
    b = round(n*fraction)
    a = n-b
    mde = None
    if min(a,b) >= MIN_BUYERS:
        scale = 1/a + 1/b
        z = -NORMAL.inv_cdf(alpha*(1-INTERIM_SHARE)/2) + NORMAL.inv_cdf(POWER)
        mde = math.ceil((z*math.sqrt(scale) + scale)*100)/200
    return dict(turns=MAX_TURNS, A=a, B=b, alpha=alpha, mde=mde, target=TARGET,
                fits=mde is not None and mde<=TARGET)


def plan(bps, revision, slow_ms, *, attempt=None, pilot_unique=None, refit_unique=None,
         study: Study | None = None):
    if bps not in STEPS or revision < 1 or slow_ms <= 0:
        raise ValueError("无效的灰度统计计划")
    index = STEPS.index(bps)
    if attempt is None:
        # 离线单独读版本时按可能的重复次数保守估计。服务以完整审计记录为准。
        attempt = max(1, revision-index)
    if attempt < 1 or (pilot_unique is not None and not 1 <= pilot_unique <= PILOT_TURNS):
        raise ValueError("无效的运行次数或先导样本")
    reserve = (FAMILY_ALPHA - sum(STAGE_ALPHA)) / len(STEPS)
    small = study is not None and study.small_traffic
    profile = SMALL_TRAFFIC_ALPHA if small else STAGE_ALPHA
    alpha = profile[index] if attempt == 1 else reserve / (attempt * (attempt-1))
    if refit_unique is not None and (pilot_unique is None or
            not pilot_unique <= refit_unique <= pilot_unique + REFIT_TURNS-PILOT_TURNS):
        raise ValueError("二次规划的去重人数无效")
    gain_share = .5 if study else GAIN_ALPHA[index]/STAGE_ALPHA[index]
    fraction = bps / 10000
    turns = REFIT_TURNS if refit_unique is not None else PILOT_TURNS
    observed = refit_unique or pilot_unique or round(PILOT_TURNS*UNIQUE_FRACTION)
    ratio = observed/turns
    recent = ratio if refit_unique is None else (refit_unique-pilot_unique)/(REFIT_TURNS-PILOT_TURNS)
    # 旧实验仅展示新实验预算预测，不在相同数据上挑选检验。
    balanced_z = -NORMAL.inv_cdf(alpha*(1-INTERIM_SHARE)/2) + NORMAL.inv_cdf(POWER)
    proposal = forecast(_sample_size(TARGET, fraction, balanced_z), ratio, recent,
                        study.budget if study else MAX_TURNS)
    goal = horizon(observed,turns)
    caps = LOOK_TURNS
    if study:
        goal = proposal["buyers"]
        deadline = min(study.budget, proposal["estimated_turns"] or study.budget)
        caps = (math.ceil(deadline*INTERIM_FRACTION), deadline)
        ratio = proposal["rate"]
        if small:
            # 固定按回合查看，不能因不同买家较多而提前截断可用样本。
            goal = MAX_TURNS
            caps = (math.ceil(MAX_TURNS*INTERIM_FRACTION), MAX_TURNS)
    looks = []
    for number,(share,cap) in enumerate(zip((INTERIM_SHARE,1-INTERIM_SHARE),caps)):
        total = goal if number else math.ceil(goal*INTERIM_FRACTION)
        local = alpha*share
        # 分组人数仅用于规划，检验样本取触发时的实际分配前缀。
        expected = min(total, max(observed, math.ceil(cap*ratio)))
        b = min(max(1,round(expected*fraction)),max(1,expected-1))
        a = max(1,expected-b)
        looks.append(dict(required=dict(A=a,B=b),buyers=total,turns=cap,alpha=local,
                          gain_alpha=local*gain_share,loss_alpha=local*(1-gain_share)))
    scale = 1/a + 1/b
    z = -NORMAL.inv_cdf(looks[-1]["gain_alpha"]) + NORMAL.inv_cdf(POWER)
    mde = math.ceil((z * math.sqrt(scale) + scale) * 100) / 200
    targets = []
    for effect in (.02, .03, TARGET, .10):
        sizes = _sample_size(effect, fraction, z)
        targets.append(dict(effect=effect, required=sizes, fits=sizes["A"] <= a and sizes["B"] <= b))
    cluster = study is not None and study.permutation_seed is not None
    return dict(metric="buyer_mean" if cluster and study.repeat_cap>1 else "first_timely_success",
                method="buyer_permutation" if cluster else "fisher_balanced" if study else "fisher_weighted",
                bps=bps, balanced_plan=proposal, slow_ms=slow_ms,
                small_traffic=small, fixed_preview=_fixed_preview(proposal["rate"], fraction,
                    SMALL_TRAFFIC_ALPHA[index] if attempt==1 else alpha, observed),
                repeat_cap=study.repeat_cap if cluster else 1, cuped=cluster and bool(study.history),
                mde=mde, power=POWER, alpha=alpha, family_alpha=FAMILY_ALPHA,
                unique_fraction=ratio, pilot_turns=PILOT_TURNS, pilot_unique=pilot_unique,
                attempt=attempt, looks=looks, refit_turns=REFIT_TURNS, refit_unique=refit_unique,
                gain_share=gain_share,
                target=TARGET, min_gain=MIN_GAIN, targets=targets,
                max_turns=study.budget if study else MAX_TURNS, max_age_s=None if study else MAX_AGE,
                required=dict(A=a, B=b))


def fisher_p(na, nb, xa, xb, gain_share=.5):
    """固定边际下加权双侧 Fisher 检验，按预定方向份额校正含端点尾概率。"""
    total = xa + xb
    lo, hi = max(0, total-na), min(nb, total)
    weight = math.comb(nb, lo) * math.comb(na, total-lo)
    lower = upper = 0
    for k in range(lo, hi+1):
        if k <= xb:
            lower += weight
        if k >= xb:
            upper += weight
        if k < hi:
            weight = weight * (nb-k) * (total-k) // ((k+1)*(na-total+k+1))
    if not 0 < gain_share < 1:
        raise ValueError("方向份额必须在 0 与 1 之间")
    ways = math.comb(na+nb,total)
    return min(1.,max(1e-300,min((upper/ways)/gain_share,(lower/ways)/(1-gain_share))))


def _wilson(x, n, z):
    center = (x + z*z/2) / (n + z*z)
    radius = z * math.sqrt(x*(1-x/n) + z*z/4) / (n + z*z)
    return max(0., center-radius), min(1., center+radius)


def estimate(na, nb, xa, xb, alpha, gain_share=.5):
    """Fisher 判显著，Newcombe 近似区间展示绝对差值的不确定性。"""
    ra, rb = xa/na, xb/nb
    delta = (xb*na - xa*nb) / (na*nb)
    # 差值下限用改善方向的尾预算，上限用退化方向的尾预算。
    lower_z = -NORMAL.inv_cdf(alpha*gain_share)
    upper_z = -NORMAL.inv_cdf(alpha*(1-gain_share))
    ua = _wilson(xa, na, lower_z)[1]
    lb = _wilson(xb, nb, lower_z)[0]
    la = _wilson(xa, na, upper_z)[0]
    ub = _wilson(xb, nb, upper_z)[1]
    low = max(-1., delta - math.hypot(ua-ra, rb-lb))
    high = min(1., delta + math.hypot(ra-la, ub-rb))
    p = fisher_p(na, nb, xa, xb, gain_share)
    return dict(A=ra, B=rb, difference=delta, low=low, high=high, p_value=p, p_upper=p,
                significant=p <= alpha)


def _prefixes(rows, looks):
    """在预先规定的买家数或回合数首次满足时截取，不以成功率、结算顺序决定停点。"""
    groups = {"A": [], "B": []}
    seen = set()
    prefixes = []
    for i,row in enumerate(rows,1):
        if row["subject"] not in seen:
            groups[row["arm"]].append(row)
            seen.add(row["subject"])
        look = looks[len(prefixes)]
        if i >= REFIT_TURNS and (i >= look["turns"] or len(seen) >= look["buyers"]):
            prefixes.append(dict(turns=i,required={k:len(v) for k,v in groups.items()}))
            if len(prefixes)==len(looks):
                break
    return groups,prefixes


def _test(groups, design, look, prefix):
    def count(group):
        return sum(r["status"] == "success" and r["elapsed"] < design["slow_ms"] for r in group)

    a,b = (groups[k][:prefix["required"][k]] for k in ("A","B"))
    result = estimate(len(a),len(b),count(a),count(b),look["alpha"],design["gain_share"])
    return dict(result,alpha=look["alpha"],**prefix)


def analyze(rows, stats, stage, phase, reason, slow_ms, *, study: Study | None = None):
    """rows 为同一运行版本按分配顺序读取的曝光。无论结算次序或后续刷新，样本只取固定前缀。"""
    if phase == "draft":
        return None
    pilot = len({row["subject"] for row in rows[:PILOT_TURNS]}) if len(rows)>=PILOT_TURNS else None
    refit = len({row["subject"] for row in rows[:REFIT_TURNS]}) if len(rows)>=REFIT_TURNS else None
    design = plan(stage["bps"],stage["revision"],slow_ms,attempt=dict(stage).get("attempt"),
                  pilot_unique=pilot,refit_unique=refit,study=study)
    deadline = design["looks"][-1]["turns"]
    groups,prefixes = _prefixes(rows,design["looks"])
    used = {arm: len(group) for arm, group in groups.items()}
    result = None
    history = []

    def advice(decision, *reasons):
        return dict(plan=design, used=used, result=result, history=history, decision=decision, reasons=list(reasons),
                    buyers_left=0 if len(prefixes)==2 else design["looks"][-1]["buyers"]-sum(used.values()),
                    deadline_left=max(0,deadline-len(rows)),
                    turns_left=max(0, design["max_turns"]-len(rows)))

    if phase == "rolled_back":
        return advice("hold", reason)
    if stats["trips"]:
        return advice("rollback", *stats["trips"])
    if phase != "running":
        return advice("hold", reason)
    blocked = stats["blocked"]
    if any(r["tokens"] is None and r["status"] not in (None, "cancelled") for r in rows):
        return advice("hold", "usage_unknown")
    if study and len(rows)>study.budget:
        return advice("hold","budget_exceeded")
    if study:
        arms = {}
        if any(arms.setdefault(r["subject"], r["arm"]) != r["arm"] for r in rows):
            return advice("hold","invalid_group")
    # 即使剩余每次都是缺少的独立买家也无法达标，提前提示停止，无额外显著性查看。
    if (study and len(rows)>=REFIT_TURNS and len(rows)<deadline and
            sum(max(0, MIN_BUYERS-n) for n in used.values()) > deadline-len(rows)):
        return advice("hold","futile")
    if len(rows)>=deadline and min(used.values())<MIN_BUYERS:
        return advice("hold","unreachable")
    if "pending" in blocked:
        return advice("observe", *blocked)
    # 每次读取重放相同的两个前缀。漏看期中时也只取首次越界，不择优取 p 值。
    for index,look in enumerate(design["looks"]):
        if len(prefixes)<=index:
            progress = "collecting" if not history else "interim_skipped" if history[0].get("skipped") else "continue_sampling"
            return advice("observe",progress,*blocked)
        prefix = prefixes[index]
        need = prefix["required"]
        resolution = design["method"]=="buyer_permutation" and look["alpha"] < 2/(PERMUTATIONS+1)
        if min(need.values()) < MIN_BUYERS or resolution:
            if index==0:
                history.append(dict(skipped=True,resolution=resolution,alpha=look["alpha"],**prefix))
                continue
            return advice("hold","resolution" if resolution else "unreachable")
        if blocked:
            return advice("hold", *blocked)
        if design["method"]=="buyer_permutation":
            sample = cluster_test(rows,study,design,look,prefix,index)
        else:
            sample = _test(groups,design,look,prefix)
        history.append(sample)
        if sample["significant"] or index==1:
            if not sample.get("treated") and not any(r["limited"] for r in groups["B"][:need["B"]]):
                return advice("hold", "untreated")
            result = sample
            break
    if not result["significant"]:
        if result["high"] < design["target"]:
            return advice("hold", "below_target")
        return advice("hold", "inconclusive")
    if design["small_traffic"] and result["difference"]*(result["B"]-result["A"]) <= 0:
        return advice("hold", "direction_conflict")
    if result["difference"] < 0:
        return advice("rollback", "worse")
    if result["low"] <= 0 or result["B"] <= result["A"]:
        return advice("hold", "uncertain")
    if result["difference"] < design["min_gain"]:
        return advice("hold", "marginal")
    if stage["bps"] == STEPS[-1]:
        return advice("hold", "ceiling")
    return advice("advance", "better")
