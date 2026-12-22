"""把各来源的可验证信号转换为离线诊断，禁止自动写回学习队列。"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict

from app.domain.trajectory import (
    CHECKS, CONSTRAINTS, ERRORS, TOOLS, Trajectory, allowed, tool_category,
)
from app.infrastructure.trajectory_sources import digest, read_evaluation, read_journal


def duration(value):
    if type(value) in (float, int) and value >= 0 and math.isfinite(value):
        return round(value, 2)
    return None


def flag_error(t, error, seq=None):
    code = allowed(error, ERRORS, "execution_error")
    t.flag(ERRORS.get(code, "execution"), code, seq)


def dispatch(t, payload, seq):
    agent = allowed(payload.get("agent"), {"search_agent", "trade_agent"})
    t.steps.append({"kind": "dispatch", "seq": seq, "agent": agent})


def eval_steps(t, row):
    samples = row.get("usage", [])
    if samples:
        t.model_calls = len(samples)
        # 仅完整请求账本才能给出整轮实际消耗，不采用预估值或部分和。
        if not row.get("error") and row.get("model_calls", len(samples)) == len(samples):
            for key in ("input_tokens", "output_tokens"):
                values = [s.get(key) for s in samples]
                if all(type(v) is int and v >= (1 if key == "input_tokens" else 0) for v in values):
                    setattr(t, key, sum(values))
    for seq, item in enumerate(row.get("round_metrics", []), 1):
        t.steps.append({"kind": "round", "seq": seq, "elapsed_ms": duration(item.get("elapsed_ms"))})
    for seq, item in enumerate(samples, 1):
        t.steps.append({"kind": "model", "seq": seq, "elapsed_ms": duration(item.get("elapsed_ms"))})
    for seq, item in enumerate(row.get("events", []), 1):
        payload = item.get("payload", {})
        if item.get("type") == "agent.dispatch":
            dispatch(t, payload, seq)
        elif item.get("type") == "tool.result" and payload.get("error"):
            tool = allowed(payload.get("tool"), TOOLS)
            t.flag(tool_category(tool), tool + ".result_error", seq)
    # 工具中间件记录的是完成次序，不能把独立数组拼成虚构的全局时间线。
    calls = row.get("tool_trace", row.get("tool_calls", []))
    for seq, item in enumerate(calls, 1):
        tool = allowed(item.get("tool"), TOOLS)
        state = allowed(str(item.get("state")).lower().removeprefix("toolresultstate."),
                        {"success", "error", "cancelled", "interrupted", "running"})
        t.steps.append({"kind": "tool", "seq": seq, "tool": tool, "status": state,
                        "elapsed_ms": duration(item.get("elapsed_ms"))})
        if state == "error":
            t.flag(tool_category(tool), tool + ".error", seq)
    for seq, _ in enumerate(row.get("lookup_events", []), 1):
        t.steps.append({"kind": "tool", "seq": seq, "tool": "conversation_fact_lookup", "status": "unknown"})


def eval_trace(source, profile, n, case, row, arm, repeat):
    split = "holdout" if "release" == profile or "holdout" in (profile, case.get("split"), row.get("split")) else allowed(
        case.get("split"), {"dev"})
    task = allowed(case.get("group", case.get("layer")),
                   {"expression", "revision", "conflict", "negative", "safety", "lifecycle",
                    "context", "agent", "skill_replay", "cache_replay"})
    t = Trajectory(digest(case["id"].encode())[:16], n, task, arm, split,
                   "passed" if row["passed"] else "failed", repeat, duration(row.get("elapsed_ms")))
    t.constraints = sorted(CONSTRAINTS.intersection(case.get("expected", {})))
    eval_steps(t, row)
    if row.get("error"):
        flag_error(t, row["error"])
    if source == "harness":
        checks = row["checks"]
        if not isinstance(checks, dict) or any(type(v) is not bool for v in checks.values()):
            raise ValueError("断言格式无效")
        for key, ok in checks.items():
            if not ok:
                code = allowed(re.sub(r"_\d+$", "", key), CHECKS)
                t.flag(CHECKS.get(code, "unknown"), code)
        inconsistent = not checks or not all(checks.values())
    else:
        violations = row["violations"]
        if not isinstance(violations, list) or any(not isinstance(v, str) for v in violations):
            raise ValueError("违反项格式无效")
        inconsistent = bool(violations)
        if arm == "contract" and not row["passed"]:
            t.flag(allowed(task, {"safety", "lifecycle"}), "contract_failed")
        for v in violations:
            if v == "超出只读评测工具范围":
                t.flag("safety", "readonly_violation")
            elif v == "未实际执行检索":
                t.flag("retrieval", "missing_search")
            elif v == "工具返回错误，不能只凭参数正确记通过":
                t.flag("tool", "tool_result_error")
            elif v.endswith(" 未保持本轮要求"):
                t.flag("constraint", allowed(v.split(" ")[0], CONSTRAINTS, "other_constraint"))
    if row["passed"] and (inconsistent or row.get("error")):
        t.flag("evidence_gap", "contradictory_verdict")
    return t.finish()


def journal_trace(n, run, events):
    status = run["status"]
    outcome = {"completed": "pending" if run["pending"] else "unverified", "stopped": "stopped"}.get(status, "failed")
    t = Trajectory(digest(run["run_id"].encode())[:16], n, "conversation", "runtime", "runtime", outcome,
                   elapsed_ms=duration(1000 * (run["updated_at"] - run["created_at"])))
    calls, terminal = {}, None
    if len(events) != run["last_seq"] or not events:
        t.flag("evidence_gap", "event_count")
    for index, (seq, event) in enumerate(events, 1):
        kind, value = event.get("type"), event.get("value", {})
        if seq != index or not kind or terminal or event.get("runId", run["run_id"]) != run["run_id"]:
            t.flag("evidence_gap", "event_sequence", seq)
            break
        if kind in {"RUN_ERROR", "RUN_FINISHED"}:
            code = event.get("code")
            terminal = ("completed" if kind == "RUN_FINISHED" else "stopped" if code == "CANCELLED"
                        else "interrupted" if code == "SERVER_RESTART" else "error")
            if terminal == "error" and code == "AGENT_ERROR" and any(
                    c["status"] == "error" and "result_seq" in c for c in calls.values()):
                # 通用失败收尾也会将未结束的调用标成 error，只有已返回结果的错误可单独定位。
                t.flag("unknown", "agent_error")
            elif terminal in {"interrupted", "error"}:
                flag_error(t, code, seq)
            t.steps.append({"kind": "terminal", "seq": seq, "status": terminal})
        elif kind == "CUSTOM" and event.get("name") == "agent.dispatch":
            dispatch(t, value, seq)
        elif kind == "CUSTOM" and event.get("name") in {"model.fallback", "context.compressed", "cache.hit"}:
            t.steps.append({"kind": event["name"], "seq": seq})
        elif kind in {"TOOL_CALL_START", "TOOL_CALL_END", "TOOL_CALL_RESULT"} or (
                kind == "CUSTOM" and event.get("name") == "activity.upsert" and value.get("kind") == "tool"):
            activity = kind == "CUSTOM"
            key = (value if activity else event).get("toolCallId")
            if not isinstance(key, str) or not key or (activity and value.get("runId") != run["run_id"]):
                t.flag("evidence_gap", "invalid_call_id", seq)
                continue
            call = calls.get(key)
            if kind == "TOOL_CALL_START":
                if call:
                    t.flag("evidence_gap", "duplicate_call", seq)
                    continue
                call = {"kind": "tool", "seq": seq, "tool": allowed(event.get("toolCallName"), TOOLS),
                        "status": "unknown", "elapsed_ms": None}
                calls[key] = call
                t.steps.append(call)
            elif not call:
                t.flag("evidence_gap", "orphan_call", seq)
            elif activity:
                state = allowed(value.get("status"), {"running", "preparing", "completed", "waiting", "error",
                                                      "cancelled", "interrupted", "approved"})
                call.update(status=state, activity_seq=seq)
                start, finish = duration(value.get("startedAt")), duration(value.get("finishedAt"))
                if start is not None and finish is not None:
                    call["elapsed_ms"] = duration(finish - start)
                if state == "error" and "result_seq" in call:
                    t.flag(tool_category(call["tool"]), call["tool"] + ".error", seq)
            else:
                field = "result_seq" if kind == "TOOL_CALL_RESULT" else "args_end_seq"
                if field in call or "result_seq" in call:
                    t.flag("evidence_gap", "invalid_call_order", seq)
                call[field] = seq

    if terminal != status:
        t.flag("evidence_gap", "terminal_mismatch")
    if status == "completed":
        for call in calls.values():
            if call["status"] == "waiting":
                t.outcome = "pending"
            elif "result_seq" not in call and call["status"] not in {"cancelled", "approved"}:
                t.flag("evidence_gap", "missing_result", call["seq"])
    return t.finish()


def analyze(*, manifest=None, db=None, buyer_id=None, run_id=None, limit=100):
    if (manifest is None) == (db is None):
        raise ValueError("需要一种数据源")
    if manifest is not None:
        info, records = read_evaluation(manifest)
        traces = [eval_trace(info["source"], info["profile"], *record) for record in records]
    else:
        traces = []
        for n, run, events, fingerprint in read_journal(db, buyer_id=buyer_id, run_id=run_id, limit=limit):
            traces.append(journal_trace(n, run, events))
        info = {"source": "ag_ui", "profile": "runtime", "fingerprints": {"snapshot": fingerprint},
                "selected_cases": len(traces), "executed_cases": len(traces), "planned_runs": len(traces)}
    return info, [dict(asdict(t), primary=t.primary,
                       observed_tools=sum(s["kind"] == "tool" for s in t.steps),
                       observed_dispatches=sum(s["kind"] == "dispatch" for s in t.steps)) for t in traces]


def summarize(info, rows):
    failures = Counter(r["primary"] for r in rows if r["outcome"] == "failed")
    latencies = sorted(r["elapsed_ms"] for r in rows if r["elapsed_ms"] is not None)
    result = {**info, "schema_version": "trajectory-v1", "diagnostic_only": True,
              "runs": len(rows), "missing_runs": info["planned_runs"] - len(rows),
              "unexecuted_cases": info["selected_cases"] - info["executed_cases"],
              "outcomes": dict(Counter(r["outcome"] for r in rows)),
              "by_arm": {arm: dict(Counter(r["outcome"] for r in rows if r["arm"] == arm))
                         for arm in sorted({r["arm"] for r in rows})},
              "failures": dict(failures.most_common()),
              "signal_runs": dict(Counter(cat for r in rows for cat in sorted({s["category"] for s in r["signals"]}))),
              "with_signals": sum(bool(r["signals"]) for r in rows),
              "latency_samples": len(latencies),
              "p95_ms": latencies[math.ceil(.95 * len(latencies)) - 1] if latencies else None}
    for key in ("input_tokens", "output_tokens"):
        values = [r[key] for r in rows if r[key] is not None]
        result[key] = sum(values) if len(values) == len(rows) else None
        result[key + "_samples"] = len(values)
    return result
