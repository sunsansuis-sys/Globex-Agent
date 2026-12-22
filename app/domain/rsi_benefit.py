"""固定对照的逐代收益。配对单位为场景与重复号，抽样单位为场景家族。"""
from __future__ import annotations

import math
import random
from collections import defaultdict

from app.domain.learning import digest


def _interval(families):
    # 同一家族的措辞变体和重复测量不当作独立样本。
    values = [sum(items) / len(items) for _, items in sorted(families.items())]
    if len(values) < 2:
        return None
    rng = random.Random(20261003)
    samples = sorted(100 * sum(rng.choices(values, k=len(values))) / len(values) for _ in range(2000))
    return [round(samples[49], 4), round(samples[1949], 4)]


def paired_result(rows, metrics, profile, previous=frozenset(), earlier=frozenset()):
    """仅接收由开发矩阵或独立签名门禁重算通过的完整逐次数据。"""
    pairs = defaultdict(dict)
    families = defaultdict(list)
    calls = 0
    for r in rows:
        if r["execution"] != "real_model":
            continue
        key = (r["family"], r["case_id"], r["repetition"])
        if r["arm"] in pairs[key]:
            raise ValueError("同一配对重复")
        pairs[key][r["arm"]] = r["passed"]
        calls += len(r["usage"])
    if not pairs or any(set(p) != {"baseline","candidate"} for p in pairs.values()):
        raise ValueError("配对缺失")
    wins, losses = set(), set()
    for key, pair in pairs.items():
        delta = int(pair["candidate"]) - int(pair["baseline"])
        families[key[0]].append(delta)
        if delta > 0:
            wins.add(key)
        elif delta < 0:
            losses.add(key)
    base, candidate = metrics["baseline"], metrics["candidate"]
    saved = base["tokens"] - candidate["tokens"]
    faster = base["p95_ms"] - candidate["p95_ms"]
    ci = None if profile == "smoke" else _interval(families)
    # 前代改对项本代仍通过，无论本代对照是否也通过。此项仅为描述性指标。
    retained = sum(pairs[k]["candidate"] for k in previous)
    history = earlier | previous
    lost = sum(not pairs[k]["candidate"] for k in history)
    return {
        "metrics": metrics, "calls": calls, "wins": len(wins), "losses": len(losses),
        "families": len(families), "quality_pp": round((len(wins)-len(losses))*100/len(pairs), 4),
        "ci95_pp": ci, "saved_tokens": saved, "saved_ms": round(faster, 4),
        "previous_fixes": len(previous), "retained": retained, "forgotten": len(previous)-retained,
        "historical_fixes": len(history), "lost_from_history": lost,
    }, wins


def signal(point):
    if point["losses"] or point["forgotten"] or point["lost_from_history"]:
        return "regression"
    if point["saved_tokens"] < 0 or point["saved_ms"] < 0:
        return "overhead"
    if point["ci95_pp"] and point["ci95_pp"][0] > 0:
        return "quality_signal"
    if point["saved_tokens"] > 0 and not point["wins"]:
        return "token_signal"
    return "inconclusive"


def summarize(plan, points):
    complete = len(points) == len(plan["lineage"])
    total = sum(m["tokens"] for p in points for m in p["metrics"].values())
    latest = points[-1] if points else None
    status = "planned" if not points else "partial"
    estimate = None
    if complete:
        status = "smoke_only" if plan["profile"] == "smoke" else signal(latest)
        if status in {"quality_signal", "token_signal"} and latest["saved_tokens"] > 0:
            estimate = math.ceil(total * latest["metrics"]["candidate"]["runs"] / latest["saved_tokens"])
    return {"schema": "rsi-benefit-v1", "id": digest(plan), "profile": plan["profile"],
            "baseline": plan["lineage"][0]["parent"], "lineage": plan["lineage"], "points": points,
            "status": status, "total_tokens": total, "calls": sum(p["calls"] for p in points),
            "break_even_runs": estimate, "benefit_confirmed": False, "published": False}


LABELS = {"planned":"已冻结计划", "partial":"实验未完成", "smoke_only":"冒烟完成，仅验证链路",
          "regression":"存在退化或遗忘", "overhead":"用量或耗时增加", "inconclusive":"未证明改善",
          "quality_signal":"观察到质量改善", "token_signal":"观察到用量下降"}
