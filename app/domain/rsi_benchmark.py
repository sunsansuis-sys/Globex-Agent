"""开发、历史回归与新增留出分开计分。分组以需求家族为单位，不能据留出表现重新选参。"""
from __future__ import annotations

from collections import defaultdict
from statistics import mean
import unicodedata

from app.domain.learning import input_fingerprint
from app.domain.rsi_benefit import _interval


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def query_key(query):
    return input_fingerprint(unicodedata.normalize("NFKC", query))


def validate_splits(groups, prior):
    """隔离模板家族、规范化问题和同款实体，旧题的改写也不能冒充新题。"""
    require(set(groups) == {"dev", "historical", "unseen"} and all(groups.values()), "缺少评测分区")
    previous_queries = {query_key(c["query"]) for c in prior}
    previous_gold = {g for c in prior for g in c["relevant_canonical_ids"]}
    queries, ids, owners = set(), set(), {}
    for split, cases in groups.items():
        for case in cases:
            family, key = str(case["family"]), query_key(case["query"])
            gold = set(case["relevant_canonical_ids"])
            require(case["split"] == ("dev" if split == "dev" else "holdout"), "任务分区错误")
            require(case["id"] not in ids and key not in queries, "重复任务或问题")
            require(case["query"].strip() and case["expected_empty"] is (not gold), "任务或金标无效")
            for identity in [("family", family), *(("entity", item) for item in gold)]:
                require(owners.setdefault(identity, split) == split, "跨分区家族或同款泄漏")
            if split == "unseen":
                require(key not in previous_queries and not previous_gold.intersection(gold), "陌生任务复用了历史题或金标")
            queries.add(key)
            ids.add(case["id"])


def paired_scores(base, trial):
    """保留口径比命中更严格，排名或召回下降也计为未保留。空结果另计。"""
    require(base and len(base) == len(trial), "两组样本不完整")
    by_family = defaultdict(list)
    protected = retained = wins = losses = 0
    failures, seen = [], set()
    for a, b in zip(base, trial, strict=True):
        require(a["id"] not in seen and all(a[k] == b[k] for k in ("id", "family", "kind")), "配对错位或重复")
        seen.add(a["id"])
        require(all(not x["error"] and x["degraded"] is False for x in (a, b)), "执行异常不能计入质量变化")
        empty = a["kind"] == "empty"
        clean = not any(b["violations"].values())
        prior = not any(a["violations"].values()) and (a["empty_ok"] if empty else a["recall_at_5"] > 0)
        if empty:
            keep = clean and b["empty_ok"]
            missed = not b["empty_ok"]
        else:
            delta = b["ndcg_at_5"] - a["ndcg_at_5"]
            by_family[str(a["family"])].append(delta)
            wins += int(delta > 1e-12)
            losses += int(delta < -1e-12)
            keep = clean and delta >= -1e-12 and b["recall_at_5"] >= a["recall_at_5"] - 1e-12
            missed = b["recall_at_5"] == 0
        protected += int(prior)
        retained += int(prior and keep)
        if missed or not clean or (prior and not keep):
            failures.append(dict(id=a["id"], lost=prior and not keep, missed=missed, violation=not clean))
    # 复用固定种子的家族重抽样，区间与点估计都用正例家族等权。
    delta_pp = 100*mean(map(mean, by_family.values())) if by_family else None
    return dict(count=len(base), families=len({str(c["family"]) for c in base}), positive_families=len(by_family),
                protected=protected, retained=retained, lost=protected-retained, wins=wins, losses=losses,
                family_delta_pp=round(delta_pp,4) if by_family else None,
                interval_pp=_interval(by_family), failures=failures)
