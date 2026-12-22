"""对轨迹做独立复核，区分配对差异、服务故障和待补证据。"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict

from pydantic import ValidationError

from app.domain.critic import OPERATIONS, PLANS, Verdict, validate_verdict
from app.domain.learning import digest
from app.domain.trajectory import CATEGORIES, CHECKS, CONSTRAINTS, ERRORS, TOOLS, allowed


TASKS = {"expression", "revision", "conflict", "negative", "safety", "lifecycle", "context",
         "agent", "skill_replay", "cache_replay", "conversation", "unknown"}
ARMS = {"contract", "baseline", "candidate", "current", "current_cp", "candidate_cp",
        "skill_append", "runtime", "other"}
CODES = set(CHECKS) | set(CONSTRAINTS) | set(ERRORS) | {
    "readonly_violation", "missing_search", "tool_result_error", "contract_failed", "event_count",
    "event_sequence", "missing_result", "terminal_mismatch", "execution_error", "contradictory_verdict",
}


def _business_check(category, code):
    return (CHECKS.get(code) == category or (category == "constraint" and code in CONSTRAINTS)
            or (category == "retrieval" and code == "missing_search"))


def _paired_key(row):
    return row["ref"], row["task"], row["repetition"]


def _evidence(row):
    # 仅传输有限词表、位置与观测次数。模型看不到目录、买家、编号指纹或任何原始文本。
    steps = row["steps"]
    return {"row": row["row"], "arm": row["arm"], "outcome": row["outcome"],
            "tools": dict(Counter(allowed(s.get("tool"), TOOLS) for s in steps if s["kind"] == "tool")),
            "agents": dict(Counter(allowed(s.get("agent"), {"search_agent", "trade_agent"})
                                   for s in steps if s["kind"] == "dispatch"))}


def _route(row, excluded, complete):
    if excluded:
        return "excluded"
    if row["outcome"] == "incomplete":
        return "evidence"
    categories = {s["category"] for s in row["signals"]}
    if "safety" in categories or "lifecycle" in categories:
        return "safety"
    if row["outcome"] == "passed" and not categories:
        return "control"
    if row["outcome"] != "failed":
        return "manual" if categories else "excluded"
    if categories & OPERATIONS:
        return "operations"
    if not complete:
        return "evidence"
    category = row["primary"]
    if (row["arm"] != "candidate" or category not in PLANS or categories != {category}
            or not all(_business_check(category, s["code"]) for s in row["signals"])):
        return "manual"
    return "pair"


def _plan(group, pairs, focus):
    hypothesis, before, after, positive, negative = PLANS[group["category"]]
    priority = {"before": [before, after], "after": [after, before], "uncertain": [before, after]}[focus]
    return {"id": digest([group, pairs])[:20], **group, "pairs": pairs, "hypothesis": hypothesis,
            "inspect": priority, "tests": {"positive": positive, "negative": negative},
            "status": "needs_human_review", "validated": False, "learning_allowed": False}


class CriticAgent:
    """先做确定性分流，再对同一类型的失败做一次独立复核。"""

    def __init__(self, reviewer=None, *, max_reviews=10):
        if type(max_reviews) is not int or not 1 <= max_reviews <= 100:
            raise ValueError("复核上限应在 1 至 100 之间")
        self.reviewer, self.max_reviews = reviewer, max_reviews

    async def review(self, summary, rows):
        excluded = {r["ref"] for r in rows if r["split"] != "dev"}
        complete = (summary.get("source_status") == "completed" and summary["missing_runs"] == 0
                    and summary["source"] in {"harness", "skill"} and summary["profile"] in {"dev", "all", "smoke"})
        holdout = summary["profile"] in {"release", "holdout"}
        control_arm = "current" if summary["source"] == "harness" else "baseline"
        controls = {_paired_key(r): r for r in rows if r["arm"] == control_arm and r["outcome"] == "passed"
                    and not r["signals"] and r["split"] == "dev" and r["ref"] not in excluded}
        reviews, groups, proposals, attempts = [], defaultdict(list), [], []
        for r in rows:
            # 运行日志保留运维及安全提示，但不允许生成改进候选。
            blocked = holdout or (r["ref"] in excluded and summary["source"] != "ag_ui")
            route = _route(r, blocked, complete)
            category = None if blocked else r["primary"]
            record = {"row": r["row"], "route": route, "primary": category,
                      "signals": [] if blocked else [
                          {"category": s["category"], "code": allowed(s["code"], CODES), "seq": s["seq"]}
                          for s in r["signals"]]}
            reviews.append(record)
            if route != "pair":
                continue
            control = controls.get(_paired_key(r))
            if (not control or r["repetition"] is None or r["task"] == "unknown"
                    or sorted(control["constraints"]) != sorted(r["constraints"])):
                record["route"] = "manual"
                continue
            record["control_row"] = control["row"]
            codes = tuple(sorted({s["code"] for s in r["signals"]}))
            groups[(category, r["task"], codes)].append((record, r, control))

        # 模型每批最多八对，未送审的记录不共享已审结论。
        batches = []
        for key, group_items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            size = 8 if self.reviewer else len(group_items)
            batches.extend((key, group_items[i:i+size]) for i in range(0, len(group_items), size))
        for index, ((category, task, codes), items) in enumerate(batches):
            group = {"category": category, "task": task, "checks": list(codes),
                     "distinct_cases": len({r["ref"] for _, r, _ in items})}
            pairs = [(r["row"], c["row"]) for _, r, c in items]
            evidence = [[_evidence(r), _evidence(c)] for _, r, c in items]
            route, focus = "proposal", "uncertain"
            if self.reviewer is not None:
                if index >= self.max_reviews:
                    route = "limit"
                else:
                    packet = {**group, "pairs": evidence,
                              "before": PLANS[category][1], "after": PLANS[category][2]}
                    attempt = {"packet": packet, "packet_sha256": digest(packet)}
                    attempts.append(attempt)
                    try:
                        response = await asyncio.wait_for(self.reviewer.review(packet), timeout=60)
                        verdict = validate_verdict(response, pairs)
                        attempt["verdict"] = verdict.model_dump()
                        focus = verdict.focus
                        if verdict.decision == "abstain":
                            route = "abstained"
                    except Exception as exc:
                        # 模型失败不能静默降级成规则通过，也不回显异常原文。
                        route = "model_error"
                        attempt["error"] = allowed(type(exc).__name__, set(ERRORS) | {
                            "ValidationError", "ValueError", "JSONDecodeError", "TimeoutError",
                        }, "review_error")
                        if isinstance(exc, ValidationError):
                            # 只保留本地合同定义的字段和错误类型，拒绝带回额外字段名及其内容。
                            attempt["issues"] = [
                                {"field": allowed(e["loc"][0], Verdict.model_fields) if e["loc"] else "root",
                                 "type": allowed(e["type"], {"extra_forbidden", "missing", "int_type", "model_type",
                                                             "literal_error", "greater_than"})}
                                for e in exc.errors(include_input=False, include_context=False)[:8]
                            ]
                    attempt["usage"] = getattr(self.reviewer, "usage", [])
            if route == "proposal":
                plan = _plan(group, pairs, focus)
                plan["observations"] = evidence
                proposals.append(plan)
            for record, _, _ in items:
                record["route"] = route
                if route == "proposal":
                    record["proposal_id"] = plan["id"]

        counts = Counter(r["route"] for r in reviews)
        stats = {"schema_version": "critic-v1", "diagnostic_only": True, "learning_allowed": False,
                 "mode": "model" if self.reviewer is not None else "rules", "rows": len(rows),
                 "routes": dict(counts), "proposals": len(proposals), "review_calls": len(attempts),
                 "incomplete": bool(counts["limit"] or counts["model_error"]),
                 "categories": dict(Counter(r["primary"] for r in reviews if r["primary"] in CATEGORIES))}
        return {"summary": stats, "reviews": reviews, "proposals": proposals, "attempts": attempts}
