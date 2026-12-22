"""跨入口反例与沙箱双账测试，全部使用临时目录和合成买家。"""
import json
from dataclasses import replace

import pytest

from app.infrastructure.commerce.sandbox_desk import SandboxDesk
from scripts.delivery_check import buyer_check, repeated_load
from tests.test_buyer_journey import shop, confirmation_env, order_request, body, decision, prepare
from scripts.eval.data_quality import validate_catalog_products


async def chat(shop, key, text):
    shop.agent.ask = False
    shop.agent.query = "背包"
    response = await shop.client.post("/commerce/ag-ui/run", json=body(key, "session-1", "buyer-1", text))
    frames = [json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: ")]
    assert frames[-1]["type"] == "RUN_FINISHED"
    return [f["snapshot"] for f in frames if f["type"] == "STATE_SNAPSHOT"][-1]


async def test_bound_purchase(shop):
    first = await chat(shop, "open", "比较背包，单价不超过500元")
    item = first["products"][0]
    line = dict(product_id=item["product_id"], sku_id=item["default_sku_id"], quantity=1)
    quote = await shop.service.quote(**line, ship_to="CN", target_currency="CNY", price_max_major=500)
    pricing = {k: quote[k] for k in ("price_scope", "price_max_major", "currency", "quote_id")}
    card = await prepare(shop, items=[line], pricing=pricing)
    assert card["payload"]["selection_version"] == "open"
    second = await chat(shop, "change", "第一款太贵了")
    assert line["product_id"] in second["shoppingTask"]["feedback"]["rejected"]
    before = await shop.store.get_inventory()
    for suffix in ("", "/async"):
        r = await shop.client.post("/commerce/intents" + suffix,
            json=dict(shopping_session_id="session-1", buyer_id="buyer-1", raw_query="继续核对背包"))
        assert r.status_code == 409
    visual = await shop.client.post("/commerce/catalog/visual-search?buyer_id=buyer-1",
        json=dict(query="背包", session_id="session-1"))
    assert visual.status_code == 200, visual.text
    assert visual.json()["hits"]
    assert all(x["product_id"] != line["product_id"] and x["pricing"]["unit_major"] < quote["unit_major"]
               for x in visual.json()["hits"])
    r = await shop.client.post("/commerce/confirmations/orders", json=order_request(items=[line]))
    assert r.status_code == 409
    r = await shop.client.post(f"/commerce/confirmations/{card['confirmation_id']}/resolve", json=decision(card))
    assert r.status_code == 409
    assert before == await shop.store.get_inventory()


def test_pilot_evidence_cannot_be_missing_or_replayed(tmp_path):
    assert not buyer_check({}) and not repeated_load([])
    path = tmp_path/"load.json"
    path.write_text("{}")
    assert not repeated_load([path]*3)


async def test_pending_version_changes(shop):
    first = await chat(shop, "base", "比较背包，单价不超过500元")
    p = first["products"][0]
    line = dict(product_id=p["product_id"], sku_id=p["default_sku_id"], quantity=1)
    quote = await shop.service.quote(**line, ship_to="CN", target_currency="CNY", price_max_major=500)
    binding = {k:quote[k] for k in ("price_scope", "price_max_major", "currency", "quote_id")}
    card = await prepare(shop, items=[line], pricing=binding)
    await chat(shop, "next", "仍然比较背包，单价不超过500元")
    response = await shop.client.post(f"/commerce/confirmations/{card['confirmation_id']}/resolve", json=decision(card))
    assert response.status_code == 409 and response.json()["detail"]["code"] == "TASK_CHANGED"
    updated = await prepare(shop, "new-key", items=[line], pricing=binding)
    url = f"/commerce/confirmations/{updated['confirmation_id']}/resolve"
    results = [(await shop.client.post(url, json=decision(updated))).json() for _ in range(2)]
    assert results[0]["order"]["order_id"] == results[1]["order"]["order_id"]


async def test_read_only_boundary(shop):
    card = await prepare(shop)
    api = shop.client._transport.app
    api.state.pilot_read_only = True
    assert (await shop.client.get("/commerce/access")).json()["read_only"]
    for route in ("confirmations/orders", "intents", "intents/async", "ag-ui/run", "automations",
                  "shopping-forms", "unknown", f"confirmations/{card['confirmation_id']}/resolve"):
        assert (await shop.client.post("/commerce/" + route, json=decision(card))).status_code == 403
    r = await shop.client.post("/commerce/catalog/visual-search?buyer_id=buyer-1", json=dict(query="背包"))
    assert r.status_code == 200 and r.json()["hits"]


async def test_quarantine(confirmation_env):
    products = await confirmation_env.products.list_all()
    p = next(p for p in products if p.mapping_conflict)
    assert not validate_catalog_products([p])
    for invalid in (replace(p, rejected_mapping=""), replace(p, canonical_product_id=p.rejected_mapping),
                    replace(p, mapping_conflict=False, rejected_mapping="")):
        assert validate_catalog_products([invalid])


async def test_linked_refund(tmp_path):
    d = SandboxDesk(tmp_path)
    snap = d.overview()["snapshot"]
    d.sync(snap)
    card = await d.prepare(["demo-cup"], "purchase", snap)
    key = card["id"], card["snapshot_hash"]
    await d.buyer_action(*key)
    intent = d.overview()["approvals"][0]["buyer_order"]
    d = SandboxDesk(tmp_path)
    await d.buyer_action(*key)
    with pytest.raises(ValueError):
        await d.buyer_action(*key, reverse=True)
    order = (await d.resolve(*key, True))["checkout"]["order"]["id"]
    with pytest.raises(ValueError):
        d.apply(key[0], order, 1, "refund", "early")
    for version, action in enumerate(["ship", "deliver", "return", "receive", "refund"], 1):
        assert d.apply(key[0], order, version, action, action)
        assert not d.apply(key[0], order, version, action, action)
    await d.buyer_action(*key, reverse=True)
    await d.buyer_action(*key, reverse=True)
    state = await d.reconcile()
    assert not state["issues"] and state["net_minor"] == 0 and state["stock"]["demo-cup"]["stock"] == 10
    assert state["approvals"][0]["buyer_order"] == intent and state["approvals"][0]["buyer_reversed"]
    from app.infrastructure.commerce.sandbox_buyer import BUYER, buyer_service
    async with buyer_service(d.buyer_path, {"demo-cup":3900}, {"demo-cup":10}) as (_, store):
        assert (await store.get_inventory())["demo-cup"] == 10
        assert (await store.get_order(intent, buyer_id=BUYER))["status"] == "CANCELLED"
