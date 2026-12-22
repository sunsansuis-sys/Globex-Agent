"""管理端轮次视图，仅读取结构化事件，不返回输入、回答、工具参数和思考正文。"""
import json

from app.application.business_rsi import ISSUES
from app.application.trajectory_analysis import journal_trace
from app.domain.learning import digest


async def page(journal, offset, status):
    items = []
    where = " WHERE r.status=?" if status != "all" else ""
    params = (status,) if where else ()
    async with journal._db() as db:
        await db.execute("BEGIN")
        total = (await journal._one(db, "SELECT count(*) FROM agui_runs r" + where, params))[0]
        rows = await db.execute_fetchall("""SELECT r.run_id,r.session_id,r.buyer_id,r.created_at,r.updated_at,
            r.last_seq,r.status,b.issue,b.dirty,b.job_id,
            CASE WHEN json_valid(r.projection_json) THEN
            json_array_length(r.projection_json,'$.state.toolApprovals') END pending
            FROM agui_runs r LEFT JOIN business_runs b USING(run_id)""" + where +
            " ORDER BY r.created_at DESC,r.rowid DESC LIMIT 20 OFFSET ?", (*params,offset))
        for row in rows:
            steps = []
            partial = row["last_seq"] > 1000
            # 只投影归因所需字段，限制每轮读取量，长轨迹明确标注截断。
            events = await db.execute_fetchall("""SELECT seq,json_object(
                'type',json_extract(event_json,'$.type'),'name',json_extract(event_json,'$.name'),
                'toolCallName',json_extract(event_json,'$.toolCallName'),
                'toolCallId',json_extract(event_json,'$.toolCallId'),
                'code',json_extract(event_json,'$.code'),
                'value',CASE WHEN json_extract(event_json,'$.name') IN ('agent.dispatch','activity.upsert')
                THEN json_object('kind',json_extract(event_json,'$.value.kind'),
                    'agent',json_extract(event_json,'$.value.agent'),'runId',json_extract(event_json,'$.value.runId'),
                    'toolCallId',json_extract(event_json,'$.value.toolCallId'),
                    'status',json_extract(event_json,'$.value.status'),
                    'startedAt',json_extract(event_json,'$.value.startedAt'),
                    'finishedAt',json_extract(event_json,'$.value.finishedAt')) ELSE json('{}') END)
                FROM agui_events WHERE run_id=? AND json_valid(event_json) ORDER BY seq LIMIT 1000""",
                (row["run_id"],))
            try:
                trace = journal_trace(1, dict(row), [(n,json.loads(data)) for n,data in events])
                for step in trace.steps:
                    steps.append({k:step[k] for k in ("seq","kind","agent","tool","status","elapsed_ms") if k in step})
                partial |= row["status"] != "running" and trace.primary == "evidence_gap"
            except (TypeError, ValueError, KeyError, AttributeError):
                partial = True
            items.append(dict(id=digest(["business",row["buyer_id"],row["run_id"]])[:16],
                session=digest([row["buyer_id"],row["session_id"]])[:10], created=row["created_at"],
                elapsed=max(0,round(1000*(row["updated_at"]-row["created_at"]))),
                status=row["status"], count=row["last_seq"], partial=partial, steps=steps,
                case=None if row["dirty"] else row["job_id"],
                reason="待分析" if row["dirty"] else ISSUES[row["issue"]][0] if row["issue"] in ISSUES else ""))
    return {"items":items,"total":total}
