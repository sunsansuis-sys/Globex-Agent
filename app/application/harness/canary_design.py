"""新实验的离线设计。历史协变量、主指标和预算都必须在分桶前确定。"""
from dataclasses import dataclass, field
import math
from statistics import NormalDist, variance
from types import MappingProxyType
from typing import Mapping

from app.application.harness.policy_canary import MAX_TURNS, MIN_BUYERS

MAX_STUDY_TURNS = 100_000
PERMUTATIONS = 65_535
REPEAT_CAP = 3
# 仅限预先选定的独立实验，全档合计 4.8%，另外 0.2% 仍留给重启。
SMALL_TRAFFIC_ALPHA = (.016, .011, .009, .012)


@dataclass(frozen=True)
class Study:
    """仅供独立回放。传入事先随机生成的独立种子即选定买家均值为唯一主指标。"""
    budget: int = MAX_TURNS
    permutation_seed: int | None = None
    # 独立实验前窗口内的按时成功标记。缺测按中性值处理，禁止用实验内首曝补值。
    history: Mapping[str, int] = field(default_factory=dict, repr=False)
    small_traffic: bool = False
    repeat_cap: int = REPEAT_CAP

    def __post_init__(self):
        if type(self.budget) is not int or not MAX_TURNS <= self.budget <= MAX_STUDY_TURNS:
            raise ValueError("离线回放预算越界")
        seed = self.permutation_seed
        if type(self.small_traffic) is not bool or (self.small_traffic and self.budget != MAX_TURNS):
            raise ValueError("小流量方案仅允许固定 4000 回合预算")
        if type(self.repeat_cap) is not int or (self.repeat_cap != REPEAT_CAP and
                not (self.small_traffic and seed is not None and self.repeat_cap == 1)):
            raise ValueError("仅固定预算置换方案可选首曝或前三次均值")
        if seed is not None and (type(seed) is not int or seed < 0):
            raise ValueError("置换种子无效")
        values = dict(self.history)
        if (values and seed is None) or any(type(x) is not int or x not in (0, 1) for x in values.values()):
            raise ValueError("实验前协变量仅适用于买家置换检验，取值必须为 0 或 1")
        object.__setattr__(self, "history", MappingProxyType(values))


def forecast(sizes, ratio, recent, budget):
    # 在保守二项样本量上另留 10% 分桶余量。近窗掉速时下调预计到达率，期限不随检验结果延长。
    buyers = (11 * sum(sizes.values()) + 9) // 10
    rate = min(ratio, recent)
    turns = math.ceil(buyers / (.95 * rate)) if rate else None
    return dict(buyers=buyers, estimated_turns=turns, rate=rate,
                fits=turns is not None and turns <= budget, budget=budget)


def blinded_offset(n0, n1, total0, total1):
    """不接收分组。两类历史标记的合并均值差收缩后，以 1/12 为单位居中调整。

    样本稀疏或差异未超过两倍保守标准误时不调整。规则只用当前查看前缀，
    对任意 A/B 置换不变。缺标记的买家保留原分值。
    """
    if min(n0, n1) < MIN_BUYERS:
        return 0
    difference = total1/n1 - total0/n0
    if abs(difference) <= 12 * math.sqrt(1/n0 + 1/n1):
        return 0
    return round(difference / (2 * (1 + MIN_BUYERS*(1/n0 + 1/n1))))


def draws(alpha):
    # 只由预注册的查看预算决定精度。较严的期中及重启边界采用更多抽样。
    return PERMUTATIONS if alpha < .003 else 8191


def permutation_p(scores, n_b, observed, seed, alpha, *, decision_only=False):
    """固定组人数，在整数分值直方图上抽取整名买家。含并列和观测本身，避免零 p 值。"""
    import numpy as np

    levels, counts = np.unique(scores, return_counts=True)
    if len(levels) == 1:
        return 1.
    rng = np.random.default_rng(seed)
    left = right = 0
    samples = draws(alpha)
    for start in range(0, samples, 512):
        size = min(512, samples - start)
        sums = rng.multivariate_hypergeometric(counts, n_b, size=size) @ levels
        left += int(np.count_nonzero(sums <= observed))
        right += int(np.count_nonzero(sums >= observed))
        # 批量模拟仅需是否拒绝。即使余下抽样全部落在同一侧也已无法拒绝。
        if decision_only and 2*(1+min(left,right)) > alpha*(samples+1):
            return None
    return min(1., 2 * (1 + min(left, right)) / (samples + 1))


def cluster_test(rows, study, design, look, prefix, index):
    """买家等权。旧协议系数固定为 1/2，新协议盲态估计，区间按买家方差近似。"""
    buyers = {}
    treated = False
    for row in rows[:prefix["turns"]]:
        arm, values = buyers.setdefault(row["subject"], (row["arm"], []))
        if arm != row["arm"]:
            raise ValueError("同一买家跨组")
        if len(values) < study.repeat_cap:
            treated |= arm == "B" and bool(row["limited"])
            values.append(row["status"] == "success" and row["elapsed"] < design["slow_ms"])
    markers = {"A": [], "B": []}
    raw = {"A": [], "B": []}
    counts, totals = [0, 0], [0, 0]
    exposures = 0
    for subject, (arm, values) in buyers.items():
        # 以 1/12 为单位精确表示 1、2、3 次观察的均值及 ±1/4 的调整项。
        score = 12 * sum(values) // len(values)
        x = study.history.get(subject)
        raw[arm].append(score)
        markers[arm].append(0 if x is None else 2*x-1)
        if x is not None:
            counts[x] += 1
            totals[x] += score
        exposures += len(values)
    offset = blinded_offset(*counts, *totals) if study.small_traffic else 3
    a, b = ([score-offset*mark for score, mark in zip(raw[k], markers[k])] for k in "AB")
    delta = (sum(b)/len(b) - sum(a)/len(a)) / 12
    se = math.sqrt(variance(a)/len(a) + variance(b)/len(b)) / 12
    radius = -NormalDist().inv_cdf(look["alpha"]/2) * se
    seed = [index, design["attempt"], design["bps"], study.permutation_seed]
    p = permutation_p(a+b, len(b), sum(b), seed, look["alpha"])
    return dict(A=sum(raw["A"])/(12*len(a)), B=sum(raw["B"])/(12*len(b)),
                difference=delta, low=delta-radius, high=delta+radius, p_value=p, p_upper=p,
                significant=p <= look["alpha"], alpha=look["alpha"], covered=sum(counts),
                coefficient=offset/6 if sum(counts) else 0,
                treated=treated, exposures=exposures, permutations=draws(look["alpha"]), **prefix)

