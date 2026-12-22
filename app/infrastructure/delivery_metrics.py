"""同一数据卷的执行窗口。只保存关联摘要、白名单状态和数值，不保存正文。"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
import hashlib
import logging
import sqlite3

from app.infrastructure.operational_metrics import percentile

SCHEMA = """
CREATE TABLE IF NOT EXISTS delivery_window(
  ref TEXT PRIMARY KEY, channel TEXT NOT NULL, submitted REAL NOT NULL,
  started REAL NOT NULL, first_useful REAL, finished REAL, outcome TEXT NOT NULL,
  fault TEXT, reconnects INTEGER DEFAULT 0, last_resume_ms REAL, attempt INTEGER DEFAULT 1
);
CREATE TRIGGER IF NOT EXISTS limit_delivery_window AFTER INSERT ON delivery_window
BEGIN
  DELETE FROM delivery_window WHERE rowid <= NEW.rowid - 4096;
END;
"""
CHANNELS = ("web", "automation", "queue")
FAULTS = {"MODEL_RESPONSE_INCOMPLETE": "model", "LATENCY_BUDGET_EXHAUSTED": "timeout",
          "SERVER_RESTART": "interrupted", "CANCELLED": "cancelled",
          "SESSION_VERSION_CHANGED": "version", "CONTEXT_CAPACITY_EXCEEDED": "capacity"}


def reference(key):
    return hashlib.sha256(key.encode()).hexdigest()[:24]


async def collect(operation, *args):
    # 观测表故障不能改变业务事务的结果。日志只保留固定分类。
    try:
        await operation(*args)
    except sqlite3.Error:
        logging.getLogger(__name__).warning("运行指标未记录")


async def begin(db, run_id, now, ticket, submitted):
    await db.execute("""INSERT OR REPLACE INTO delivery_window
        (ref,channel,submitted,started,outcome,attempt) VALUES(?,?,?,?,'running',?)""",
        (reference(run_id), "automation" if ticket else "web",
         min(ticket["submitted"], now) if ticket else submitted, now, ticket["attempt_no"] if ticket else 1))


def _waiting(state):
    return bool(state.get("toolApprovals") or state.get("shoppingForm") or
                any(c.get("status") == "pending" and not c.get("expired")
                    for c in state.get("confirmations", []) if isinstance(c, dict)) or
                (state.get("shoppingTask") or {}).get("stage") in {"approval", "clarify"})


async def append(db, run_id, events, state, status, now):
    # 首个有用结果仅计目录结果、需交互的卡片或最终回答，排除思考和占位文本。
    useful = any(e["type"] == "MESSAGES_SNAPSHOT" and any(
        m.get("role") == "assistant" and m.get("content") and m.get("id") == run_id + ":final:answer"
        for m in e.get("messages", [])) or e["type"] == "STATE_SNAPSHOT" and
        (e["snapshot"].get("searchCompleted") or _waiting(e["snapshot"])) for e in events)
    if not useful and status == "running":
        return
    outcome, fault = status, None
    task = state.get("shoppingTask") or {}
    if status == "completed":
        if _waiting(state):
            outcome = "waiting"
        elif task.get("failure") == "search":
            outcome, fault = "error", "retrieval"
        elif task.get("stage") == "interrupted" or state.get("responseStage") == "partial":
            outcome, fault = "degraded", "partial"
        else:
            outcome = "success"
    elif status != "running":
        code = next((e.get("code") for e in events if e["type"] == "RUN_ERROR"), None)
        fault = FAULTS.get(code, "execution")
    await db.execute("""UPDATE delivery_window SET first_useful=coalesce(first_useful,?),
        finished=?,outcome=?,fault=? WHERE ref=?""",
        (now if useful else None, now if status != "running" else None, outcome, fault, reference(run_id)))


async def resume(journal, run_id, elapsed):
    try:
        async with asyncio.timeout(.5), journal._db(True) as db:
            await db.execute("""UPDATE delivery_window SET reconnects=reconnects+1,
                last_resume_ms=? WHERE ref=?""", (elapsed, reference(run_id)))
    except Exception:
        logging.getLogger(__name__).warning("重连采样不可用")


async def queue_sample(journal, task, attempt, start, first, finished, outcome, fault):
    # 只在释放执行租约后记录。采样失败不能导致队列重投。
    try:
        submitted = datetime.fromisoformat(task.enqueued_at).timestamp()
        async with asyncio.timeout(1), journal._db(True) as db:
            await db.execute("""INSERT OR REPLACE INTO delivery_window
                (ref,channel,submitted,started,first_useful,finished,outcome,fault,attempt)
                VALUES(?,'queue',?,?,?,?,?,?,?)""", (reference("queue/"+task.task_id), min(start, submitted),
                    start, first, finished, outcome, fault, attempt))
    except Exception:
        logging.getLogger(__name__).warning("队列采样不可用")


def _stats(rows):
    def durations(end):
        return [round(max(0, r[end]-r["submitted"])*1000, 2) for r in rows if r[end] is not None]
    return {"count": len(rows), "first_count": len(durations("first_useful")),
            "first_p95_ms": percentile(durations("first_useful")),
            "wait_p95_ms": percentile(durations("started")), "p95_ms": percentile(durations("finished"))}


async def report(journal):
    async with journal._db() as db:
        async with db.execute("SELECT * FROM delivery_window ORDER BY rowid DESC LIMIT 4096") as cursor:
            rows = await cursor.fetchall()
    groups = {}
    for channel in CHANNELS:
        group = [r for r in rows if r["channel"] == channel]
        done = [r for r in group if r["finished"] is not None and r["outcome"] not in {"retrying","skipped"}]
        groups[channel] = {
            "active": sum(r["outcome"]=="running" for r in group), "all": _stats(done),
            "success": _stats([r for r in done if r["outcome"] == "success"]),
            "failed": _stats([r for r in done if r["outcome"] in {"error","failed","interrupted"}]),
            "outcomes": dict(Counter(r["outcome"] for r in group)),
            "faults": dict(Counter(r["fault"] for r in group if r["fault"])),
            "reconnects": sum(r["reconnects"] for r in group),
            "resume_p95_ms": percentile([round(r["last_resume_ms"],2) for r in group if r["last_resume_ms"] is not None]),
            "redelivered": sum(r["attempt"] > 1 for r in group),
        }
    return {"scope": "shared_journal_window", "capacity": 4096, "channels": groups,
            "recent": [{k: r[k] for k in ("ref","channel","outcome","fault","attempt","reconnects")}
                       for r in rows[:10]]}
