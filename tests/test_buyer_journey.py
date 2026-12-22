"""G1 买家旅程。只有模型决策使用脚本，商品、表单、事件、订单和库存走现有业务实现。"""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from agentscope.event import ReplyStartEvent, ReplyEndEvent
from agentscope.message import AssistantMsg
from sqlalchemy import update

from app.application.agent_runtime import AGUIRuntime
from app.application.agents.orchestrator import MainAgentOrchestrator
from app.application.tools.shopping_form_tool import build_shopping_form_tool
from app.application.usecases.order_usecases import CancelOrderUseCase, QueryOrderUseCase
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.sql.repositories import SqlSessionStore
from app.infrastructure.persistence.sql.trade_tables import SkuInventoryRow, TradeConfirmationRow
from app.infrastructure.shopping_forms import ShoppingFormStore
from tests.test_ag_ui import ScriptedAgent, Sessions, EmptyPreferences
from tests.test_ag_ui_journal import body
from tests.test_confirmation_routes import order_request, decision
from tests.trade_test_helpers import confirmation_env  # noqa: F401

BASE = "/commerce/confirmations"
OWNER = dict(buyer_id="buyer-1", session_id="session-1")


class JourneyAgent(ScriptedAgent):
    async def reply_stream(self, inputs, yield_final_msg=False):
        if not self.ask:
            async for event in super().reply_stream(inputs, yield_final_msg):
                yield event
            return
        self.ask = False
        yield ReplyStartEvent(session_id="session-1", reply_id="ask", name=self.name)
        result = await build_shopping_form_tool(self.forms, self.bus)("补充条件", [
            dict(id="query", type="text", label="要买什么", required=True),
            dict(id="budget", type="number", label="商品单价上限", unit="CNY"),
            dict(id="ship_to", type="text", label="收货地区"),
        ])
        assert json.loads(result.content[0].text)["status"] == "awaiting_input"
        yield ReplyEndEvent(session_id="session-1", reply_id="ask")
        yield AssistantMsg(self.name, "请补充选购条件。")


@pytest.fixture
async def shop(tmp_path, monkeypatch, confirmation_env):
    monkeypatch.setenv("LLM_API_KEY", "offline-placeholder")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.presentation import server
    e = confirmation_env
    e.products.bind_inventory(e.store.get_inventory)
    agent = JourneyAgent(e.bus)
    agent.usecase = type(agent.usecase)(e.products)
    agent.forms = ShoppingFormStore(tmp_path/"forms.db")
    agent.ask = True
    sessions = Sessions(agent)
    sessions._main_factory = SimpleNamespace(shopping_form_store=agent.forms)
    orch = MainAgentOrchestrator(sessions, e.bus, EmptyPreferences())
    runtime = AGUIRuntime(AGUIJournal(tmp_path/"runs.db"), orch, e.service)
    identity = IdentityPolicy("hmac", os.urandom(32).hex())
    container = SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path, session_owner_binding=True),
        identity_policy=identity, session_store=SqlSessionStore(e.engine), bus=e.bus, backplane=None,
        startup=runtime.startup, shutdown=runtime.shutdown, orchestrator=orch, ag_ui_runtime=runtime,
        confirmations=e.service, product_repo=e.products, trade_store=e.store, query_order=QueryOrderUseCase(e.store),
        cancel_order=CancelOrderUseCase(e.service))
    monkeypatch.setattr(server, "build_container", AsyncMock(return_value=container))
    api = server.build_app()
    async with api.router.lifespan_context(api):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local",
               headers={"Authorization":"Bearer "+identity.issue("buyer-1")}) as client:
            yield SimpleNamespace(**vars(e), client=client, agent=agent,
                                  other={"Authorization":"Bearer "+identity.issue("buyer-2")})


async def prepare(shop, key="checkout-1", **changes):
    r = await shop.client.post(BASE+"/orders", headers={"Idempotency-Key":key}, json=order_request(**changes))
    assert r.status_code == 200, r.status_code
    return r.json()["confirmation"]


async def resolve(shop, card, **changes):
    r = await shop.client.post(f"{BASE}/{card['confirmation_id']}/resolve", json=decision(card, **changes))
    assert r.status_code == 200, r.status_code
    return r.json()["confirmation"]


async def test_retry_same_checkout_after_lost_response(shop):
    # 同一份确认请求被网络重送，不能得到两个各自可批准的操作。
    one, two = await asyncio.gather(prepare(shop), prepare(shop))
    assert one["confirmation_id"] == two["confirmation_id"]
    conflict = await shop.client.post(BASE+"/orders", headers={"Idempotency-Key":"checkout-1"},
        json=order_request(items=[dict(product_id="P1001",sku_id="P1001-S1",quantity=2)]))
    assert conflict.status_code == 409
    await resolve(shop, one, approved=False)
    assert (await prepare(shop))["status"] == "rejected"
    assert (await prepare(shop,"repurchase"))["confirmation_id"] != one["confirmation_id"]


async def test_checkout_retry_after_sellout_and_separate_owners(shop):
    key = "same-key"
    headers = {"Idempotency-Key": key}
    other = await shop.client.post(
        BASE + "/orders", headers={**shop.other, **headers},
        json=order_request(buyer_id="buyer-2", session_id="other-session"),
    )
    assert other.status_code == 200
    same_buyer = await prepare(shop, key, session_id="session-2")
    sku = "P1001-S1"
    quantity = (await shop.store.get_inventory([sku]))[sku]
    items = [dict(product_id="P1001", sku_id=sku, quantity=quantity)]
    card = await prepare(shop, key, items=items)
    assert len({c["confirmation_id"] for c in
                (other.json()["confirmation"], same_buyer, card)}) == 3
    receipt = await resolve(shop, card)
    assert (await shop.store.get_inventory([sku]))[sku] == 0
    assert (await prepare(shop, key, items=items))["result"] == receipt["result"]
    denied = await shop.client.post(
        BASE + "/orders", headers={"Idempotency-Key": "another"}, json=order_request(),
    )
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "INSUFFICIENT_STOCK"
    assert (await shop.store.list_orders(buyer_id="buyer-1"))["total"] == 1


async def test_cancelled_in_another_session_refreshes_original_card(shop):
    original = await prepare(shop)
    receipt = await resolve(shop, original)
    oid = receipt["result"]["order_id"]
    pending = []
    for session in ("session-1","session-2"):
        response = await shop.client.post(f"/commerce/orders/{oid}/cancel",
                                         json=dict(OWNER,session_id=session,reason="调整计划"))
        pending.append(response.json()["confirmation"])
    await resolve(shop,pending[1],session_id="session-2")
    listed = (await shop.client.get(BASE,params=OWNER)).json()["confirmations"]
    assert len(listed)==2
    assert all(c.get("current_order_status")=="CANCELLED" for c in listed)
    assert not (await shop.service.agent_state("buyer-1","session-1"))["pending_confirmations"]
    # 历史操作回执保持原样，当前订单状态在另一字段返回。
    detail = (await shop.client.get(f"{BASE}/{original['confirmation_id']}",params=OWNER)).json()["confirmation"]
    assert detail["result"]==receipt["result"] and detail["current_order_status"]=="CANCELLED"


@pytest.mark.parametrize("change", ["snapshot", "spec"])
async def test_changed_confirmation_or_spec_never_debits(shop,change):
    card = await prepare(shop)
    stock = await shop.store.get_inventory(["P1001-S1"])
    async with shop.engine.begin() as conn:
        if change=="snapshot":
            payload = card["payload"]
            payload["shipping_address"]["city"]="已变更"
            await conn.execute(update(TradeConfirmationRow).where(
                TradeConfirmationRow.confirmation_id==card["confirmation_id"]).values(payload=payload))
        else:
            await conn.execute(update(SkuInventoryRow).where(
                SkuInventoryRow.sku_id=="P1001-S1").values(title="同价不同规格"))
    result = await shop.client.post(f"{BASE}/{card['confirmation_id']}/resolve", json=decision(card))
    assert result.status_code == 409
    assert await shop.store.get_inventory(["P1001-S1"]) == stock
    assert (await shop.store.list_orders(buyer_id="buyer-1"))["total"]==0


async def test_buyer_journey(shop):
    client = shop.client
    async def send(run,query):
        reply = await client.post("/commerce/ag-ui/run", json=body(run,"session-1","buyer-1",query))
        assert reply.status_code==200
        frames = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["type"]=="RUN_FINISHED"
        return [f["snapshot"] for f in frames if f["type"]=="STATE_SNAPSHOT"][-1]

    await send("ask","想买旅行用品，请帮我缩小范围")
    form = (await client.get("/commerce/shopping-forms",params=OWNER)).json()["form"]
    action = dict(session_id="session-1",expected_revision=1,request_id="form-action",
                  action=dict(name="applyShoppingRequirements",surfaceId=form["form_id"],
                              sourceComponentId="root",timestamp="2026-12-17T00:00:00Z",
                              context=dict(requirements=dict(query="旅行三件套",budget=500,ship_to="CN"))))
    path = "/commerce/shopping-forms/"+form["form_id"]+"/actions?buyer_id=buyer-1"
    submission = (await client.post(path,json=action)).json()
    assert (await client.post(path,json=action)).json()==submission
    assert "500" in submission["query"] and "CN" in submission["query"]
    state = await send("search",submission["query"])
    products = state["products"]
    assert len({p["product_id"] for p in products})>=2
    item = next(p for p in products if p["product_id"]=="P1001")
    sku = item["skus"][0]
    sid = sku["sku_id"]
    async def stock():
        return (await shop.store.get_inventory([sid]))[sid]
    before = await stock()
    assert before==sku["stock"] and sku["price_major"]<=500
    favorite = "/commerce/favorites/" + item["product_id"]
    buyer = {"buyer_id": OWNER["buyer_id"]}
    saved = await client.put(favorite, params=buyer, json={"product": item})
    assert saved.json()["products"] == [item]
    for endpoint in ("favorites", "preferences", "automations", "ag-ui/sessions"):
        denied = await client.get("/commerce/" + endpoint, params=buyer, headers=shop.other)
        assert denied.status_code == 403, endpoint
    assert (await client.delete(favorite, params=buyer, headers=shop.other)).status_code == 403
    other = await client.get("/commerce/favorites", params={"buyer_id": "buyer-2"}, headers=shop.other)
    assert other.json()["products"] == []
    assert (await client.get("/commerce/favorites", params=buyer)).json()["products"] == [item]
    assert (await client.delete(favorite, params=buyer)).json()["products"] == []
    card = await prepare(shop, items=[dict(product_id=item["product_id"],sku_id=sid,quantity=1)])
    assert await stock()==before and card["status"]=="pending"
    assert card["payload"]["total_amount_minor"]==round(sku["price_major"]*100)
    assert (await client.get(BASE,params=OWNER,headers=shop.other)).status_code==403
    assert (await client.get("/commerce/ag-ui/runs/search",params={"buyer_id":"buyer-1"},headers=shop.other)).status_code==403
    denied = await client.post(f"{BASE}/{card['confirmation_id']}/resolve",
                               json=decision(card), headers=shop.other)
    assert denied.status_code == 403
    assert await stock() == before
    assert (await shop.store.list_orders(buyer_id="buyer-1"))["total"] == 0
    a,b = await asyncio.gather(resolve(shop,card),resolve(shop,card))
    oid = a["result"]["order_id"]
    assert b["result"]["order_id"]==oid and await stock()==before-1
    path = "/commerce/orders/"+oid
    assert (await client.get(path,params={"buyer_id":"buyer-2"},headers=shop.other)).status_code==404
    assert (await client.get(path,params={"buyer_id":"buyer-1"})).json()["status"]=="CONFIRMED"
    cancel = (await client.post(path+"/cancel",json=dict(OWNER,reason="改选其他规格"))).json()["confirmation"]
    assert await stock()==before-1
    a,b = await asyncio.gather(resolve(shop,cancel),resolve(shop,cancel))
    assert a["result"]==b["result"] and a["result"]["status"]=="CANCELLED"
    assert await stock()==before
    listing = (await client.get("/commerce/orders",params={"buyer_id":"buyer-1","status":"CANCELLED"})).json()
    assert listing["total"]==1 and listing["orders"][0]["order_id"]==oid
