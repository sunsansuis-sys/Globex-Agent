import json
import asyncio

import httpx
import pytest
from fastapi import FastAPI

from app.application.business_rsi import backfill, dashboard, drain, feedback, review
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from tests.test_ag_ui_journal import body


async def terminal(j, run, state=None, *, buyer="b1", error=False, query="笔记本电脑"):
    await j.reserve(body(run, "session-"+buyer, buyer, query),buyer,"owner")
    await j.append(run,"owner",[
        {"type":"STATE_SNAPSHOT","snapshot":state or {}},
        {"type":"RUN_ERROR" if error else "RUN_FINISHED","runId":run,"threadId":"session-"+buyer}
    ])


async def test_history_runtime_and_privacy(tmp_path):
    j=AGUIJournal(tmp_path/"run.db")
    await terminal(j,"one",error=True,query="private-text-13345678901")
    await terminal(j,"two",{"searchCompleted":True,"products":[{"product_type":"笔记本支架"}]})
    assert await backfill(j)==2
    assert await backfill(j)==0
    j.business_enabled=True
    clarify={"shoppingTask":{"stage":"clarify","questions":{"ship_to":"国家"}}}
    await terminal(j,"three",clarify)
    await terminal(j,"four",clarify)
    await terminal(j,"five",{"searchCompleted":True,"products":[]})
    await terminal(j,"six",{"searchCompleted":True,"products":[{"pricing":{"within_budget":False}}]})
    await terminal(j,"seven",{"toolApprovals":[{"id":"confirm"}]},buyer="b2")
    await asyncio.gather(drain(j),drain(j))
    data=await dashboard(j,"b1")
    assert data["stats"]["total"]==6 and data["stats"]["cases"]==5
    assert {r["issue"] for r in data["items"]}=={"execution","mismatch","repeat","empty","budget"}
    assert all(r["sample"] and r["job"]=="done" for r in data["items"])
    assert not (await dashboard(j,"b2"))["items"]
    async with j._db() as db:
        rows=await db.execute_fetchall("SELECT * FROM training_samples")
        assert len(rows)==5 and all(not r["learning_allowed"] and r["split"]=="runtime" for r in rows)
        for r in rows:
            payload=json.loads(r["payload_json"])
            assert payload["target_output"] is None and payload["checks"]["retest"]
            assert "private-text" not in r["payload_json"] and "笔记本" not in r["payload_json"]
        assert not await db.execute_fetchall("SELECT * FROM strategy_candidates")
    await j.manage_history("b1",["session-b1"],"delete")
    assert (await dashboard(j,"b1"))["stats"]["total"]==0


async def test_feedback_ownership_revision_and_followup(tmp_path):
    j=AGUIJournal(tmp_path/"votes.db")
    j.business_enabled=True
    await terminal(j,"first")
    app=FastAPI()
    app.state.delivery_journal=j
    register_rsi_routes(app, preview=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test/commerce/rsi/") as c:
        url="feedback?buyer_id=b1"
        vote=dict(run="first",vote="wrong")
        assert (await c.post("feedback?buyer_id=b2",json=vote)).status_code==404
        assert (await c.post(url,json={**vote,"raw":"no"})).status_code==422
        for _ in range(2):
            assert (await c.post(url,json=vote)).status_code==200
            await drain(j)
        assert (await c.get(url+"&session_id=session-b1")).json()["votes"]=={"first":"wrong"}
        report=(await c.get("business?buyer_id=b1")).json()
        assert len(report["items"])==1 and report["stats"]["negative"]==1
        item=report["items"][0]
        decision=dict(job=item["id"],action="investigate",revision=item["revision"],evidence="f"*64)
        assert (await c.post("business/review",json=decision)).status_code==403
        auth=app.state.identity_policy=IdentityPolicy("hmac","x"*32)
        app.state.metrics_reader_buyers={"ops"}
        headers={"Authorization":"Bearer "+auth.issue("ops")}
        assert (await c.get("business?buyer_id=b1")).status_code==401
        assert (await c.post("business/review",headers=headers,json=decision)).status_code==403
        assert (await c.post(url,headers=headers,json=vote)).status_code==403
    await review(j,"ops",item["id"],item["revision"],"investigate","a"*64)
    with pytest.raises(ValueError):
        await review(j,"ops",item["id"],item["revision"],"fixed","a"*64)
    await review(j,"ops",item["id"],item["revision"]+1,"fixed","b"*64)
    # Windows 时钟可能在两次事务之间保持同一刻度，模拟明确晚于修复的请求。
    await asyncio.sleep(0.05)
    await terminal(j,"second")
    await feedback(j,"b1","second","helpful")
    await drain(j)
    row=(await dashboard(j,"b1"))["items"][0]
    assert row["followup"] and row["review"]=="fixed"
    await feedback(j,"b1","first","")
    await drain(j)
    assert not (await dashboard(j,"b1"))["items"]


async def test_disabled_and_worker_isolation(tmp_path):
    j=AGUIJournal(tmp_path/"off.db",learning_enabled=True)
    await terminal(j,"one",error=True)
    await drain(j)
    assert (await dashboard(j,None))["stats"]["total"]==0
    async with j._db() as db:
        assert (await j._one(db,"SELECT status FROM learning_jobs"))["status"]=="pending"
