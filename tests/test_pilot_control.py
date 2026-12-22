"""试点闭环只使用临时账本、合成输入和确定性矩阵。"""
import asyncio
import json
import secrets
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.application.agents.product_candidate_projection import ProductCandidateProjection
from app.application.business_rsi import dashboard, drain
from app.application.usecases.joint_selection import incompatible_object
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.capability_registry import CapabilityRegistry
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.rsi_jobs import WebJobs
from app.infrastructure.rsi_store import RSIStore
from app.infrastructure.settings import local_embedding
from app.presentation.rsi import register_rsi_routes
from scripts.bootstrap import bootstrap
from tests.test_business_rsi import terminal
from tests.test_meta_optimizer import sequence
from tests.test_trade_store import stores, prepare, resolve


def test_group_replacement_and_recovery():
    p = ProductCandidateProjection("帐篷和睡袋")

    def batch(kind, key=None):
        assert p.apply(dict(tool="product_search_tool", query_conditions={"product_type":kind},
                            hits=[dict(product_id=key, sku_id=key+"-S1")] if key else [],
                            recovery={} if key else {"status":"confirm_intent","message":"暂无"}))

    batch("帐篷","P1001")
    batch("睡袋","P1002")
    assert [x["group_label"] for x in p.result["hits"]] == ["帐篷","睡袋"]
    assert p.verified_answer("P1001 和 P1002-S1") == "P1001 和 P1002-S1"
    batch("帐篷","P1003")
    assert "P1001" not in p.verified_answer("P1001")
    batch("睡袋")
    assert [x["product_id"] for x in p.result["hits"]] == ["P1003"]


@pytest.mark.parametrize("query,kind", [("自动喂粮机","宠物饮水机"),("磨豆机","手冲壶")])
def test_missing_object(query,kind):
    spec = SimpleNamespace(normalized_query=query,intent=SimpleNamespace(accessory=False,named_kind=None))
    assert incompatible_object(spec, kind, [kind])["status"] == "confirm_intent"
    assert not incompatible_object(spec, kind, [query])


def test_local_and_seeds(tmp_path):
    assert all(local_embedding("http://"+h+":8001/v1") for h in ("localhost","[::1]","embedding","192.168.0.2"))
    assert not local_embedding("https://example.org")
    first = bootstrap(tmp_path,lambda _: secrets.token_hex(16))
    assert len(first) == 5 and all(x[1]=="draft" for x in first)
    assert bootstrap(tmp_path,lambda _: pytest.fail("不能重置已有账号")) == first


async def test_ledger_and_callback(stores):
    from app.domain.order.ports.trade_store import TradeStoreError
    store = stores[0]
    order = (await resolve(store,await prepare(store)))["result"]["order_id"]
    payment = await store.payment_status(order,"buyer-1","local_ledger")
    assert payment["status"] == "succeeded" and payment["amount_minor"] == 25800
    with pytest.raises(TradeStoreError):
        await store.payment_status(order,"buyer-2")
    with pytest.raises(ValueError):
        await store.payments.get().parse_and_verify_webhook(headers={},raw_body=b"{}")


async def test_signed_payment_bound_to_ledger(stores):
    from dataclasses import replace
    from app.domain.order.ports.payment_gateway import PaymentIntentResult, PaymentWebhookEvent
    from app.infrastructure.payment import PaymentRouter, StripePaymentAdapter
    store = stores[0]

    class TestChannel(StripePaymentAdapter):
        async def create_intent(self, **args):
            return PaymentIntentResult("payment-ref", self.channel, "requires_action",
                                       args["amount_minor"], args["currency"])

    store.payments = PaymentRouter()
    store.payments.default = "stripe"
    store.payments.channels = {"stripe":TestChannel()}
    order = (await resolve(store,await prepare(store)))["result"]
    assert order["status"] == "AWAITING_PAYMENT"
    event = PaymentWebhookEvent("event-ref","payment-ref",order["order_id"],"stripe",
                                "payment.succeeded",25800,"CNY","transaction-ref")
    with pytest.raises(ValueError):
        await store.payments.get().parse_and_verify_webhook(headers={},raw_body=b"{}")
    with pytest.raises(ValueError):
        await store.payment_event(replace(event,amount_minor=1))
    await store.payment_event(event)
    await store.payment_event(event)
    assert (await store.get_order(order["order_id"],buyer_id="buyer-1"))["status"] == "CONFIRMED"


async def test_jobs_and_gate(tmp_path,monkeypatch):
    app = FastAPI()
    root = tmp_path/"reports"
    app.state.identity_policy = IdentityPolicy("hmac",secrets.token_hex(32))
    app.state.metrics_reader_buyers = ("ops","reviewer")
    monkeypatch.setenv("RSI_REVIEWER_BUYERS","reviewer")
    monkeypatch.setenv("CAPABILITY_PUBLISHER_BUYERS","ops")
    monkeypatch.setenv("RSI_DAILY_MODEL_LIMIT","1")
    j = AGUIJournal(tmp_path/"ag_ui_runs.db")
    j.business_enabled = True
    app.state.delivery_journal = j
    await terminal(j,"test",{"searchCompleted":True,"products":[]},query="SYNTHETIC_PRIVATE")
    await drain(j)
    item = (await dashboard(j,None))["items"][0]
    register_rsi_routes(app,root=root,data_dir=tmp_path)
    calls = sequence(monkeypatch,"win")
    url = "/commerce/rsi/"
    def auth(actor):
        return {"Authorization":"Bearer "+app.state.identity_policy.issue(actor),
                "Origin":"http://test","X-Globex-Client":"rsi"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",
                                 headers=auth("reviewer")) as c:
        async def wait(key):
            for _ in range(100):
                data = (await c.get(url+"jobs")).json()
                job = next(x for x in data["jobs"] if x["id"]==key)
                if job["status"]!="running":
                    assert job["status"]=="done", job
                    return job
                await asyncio.sleep(.05)
            pytest.fail("任务超时")
        cases = {"cases":[dict(id=item["id"],revision=item["revision"])]}
        start = url+"jobs/distill"
        assert (await c.post(start,json=cases,headers=auth("ops"))).status_code==403
        assert (await c.post(start,json=cases,headers={"Origin":"https://example.org"})).status_code==403
        draft = await wait((await c.post(start,json=cases)).json()["id"])
        assert "SYNTHETIC_PRIVATE" not in (root/("web-"+draft["id"])/"issues.json").read_text()
        request = {k:draft[k] for k in ("id","baseline","content_hash")}
        check = url+"jobs/evaluate"
        assert (await c.post(check,json=dict(request,profile="release"))).status_code==422
        assert (await c.post(check,json=dict(request,profile="dev",baseline="0"*64))).status_code==409
        job = await wait((await c.post(check,json=dict(request,profile="dev"))).json()["id"])
        assert len(calls)==1 and job["decision"]=="review_candidate"
        assert (await c.post(check,json=dict(request,profile="dev"))).status_code==409
        proof = {k:job[k] for k in ("id","archive","content_hash")}
        assert (await c.post(url+"jobs/review",json=dict(proof,decision="accept"))).status_code==200
        publish = url+"capabilities/publish"
        claim = dict(proof,expires_at=job["expires_at"])
        assert (await c.post(publish,json=claim)).status_code==403
        assert (await c.post(publish,json=claim,headers=auth("ops"))).status_code==409
        assert not CapabilityRegistry(tmp_path/"capabilities.db").inspect()
        folder = WebJobs(RSIStore(root,tmp_path)).folder(job["id"])
        path = folder/"candidate.json"
        original = path.read_bytes()
        path.write_text("{}")
        assert (await c.post(publish,json=claim,headers=auth("ops"))).status_code==409
        path.write_bytes(original)
        # 只验证临时库事务与审计，模拟签名结果不作为真实发布证据。
        monkeypatch.setattr(CapabilityRegistry,"_release_proof",lambda *_: {"fixture":True})
        assert (await c.post(publish,json=claim,headers=auth("ops"))).status_code==200
        item = (await c.get(url+"capabilities")).json()["items"][0]
        assert item["status"] == "published"
        revoke = {k:item[k] for k in ("kind","id","version")}
        assert (await c.post(url+"capabilities/revoke",json=dict(revoke,reason="测试"),headers=auth("ops"))).status_code==200
        assert (await c.get(url+"capabilities")).json()["items"][0]["status"]=="revoked"


async def test_historical_read_only(tmp_path):
    from scripts import meta_optimizer
    from tests.test_critic import fixture
    folder = tmp_path/"reports"/"run"
    await meta_optimizer.generate(folder,trajectory_dir=fixture(tmp_path))
    receipt = folder/"manifest.json"
    manifest = json.loads(receipt.read_bytes())
    manifest["code"][next(iter(manifest["code"]))] = "1"*64
    receipt.write_text(json.dumps(manifest))
    store = RSIStore(folder.parent,tmp_path)
    run = (await asyncio.to_thread(store.dashboard))["runs"][0]
    assert run["historical_source"] and not run["rounds"][0]["eligible"]
    (folder/"report.html").write_text("broken")
    assert (await asyncio.to_thread(store.dashboard))["skipped"]==1
