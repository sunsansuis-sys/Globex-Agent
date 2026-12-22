"""G2 合成目录、真实交易底座与确定性工具回归。"""
from dataclasses import replace
import json

import pytest

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from tests.test_confirmation_routes import route_env, order_request, decision  # noqa: F401
from tests.trade_test_helpers import confirmation_env  # noqa: F401


@pytest.fixture(scope="module")
def catalog():
    return CatalogSearchUseCase(InMemoryProductRepository())


@pytest.mark.parametrize("scope,qty,dest,limit,accept", [
    ("unit", 1, "CN", 80, True),
    ("landed", 1, "CN", 80, False),
    ("landed", 1, "CN", 94, True),
    ("landed", 1, "US", 94, False),
    ("landed", 1, "US", 134, True),
    ("unit", 2, "CN", 69, True),
    ("subtotal", 2, "CN", 137.99, False),
    ("subtotal", 2, "CN", 138, True),
    ("landed", 2, "CN", 177.99, False),
    ("landed", 2, "CN", 178, True),
])
async def test_budget_boundary(catalog, scope, qty, dest, limit, accept):
    spec = ProductSearchSpec(product_id="P1033", ship_to=dest, quantity=qty,
                             price_scope=scope, price_max_major=limit)
    result = await catalog.execute(spec)
    assert bool(result["hits"]) is accept
    if not accept:
        assert result["filtered_out"][0]["reason"] == "over_price_cap"
        return
    hit = result["hits"][0]
    pricing = hit["pricing"]
    assert pricing["sku_id"] == hit["default_sku_id"]
    assert pricing["subtotal_major"] == 69 * qty
    assert pricing["within_budget"] is True
    assert pricing["landed_total_major"] == (178 if qty == 2 else 94 if dest == "CN" else 134)


async def test_legacy_price_and_unquotable(catalog):
    spec = ProductSearchSpec(product_id="P1033", price_max_major=80, ship_to="CN")
    assert (await catalog.execute(spec))["hits"][0]["price_major"] == 69
    with pytest.raises(ValueError, match="配送"):
        await catalog.execute(replace(spec, ship_to=None, price_scope="landed"))
    for invalid in (dict(quantity=True), dict(quantity=0), dict(quantity=1.5), dict(quantity=10001),
                    dict(price_scope="unknown"), dict(target_currency="ZZZ")):
        with pytest.raises(ValueError):
            replace(spec, **invalid)


async def test_sku_currency_and_quantity(catalog):
    spec = ProductSearchSpec(product_id="P1001", target_currency="USD", ship_to="CN", quantity=3)
    card = (await catalog.execute(spec))["hits"][0]
    for sku in card["skus"]:
        if sku["stock"] < 3:
            continue
        exact = replace(spec, sku_id=sku["sku_id"])
        hit = (await catalog.execute(exact))["hits"][0]
        quote = hit["pricing"]
        assert quote["sku_id"] == sku["sku_id"] and quote["currency"] == "USD"
        assert quote["subtotal_major"] == round(round(sku["price_major"]*100)*3/7.1)/100
        assert quote["subtotal_major"] == hit["landed_price"]["subtotal_major"]
        assert not (await catalog.execute(replace(exact, quantity=sku["stock"]+1)))["hits"]
        assert not (await catalog.execute(replace(exact, price_scope="subtotal",
            price_max_major=quote["subtotal_major"]-0.01)))["hits"]


async def test_requote_and_approve(route_env):
    env, client = route_env
    path = "/commerce/confirmations"
    params = dict(buyer_id="buyer-1")
    item = order_request()["items"][0]
    before = await env.store.get_inventory([item["sku_id"]])
    body = dict(**item, ship_to="CN", target_currency="CNY", price_scope="landed", price_max_major=500)
    async def preview(**change):
        response = await client.post(path+"/quote", params=params, json={**body, **change})
        assert response.status_code == 200, response.text
        return response.json()["pricing"]
    p = await preview()
    for edit in (dict(quantity=2), dict(ship_to="US"), dict(target_currency="USD"),
                 dict(price_max_major=1)):
        other = await preview(**edit)
        assert p["quote_id"] != other["quote_id"]
        binding = {k: other[k] for k in ("price_scope", "price_max_major", "quote_id", "currency")}
        result = await client.post(path+"/orders", json=order_request(pricing=binding))
        if "target_currency" not in edit:
            assert result.status_code == 409
    assert (await env.store.list_orders(buyer_id="buyer-1"))["total"] == 0
    assert await env.store.get_inventory([item["sku_id"]]) == before
    binding = {k: p[k] for k in ("price_scope", "price_max_major", "quote_id", "currency")}
    saved = await client.post(path+"/orders", json=order_request(pricing=binding))
    assert saved.status_code == 200
    card = saved.json()["confirmation"]
    assert card["payload"]["pricing"] == p
    assert card["payload"]["total_amount_minor"] == p["source_unit_minor"]
    result = await client.post(path+"/"+card["confirmation_id"]+"/resolve", json=decision(card))
    assert result.status_code == 200
    assert result.json()["order"]["total_amount_minor"] == p["source_unit_minor"]


@pytest.mark.parametrize("text,expected", [
    ("P1033 寄到中国，到手价不超过80元", False),
    ("P1033 买两件送到中国，商品合计不超过138元", True),
    ("P1033 买2件送到中国，含运税预算177元", False),
    ("P1033 买2件送到中国，含运税预算178元", True),
    ("P1033 送到美国，单价不超过80元", True),
])
async def test_explicit_request_survives_omitted_tool_fields(catalog, text, expected):
    from app.application.harness.search_governance import search_turn
    from app.application.tools.product_search_tool import build_product_search_tool
    from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
    from app.infrastructure.eventbus import TradeEventBus
    token = ShoppingContext.set(ShoppingContextSnapshot("session", "buyer", "zh-CN", "CNY"))
    try:
        tool = build_product_search_tool(catalog, TradeEventBus())
        with search_turn(request=text, owner=("buyer", "session")):
            result = await tool(product_id="P1033")
        data = json.loads(result.content[0].text)
        assert bool(data["hits"]) is expected
        if expected:
            assert data["hits"][0]["pricing"]["within_budget"] is True
            assert data["hits"][0]["pricing"]["quantity"] == (2 if "买" in text else 1)
    finally:
        ShoppingContext.reset(token)


async def test_changed_exchange_rate_requires_new_approval(route_env):
    env, client = route_env
    path = "/commerce/confirmations"
    item = order_request()["items"][0]
    body = dict(**item, ship_to="CN", target_currency="USD", price_scope="landed", price_max_major=500)
    r = await client.post(path+"/quote", params=dict(buyer_id="buyer-1"), json=body)
    quote = r.json()["pricing"]
    binding = {k: quote[k] for k in ("price_scope", "price_max_major", "quote_id", "currency")}
    card = (await client.post(path+"/orders", json=order_request(pricing=binding))).json()["confirmation"]
    before = await env.store.get_inventory([item["sku_id"]])
    env.service._schedule.rates.rates_to_cny["USD"] = 9
    result = await client.post(path+"/"+card["confirmation_id"]+"/resolve", json=decision(card))
    assert result.status_code == 409 and result.json()["detail"]["code"] == "QUOTE_CHANGED"
    assert (await env.store.list_orders(buyer_id="buyer-1"))["total"] == 0
    assert before == await env.store.get_inventory([item["sku_id"]])


async def test_hybrid_and_keyword_enforce_budget():
    for hybrid in (False, True):
        engine = CatalogSearchUseCase(InMemoryProductRepository(), hybrid_enabled=hybrid)
        spec = ProductSearchSpec(normalized_query="旅行三件套", quantity=2, ship_to="CN",
                                 price_max_major=400, price_scope="landed")
        hits = (await engine.execute(spec))["hits"]
        assert hits and all(h["pricing"]["landed_total_major"] <= 400 for h in hits)
        assert not (await engine.execute(replace(spec, price_max_major=1)))["hits"]

