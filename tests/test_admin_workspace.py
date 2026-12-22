import secrets
import httpx
from fastapi import FastAPI
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.presentation.rsi import register_rsi_routes
from app.presentation.retrieval_evaluation import register_retrieval_evaluation_routes
from tests.test_business_rsi import terminal
from tests.test_ag_ui_journal import body
from app.application.business_rsi import drain


async def test_admin_workspace(tmp_path,monkeypatch):
    api=FastAPI()
    register_rsi_routes(api, root=tmp_path/"reports", data_dir=tmp_path)
    register_retrieval_evaluation_routes(api,tmp_path)
    j=api.state.delivery_journal=AGUIJournal(tmp_path/"journal.db")
    j.business_enabled=True
    await terminal(j,"private-run",query="private-text",error=True)
    await j.reserve(body("second","session-b1","b1","private-text"),"b1","owner")
    await j.append("second","owner",[
        {"type":"TOOL_CALL_START","toolCallId":"private-tool","toolCallName":"product_search_tool"},
        {"type":"TOOL_CALL_END","toolCallId":"private-tool"},
        {"type":"TOOL_CALL_RESULT","toolCallId":"private-tool","content":"private-data"},
        {"type":"RUN_FINISHED","runId":"second","threadId":"session-b1"}])
    await drain(j)
    monkeypatch.delenv("GLOBEX_ADMIN_SECRET",raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://test/commerce/") as c:
        for path in ("rsi","rsi/traces","rsi/business","rsi/experiments","retrieval-evaluation","rsi/access"):
            assert (await c.get(path+"?buyer_id=ops")).status_code==403
        secret=secrets.token_hex(32)
        monkeypatch.setenv("GLOBEX_ADMIN_SECRET",secret)
        monkeypatch.setenv("GLOBEX_ADMIN_READERS","reader,ops")
        monkeypatch.setenv("RSI_REVIEWER_BUYERS","ops")
        def auth(actor,aud="globex-admin"):
            return {"Authorization":"Bearer "+IdentityPolicy("hmac",secret,audience=aud).issue(actor)}
        assert (await c.get("rsi/traces",headers=auth("ops","globex-api"))).status_code==401
        assert (await c.get("rsi/traces",headers=auth("buyer"))).status_code==403
        c.headers.update(auth("reader"))
        assert not (await c.get("rsi/access")).json()["canReview"]
        res=(await c.get("rsi/traces")).raise_for_status()
        assert "private" not in res.text and "product_search_tool" in res.text
        assert res.json()["total"]==2 and len(res.json()["items"])==2
        assert not (await c.get("rsi/traces?offset=20")).json()["items"]
        err=(await c.get("rsi/traces?status=error")).json()["items"]
        assert len(err)==1 and err[0]["case"]
        decision=dict(job=err[0]["case"],action="investigate",revision=0,evidence="a"*64)
        assert (await c.post("rsi/business/review",json=decision)).status_code==403
        c.headers.update(auth("ops"))
        assert (await c.get("rsi/access")).json()==dict(canReview=True,canOperate=False,canRollback=False)
        assert (await c.get("rsi/business?buyer_id=ops")).json()["canReview"]
        decision["revision"]=(await c.get("rsi/business?buyer_id=ops")).json()["items"][0]["revision"]
        assert (await c.post("rsi/business/review",json=decision)).status_code==200
        api.state.identity_policy=IdentityPolicy("hmac",secrets.token_hex(32))
        api.state.metrics_reader_buyers=("ops",)
        assert (await c.get("rsi/access")).status_code==401
