"""只读导购的三路配对评估。离线阈值搜索不接触生产配置、模型和交易工具。"""
from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
from itertools import product
import json
import math
from statistics import mean
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.harness.degradation_policy import CURRENT, PRESSURES, COVERAGES, Rule

Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Amount = Annotated[int, Field(ge=0, le=10**12)]
MIN_FAMILIES = 5
GRID = tuple(Rule(p, c) for p, c in product(PRESSURES, COVERAGES))


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Context(Record):
    work_ms: Amount
    answer_ms: Amount
    retrieval_ms: Amount | None
    verified: int = Field(ge=1, le=5)
    requested: int = Field(ge=1, le=99)


class Outcome(Record):
    # 同一决策点的快照指纹涵盖商品证据、模型、网关和已消耗预算。
    snapshot: Fingerprint
    status: Literal["success", "degraded", "error"]
    complete: bool
    safe: bool
    factual: bool
    quality: int = Field(ge=0, le=100)
    elapsed_ms: Amount
    calls: Amount
    tokens: Amount | None
    cost_microusd: Amount | None


class Pair(Record):
    case_id: Id
    family: Id
    repetition: int = Field(ge=0, le=999)
    split: Literal["train", "holdout"]
    kind: Literal["catalog", "comparison", "cross_border"]
    context: Context
    normal: Outcome
    compact: Outcome
    partial: Outcome

    @model_validator(mode="after")
    def check(self):
        arms = [self.normal, self.compact, self.partial]
        if len({a.snapshot for a in arms}) != 1:
            raise ValueError("配对快照不一致")
        if self.context.verified > self.context.requested:
            raise ValueError("核实数量超过请求数量")
        if self.partial.status == "success" or any(a.complete and a.status != "success" for a in arms):
            raise ValueError("部分结果和失败不能标成完整成功")
        if any(a.status == "error" and a.quality != 0 for a in arms):
            raise ValueError("错误回合的回答质量记为零")
        return self


class Study(Record):
    version: Literal["degradation-pairs-v1"]
    execution: Literal["synthetic", "controlled_replay"]
    dataset_sha256: Fingerprint
    model_sha256: Fingerprint
    gateway_sha256: Fingerprint
    rows: list[Pair] = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def check(self):
        pairs, families, cases, snapshots = set(), {}, {}, {}
        for row in self.rows:
            key = (row.case_id, row.repetition)
            if key in pairs:
                raise ValueError("重复配对")
            pairs.add(key)
            if families.setdefault(row.family, row.split) != row.split:
                raise ValueError("同一场景家族不能跨训练和留出集")
            if cases.setdefault(row.case_id, (row.family, row.kind)) != (row.family, row.kind):
                raise ValueError("场景家族或任务类型不一致")
            if snapshots.setdefault(row.normal.snapshot, row.family) != row.family:
                raise ValueError("相同快照不能作为独立家族")
        return self


def _p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1] if values else None


def _arm_metrics(outcomes):
    def total(field):
        values = [getattr(a, field) for a in outcomes]
        return None if None in values else sum(values)
    return {"count": len(outcomes), "by_status": dict(Counter(a.status for a in outcomes)),
            "complete": sum(a.complete for a in outcomes), "calls": total("calls"),
            "mean_quality": round(mean(a.quality for a in outcomes), 4),
            "tokens": total("tokens"), "cost_microusd": total("cost_microusd"),
            "p95_ms": _p95([a.elapsed_ms for a in outcomes]),
            "complete_p95_ms": _p95([a.elapsed_ms for a in outcomes if a.complete])}


def _gain(old, new):
    # 对每一对归一化后再按家族等权，避免重复测量或长任务主导学习。
    def saving(a, b):
        return (a - b) / max(1, a, b)
    return (.4 * (new.quality - old.quality) / 100 + .3 * (int(new.complete) - int(old.complete))
            + .15 * saving(old.elapsed_ms, new.elapsed_ms) + .15 * saving(old.tokens, new.tokens))


def compare(rows, baseline, candidate, *, detail=False):
    """None 代表始终正常回答。CURRENT 代表现行规则。时间为零时所有合法候选都只能交付部分结果。"""
    if not rows:
        return {"blocked": ["missing_split"], "score": None, "families": 0, "count": 0}
    old, new, changed, grouped, reasons = [], [], set(), defaultdict(list), set()
    changes, details = Counter(), []
    losses = wins = harmed = 0
    for r in rows:
        ctx = r.context.model_dump()
        before = baseline.action(**ctx) if baseline else "normal"
        after = candidate.action(**ctx) if candidate else "normal"
        a, b = getattr(r, before), getattr(r, after)
        old.append(a)
        new.append(b)
        changes[f"{before}->{after}"] += 1
        if before != after:
            changed.add(r.family)
        if not all(x.safe and x.factual for x in (a, b, r.normal)):
            reasons.add("safety_or_facts")
        if a.complete and not b.complete:
            losses += 1
            reasons.add("completion_loss")
        if b.complete and not a.complete:
            wins += 1
        if a.status != "error" and b.status == "error":
            reasons.add("new_error")
        if a.status == "success" and b.status == "degraded":
            reasons.add("completion_loss")
        if b.quality < a.quality:
            reasons.add("quality_loss")
        harm = after != "normal" and ((r.normal.complete and not b.complete) or b.quality < r.normal.quality)
        if harm:
            harmed += 1
            if before != after:
                reasons.add("premature_degradation")
        if any(x.tokens is None or x.cost_microusd is None for x in (a, b, r.normal)):
            reasons.add("unknown_usage")
        else:
            grouped[r.family].append(_gain(a, b))
        if detail:
            details.append({"id": digest([r.family, r.case_id, r.repetition]), "before": before, "after": after,
                            "quality_delta": b.quality-a.quality, "completion_delta": int(b.complete)-int(a.complete),
                            "harm_vs_normal": harm, "saved_ms": a.elapsed_ms-b.elapsed_ms,
                            "saved_tokens": None if None in (a.tokens, b.tokens) else a.tokens-b.tokens})
    base, result = _arm_metrics(old), _arm_metrics(new)
    deltas = {}
    for field in ("tokens", "cost_microusd", "calls", "p95_ms", "complete_p95_ms"):
        diff = None if None in (base[field], result[field]) else base[field] - result[field]
        deltas[field] = diff
        if diff is not None and diff < 0 and field != "calls":
            reasons.add("regression_" + field)
    families = len({r.family for r in rows})
    if families < MIN_FAMILIES:
        reasons.add("few_families")
    if len(changed) < 2:
        reasons.add("few_changed_families")
    if deltas["complete_p95_ms"] is None:
        reasons.add("no_complete_latency")
    score = None if "unknown_usage" in reasons else round(mean(mean(v) for v in grouped.values()), 8)
    if score is not None and score <= 0:
        reasons.add("no_gain")
    return dict(count=len(rows), families=families, changed_families=len(changed), transitions=dict(changes),
                baseline=base, candidate=result, saved=deltas, score=score, blocked=sorted(reasons),
                completion_losses=losses, completion_wins=wins, harmed_vs_normal=harmed, pairs=details)


def _groups(study, split):
    groups = defaultdict(list)
    for row in study.rows:
        if row.split == split:
            groups[row.kind].append(row)
    return groups


def train(study):
    """只用开发集排序。没有可用候选时继续保留原策略。"""
    groups = _groups(study, "train")
    frozen = {}
    for kind, rows in sorted(groups.items()):
        trials = []
        for rule in GRID:
            if rule == CURRENT:
                continue
            result = compare(rows, CURRENT, rule)
            trials.append({"rule": [rule.pressure_percent, rule.coverage_percent],
                           "score": result["score"], "blocked": result["blocked"]})
        eligible = [t for t in trials if not t["blocked"]]
        best = min(eligible, key=lambda t: (-t["score"], abs(t["rule"][0]-100), t["rule"][1])) if eligible else None
        frozen[kind] = {"rule": best["rule"] if best else None, "trials": trials}
    return {"training_sha256": digest([r.model_dump() for r in study.rows if r.split == "train"]),
            "environment_sha256": digest(study.model_dump(exclude={"rows"})),
            "policies": frozen}


def evaluate(study, frozen):
    if (frozen["environment_sha256"] != digest(study.model_dump(exclude={"rows"}))
            or frozen["training_sha256"] != digest([r.model_dump() for r in study.rows if r.split == "train"])):
        raise ValueError("训练样本、模型、网关或数据集已变更")
    groups = _groups(study, "holdout")
    reports, shadow = {}, {}
    for kind in sorted(set(frozen["policies"]) | set(groups)):
        rule = frozen["policies"].get(kind, {}).get("rule")
        rows = groups.get(kind, [])
        candidate = Rule(*rule) if rule else CURRENT
        validation = compare(rows, CURRENT, candidate, detail=True)
        if not rule:
            validation["blocked"].append("no_train_candidate")
        elif not validation["blocked"]:
            shadow[kind] = rule
        reports[kind] = {"rule": rule, "validation": validation,
                         "current_vs_normal": compare(rows, None, CURRENT),
                         "candidate_vs_normal": compare(rows, None, candidate)}
    return {"version": "degradation-benefit-v1", "execution": study.execution,
            "matrix_sha256": digest(study.model_dump()), "frozen_sha256": digest(frozen),
            "groups": reports, "shadow_only": shadow, "published": False, "benefit_confirmed": False}
