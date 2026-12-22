import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI

from app.application import rsi_ai_review as audit, business_rsi
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.rsi_review_trial import add


@pytest.fixture
def journal(tmp_path, monkeypatch):
    j = AGUIJournal(tmp_path / "isolated.db")
    j.business_enabled = True
    monkeypatch.setenv("IDENTITY_MODE", "hmac")
    monkeypatch.setenv("METRICS_READER_BUYERS", "trial")
    monkeypatch.setenv("RSI_REVIEWER_BUYERS", "trial")
    monkeypatch.setenv("LLM_GATEWAY_HA_ENABLED", "1")
    monkeypatch.setenv("LLM_GATEWAY_BACKUP_API_KEY", "test")
    monkeypatch.setenv("LLM_GATEWAY_BACKUP_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_GATEWAY_BACKUP_MODEL", "gpt-5.4-mini")
    return j


def issue():
    return dict(verdict="issue", title="测试", observation="偏差", hypothesis="猜测",
                improvement="改进", retest="复测", references=[
                    dict(source="需求", quote="目标"), dict(source="回答", quote="回复")])


@pytest.mark.parametrize("patch", [
    {"verdict":"invalid"}, {"title":"sk-test12345678"}, {"hypothesis":" "},
    {"references":[{"source":"需求","quote":"假引文"}]}, {"execute":"不要执行"},
    {"references":[{"source":"需求","quote":"目标"}]}, {"observation":"联系方式 13800000000"},
])
def test_untrusted_report_rejected(patch):
    with pytest.raises(ValueError):
        audit.reviewer.validate(json.dumps({**issue(), **patch}), {"需求":"目标", "回答":"回复"})


async def test_automatic_scan_no_label_no_vote_isolated_and_at_most_once(journal, monkeypatch):
    await audit.initialize(journal)
    seen = []

    async def inspect(facts):
        seen.append(facts)
        await asyncio.sleep(.02)
        return audit.reviewer.validate(json.dumps(issue()), facts)

    monkeypatch.setattr(audit.reviewer, "inspect", inspect)
    await add(journal, "history", "目标", ["旧款"], "回复")
    assert not await audit.step(journal, audit.authorized_actor)
    await audit.configure(journal, "trial", "next", 1)
    await add(journal, "other", "目标", ["甲"], "回复", actor="other")
    await add(journal, "fresh", "目标", ["甲"], "回复")
    await add(journal, "later", "目标", ["乙"], "回复")
    await business_rsi.drain(journal)
    assert (await business_rsi.dashboard(journal, None))["stats"]["cases"] == 0
    await asyncio.gather(*(audit.step(journal,audit.authorized_actor) for _ in range(3)))
    assert len(seen)==1 and set(seen[0])=={"需求","回答","调用","商品1"}
    assert "甲" in seen[0]["商品1"]
    report=await audit.status(journal,"trial")
    assert report["remaining"]==0 and len(report["items"])==1
    assert report["items"][0]["state"]=="issue" and "回复" not in str(report)
    assert not (await audit.status(journal,"other"))["items"]
    await journal.manage_history("trial", ["session-fresh"], "delete")
    assert not (await audit.status(journal,"trial"))["items"]


async def test_stop_sensitive_and_network(journal,monkeypatch):
    await audit.initialize(journal)
    seen=[]
    async def inspect(facts):
        seen.append(facts)
        raise TimeoutError()
    monkeypatch.setattr(audit.reviewer, "inspect", inspect)
    await audit.configure(journal, "trial", "next", 5)
    await audit.configure(journal, "trial", "stop", 1)
    await add(journal, "private", "手机 13800000000", ["甲"], "回复")
    assert not await audit.step(journal, audit.authorized_actor)
    await audit.configure(journal,"trial","latest",1)
    await audit.step(journal,audit.authorized_actor)
    assert (await audit.status(journal,"trial"))["items"][0]["state"]=="skipped" and not seen
    await add(journal,"timeout","目标",["乙"],"回复")
    await audit.configure(journal,"trial","latest",1)
    await audit.step(journal,audit.authorized_actor)
    assert (await audit.status(journal,"trial"))["items"][0]["state"]=="unavailable"
    with pytest.raises(ValueError):
        await audit.configure(journal,"trial","latest",1)
    assert not await audit.step(journal,audit.authorized_actor) and len(seen)==1


async def test_signed_opt_in_and_worker(journal, monkeypatch):
    app=FastAPI()
    app.state.delivery_journal=journal
    auth=app.state.identity_policy=IdentityPolicy("hmac","x"*32)
    app.state.metrics_reader_buyers={"trial","observer"}
    register_rsi_routes(app)
    async def inspect(facts):
        return audit.reviewer.validate(json.dumps(issue()),facts)
    monkeypatch.setattr(audit.reviewer,"inspect",inspect)
    url="/commerce/rsi/ai-review"
    plan={"mode":"next","count":1}
    headers={"Authorization":"Bearer "+auth.issue("trial"),"Origin":"http://localhost","X-Globex-Client":"rsi"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://localhost") as client:
        assert (await client.get(url)).status_code==401
        assert (await client.get(url,headers={"Authorization":"Bearer "+auth.issue("observer")})).status_code==403
        assert (await client.post(url,json=plan,headers={**headers,"Origin":"https://invalid"})).status_code==403
        assert (await client.post(url,json={**plan,"actor":"other"},headers=headers)).status_code==422
        assert (await client.post(url,json=plan,headers=headers)).json()["remaining"]==1
        assert (await client.post(url,json=plan,headers=headers)).status_code==409
        await add(journal,"new","目标",["甲"],"回复")
        runner=asyncio.create_task(business_rsi.watch(journal))
        try:
            async with asyncio.timeout(6):
                while True:
                    reply=(await client.get(url,headers=headers)).json()
                    if reply["items"] and reply["items"][0]["state"]=="issue":
                        break
                    await asyncio.sleep(.05)
        finally:
            runner.cancel()
            await asyncio.gather(runner,return_exceptions=True)
        assert "回复" not in str(reply) and reply["remaining"]==0
        assert not (await business_rsi.dashboard(journal,None))["stats"]["cases"]


async def test_revocation_and_target_guard(journal, monkeypatch):
    await audit.initialize(journal)
    await audit.configure(journal,"trial","next",5)
    await add(journal,"r","目标",["甲"],"回复")
    monkeypatch.setenv("RSI_REVIEWER_BUYERS","")
    assert not await audit.step(journal,audit.authorized_actor)
    assert (await audit.status(journal,"trial"))["remaining"]==0
    monkeypatch.setenv("LLM_GATEWAY_BACKUP_URL","https://invalid")
    with pytest.raises(ValueError):
        await audit.configure(journal,"trial","latest",1)
