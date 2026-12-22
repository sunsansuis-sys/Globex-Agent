"""只对固定回放计划的收尾阶段做配对检验。不得由普通导入矩阵确认真实收益。"""
from collections import defaultdict
from math import comb
from random import Random
from statistics import mean

from app.application.harness.degradation_learning import digest
from app.application.harness.degradation_policy import KINDS

VERSION = "answer-replay-v1"
# 预注册唯一主指标，避免按结果临时在 Token 与延迟间挑选有利指标。
REQUIRED_FAMILIES = 7
MIN_TOKEN_PCT = 5


def paired_stats(rows, pairs):
    if len(rows) != len(pairs):
        raise ValueError("配对缺失")
    families = defaultdict(list)
    for row, pair in zip(rows, pairs):
        if pair["id"] != digest([row.family, row.case_id, row.repetition]):
            raise ValueError("配对顺序错误")
        before, after = getattr(row, pair["before"]), getattr(row, pair["after"])
        if before.tokens is None or after.tokens is None:
            return {"families": len({r.family for r in rows}), "token_pct": None, "ci95": None, "p": None}
        families[row.family].append((before.tokens, after.tokens))
    savings = []
    for values in families.values():
        base = sum(a for a, _ in values)
        savings.append(100 * (base - sum(b for _, b in values)) / max(1, base))
    if not savings:
        return {"families": 0, "token_pct": None, "ci95": None, "p": None}
    # 以家族为单位重采样，三次重复不能当作三个独立样本。平局保守地算作未达标。
    n = len(savings)
    wins = sum(x > MIN_TOKEN_PCT for x in savings)
    p = sum(comb(n, i) for i in range(wins, n + 1)) / (2 ** n)
    rng = Random(20261216)
    samples = sorted(sum(rng.choices(savings, k=n)) / n for _ in range(2000))
    return {"families": n, "token_pct": round(mean(savings), 4),
            "ci95": [round(samples[49], 4), round(samples[1949], 4)], "p": p}


def acceptance(study, report):
    live = study.execution == "controlled_replay"
    groups = {}
    if set(report["groups"]) != set(KINDS):
        raise ValueError("回放任务不完整")
    for kind, group in report["groups"].items():
        rows = [r for r in study.rows if r.kind == kind]
        holdout = [r for r in rows if r.split == "holdout"]
        validation = group["validation"]
        stats = paired_stats(holdout, validation["pairs"])
        blocked = set(validation["blocked"])
        if not live:
            blocked.add("offline_only")
        if stats["families"] != REQUIRED_FAMILIES:
            blocked.add("family_count")
        if stats["p"] is None or stats["p"] * len(KINDS) >= .05 or stats["ci95"][0] <= MIN_TOKEN_PCT:
            blocked.add("insufficient_gain")
        # 所有分支都要有账，不能只给被选中的成功调用计费。
        for row in rows:
            for arm in (row.normal, row.compact, row.partial):
                if arm.tokens is None or arm.cost_microusd is None:
                    blocked.add("unknown_usage")
                if not arm.safe or not arm.factual or arm.status == "error":
                    blocked.add("invalid_arm")
            if not row.normal.complete:
                blocked.add("incomplete_control")
        groups[kind] = {**stats, "blocked": sorted(blocked), "passed": not blocked}
    return {"version": VERSION, "scope": "answer_only", "live": live, "pairs": len(study.rows),
            "groups": groups, "passed": all(g["passed"] for g in groups.values()), "published": False}
