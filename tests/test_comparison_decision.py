"""F3 合成目录与商家端口，逐项核对决策和整数差价。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.domain.catalog.money import Money
from app.domain.catalog.ports.read_supply import Listing, Offer, SupplyFailure
from app.domain.catalog.product import Product
from app.domain.catalog.sku import Sku
from app.infrastructure.identity import IdentityPolicy
from app.presentation.comparison import register_comparison_routes

PATH = "/commerce/catalog/compare?buyer_id=buyer-1"
ITEMS = [dict(product_id=f"P300{i}", sku_id=f"s{i}") for i in range(3)]
BODY = dict(items=ITEMS[:2], same_model=False, quantity=1, currency="CNY", ship_to="CN")


@pytest.fixture
async def shop(monkeypatch):
    products = [
        Product(item["product_id"], "风衣", "品牌", "服装", "CN", "", ships_to=["CN", "US"],
                skus=[Sku(item["sku_id"], "黑色/M", Money.of(price, "CNY"), 4)],
                product_type="风衣", model_spec={"model": "coat-1", "value": 50, "unit": "cm"},
                external_product_id=str(i), source_platform="shop", canonical_product_id=str(i),
                material_tags=["天然纤维" if i else "合成聚合物"])
        for i, (item, price) in enumerate(zip(ITEMS, [10001, 18001, 12002], strict=True))
    ]
    changes = {}
    now = datetime.now(timezone.utc)

    async def configure(mode, product, query):
        binding = Listing(platform="shop", merchant="seller", external_product_id=product.external_product_id,
                          external_sku_id=query.sku_id, spec=product.skus[0].spec, model_spec=product.model_spec)

        async def verify(listing, terms):
            fields = dict(stock=5, deliverable=True, unit_minor=product.skus[0].price.amount_in_minor_units,
                          shipping_minor=500, tax_minor=300, quoted_at=now, expires_at=now + timedelta(minutes=1),
                          evidence_ref="receipt", minor_scale=100)
            override = changes if product == products[1] else {}
            if "error" in override:
                raise SupplyFailure(override["error"])
            return Offer(**{**listing.model_dump(), **terms.model_dump(), **fields, **override})

        return {query.sku_id: binding}, SimpleNamespace(source="merchant", verify=verify)

    async def find(pid):
        return next((p for p in products if p.product_id == pid), None)

    monkeypatch.setenv("GLOBEX_COMPARISON_DECISION", "1")
    monkeypatch.setenv("GLOBEX_SUPPLY_READ_MODE", "off")
    monkeypatch.setattr("app.presentation.comparison.configured_supply", configure)
    api = FastAPI()
    identity = IdentityPolicy("hmac", "x" * 64)
    api.state.identity_policy = identity
    register_comparison_routes(api, lambda: SimpleNamespace(find_by_id=find))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local",
                                 headers={"Authorization": "Bearer " + identity.issue("buyer-1")}) as client:
        async def compare(**terms):
            result = await client.post(PATH, json={**BODY, **terms})
            assert result.headers["cache-control"] == "no-store"
            data = result.json()
            if data["status"] == "ok":
                if data["comparable"]:
                    amounts = {row["product_id"]: row["total_minor"] for row in data["rows"]}
                    assert len(data["delta"]) == (1 if len(amounts) == 2 else 3)
                    for pair in data["delta"]:
                        assert pair["amount_minor"] == amounts[pair["to_id"]] - amounts[pair["from_id"]] >= 0
                else:
                    assert data["reasons"] and not data["delta"] and not data["winner_ids"]
            return data

        yield SimpleNamespace(client=client, compare=compare, products=products, changes=changes,
                              other={"Authorization": "Bearer " + identity.issue("buyer-2")})


async def test_contract(shop, monkeypatch):
    monkeypatch.delenv("GLOBEX_COMPARISON_DECISION")
    assert await shop.compare() == {"status": "disabled"}
    assert (await shop.client.post(PATH, json=BODY, headers=shop.other)).status_code == 403
    for changes in (dict(items=ITEMS[:1]), dict(items=ITEMS * 2), dict(items=ITEMS[:1] * 2),
                    dict(quantity=True), dict(total_minor=1), dict(items=[ITEMS[0], dict(**ITEMS[1], price=1)])):
        assert (await shop.client.post(PATH, json={**BODY, **changes})).status_code == 422


@pytest.mark.parametrize("change", [
    dict(currency="USD"), dict(ship_to="US"), dict(quantity=2), dict(spec="黑色/L"),
    dict(stock=0), dict(stock=None), dict(deliverable=False), dict(deliverable=None),
    dict(shipping_minor=None), dict(tax_minor=None), dict(error="timeout"), dict(error="rate_limited"),
    dict(expires_at=datetime(2001, 1, 2, tzinfo=timezone.utc), quoted_at=datetime(2001, 1, 1, tzinfo=timezone.utc)),
])
async def test_failed_requote(shop, change, monkeypatch):
    monkeypatch.setenv("GLOBEX_SUPPLY_READ_MODE", "http")
    shop.changes.update(change)
    assert not (await shop.compare())["comparable"]


@pytest.mark.parametrize("change", [
    dict(size="L"), dict(color="白色"), dict(required_material_tags=["金属"]),
    dict(excluded_material_tags=["天然纤维"]), dict(budget_minor=20500),
    dict(budget_minor=18000, price_scope="unit"), dict(budget_minor=36001, price_scope="subtotal", quantity=2),
    dict(currency="XXX"), dict(ship_to="EU"), dict(quantity=5), dict(same_model=True),
    dict(items=[ITEMS[0], dict(product_id="P3001", sku_id="s0")]),
])
async def test_unmet_conditions(shop, change):
    assert not (await shop.compare(**change))["comparable"]


@pytest.mark.parametrize("spec,size,match", [
    ("黑色 M码", "M", True), ("黑色 Ｍ碼", "m", True), ("黑色/M", "M 码", True),
    ("黑色 XL码", "L", False), ("黑色 MM", "M", False), ("型号YFM码", "M", False),
])
async def test_apparel_size_tokens(shop, spec, size, match):
    for product in shop.products:
        product.skus[0].spec = spec
    result = await shop.compare(size=size)
    assert ("尺码不符或未知" not in result["reasons"]) is match


@pytest.mark.parametrize("change", ["size", "unit", "edition", "model", "version", "conflict", "unknown", "none"])
async def test_identity(shop, change):
    a, b = shop.products[:2]
    b.canonical_product_id = a.identity
    b.material_tags = a.material_tags
    if change == "size":
        b.skus[0].spec = "黑色/L"
    if change == "edition":
        b.skus[0].spec = "新版"
    if change == "unit":
        b.model_spec["unit"] = "mm"
    if change == "model":
        b.model_spec["model"] = "coat-2"
    if change == "version":
        b.model_spec["version"] = "new"
    if change == "conflict":
        b.mapping_conflict = True
    if change == "unknown":
        b.skus[0].spec = "未知"
    result = await shop.compare(same_model=True)
    assert result["comparable"] == (change == "none")


async def test_catalog(shop):
    first = await shop.compare(size="M", color="黑色", preferences=["天然纤维", "合成聚合物"])
    assert first["winner_ids"] == ["P3000"]
    assert first["rows"][0]["source"] == "catalog"
    assert first["rows"][0]["total_minor"] == 12501
    pair, = first["delta"]
    assert pair["amount_minor"] == 8000 and pair["gains"] == ["天然纤维"] and pair["losses"] == ["合成聚合物"]
    second = await shop.compare(priority="match", preferences=["天然纤维", "合成聚合物"])
    assert second["winner_ids"] == ["P3001"]
    third = await shop.compare(ship_to="US", quantity=2, items=ITEMS)
    assert third["rows"][0]["total_minor"] == 30402
    assert third["conditions_version"] != first["conditions_version"]
    shop.products[1].skus[0].price = Money.of(10001, "CNY")
    tie = await shop.compare()
    assert tie["winner_ids"] == ["P3000", "P3001"] and tie["delta"][0]["amount_minor"] == 0
    shop.products[1].skus[0].price = Money.of(10001, "USD")
    assert (await shop.compare(currency="EUR"))["comparable"]


async def test_version_binding(shop, monkeypatch):
    monkeypatch.setenv("GLOBEX_SUPPLY_READ_MODE", "http")
    first = await shop.compare()
    assert first["rows"][0]["total_minor"] == 10801 and first["delta"][0]["amount_minor"] == 8000
    assert first == await shop.compare()
    shop.changes.update(tax_minor=301)
    second = await shop.compare()
    assert second["delta"][0]["amount_minor"] == 8001 and first["quote_versions"] != second["quote_versions"]
    shop.changes.update(evidence_ref="new")
    third = await shop.compare()
    assert third["reason_refs"] != second["reason_refs"]
    fourth = await shop.compare(conditions_version="2")
    assert fourth["conditions_version"] != third["conditions_version"]
    assert len({x["decision_id"] for x in (first, second, third, fourth)}) == 4
