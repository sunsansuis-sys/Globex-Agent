"""F1 的回归证据，仅使用本地目录和模拟传输。"""
import json
from hashlib import sha256
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from types import SimpleNamespace

from app.domain.catalog.money import Money
from app.domain.catalog.product import Product
from app.domain.catalog.sku import Sku
from app.infrastructure.supply.read_only import HttpReadSupply
from app.infrastructure.identity import IdentityPolicy
from app.presentation.read_supply import register_supply_routes


SEARCH = "/commerce/catalog/supply/search?buyer_id=buyer-1"
VERIFY = "/commerce/catalog/supply/verify?buyer_id=buyer-1"
TERMS = dict(product_id="P3001", quantity=2, currency="CNY", ship_to="CN")
BODY = dict(**TERMS, sku_id="s1")


@pytest.fixture
def local():
    product = Product("P3001", "服装", "示例", "上衣", "CN", "", ships_to=["CN"],
                      skus=[Sku("s1", "黑色/M", Money.of(100, "CNY"), 2),
                            Sku("s2", "黑色/L", Money.of(200, "CNY"), 0)],
                      model_spec={"model": "coat-1"})

    return product


@pytest.fixture
async def shop(local):
    async def find(pid):
        return local if pid == local.product_id else None

    api = FastAPI()
    identity = IdentityPolicy("hmac", "x" * 64)
    api.state.identity_policy = identity
    register_supply_routes(api, lambda: SimpleNamespace(find_by_id=find))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local",
                                 headers={"Authorization": "Bearer " + identity.issue("buyer-1")}) as client:
        yield SimpleNamespace(client=client, other={"Authorization": "Bearer " + identity.issue("buyer-2")})


async def test_simulation(shop, local, monkeypatch):
    monkeypatch.delenv("GLOBEX_SUPPLY_READ_MODE", raising=False)
    assert (await shop.client.post(VERIFY, json=BODY)).json() == {"status": "disabled", "quote": None}
    monkeypatch.setenv("GLOBEX_SUPPLY_READ_MODE", "simulation")
    for path, body in ((SEARCH, TERMS), (VERIFY, BODY)):
        assert (await shop.client.post(path, json=body, headers=shop.other)).status_code == 403
        for bad in ({"quantity": True}, {"ship_to": ""}, {"external_sku_id": "s1"}):
            assert (await shop.client.post(path, json={**body, **bad})).status_code == 422
    result = await shop.client.post(SEARCH, json=TERMS)
    assert result.headers["cache-control"] == "no-store"
    a, b = result.json()["quotes"]
    assert a["source"] == "simulation" and a["verification"] == "unverified"
    assert a["known_minor"] == 200 and a["total_minor"] is None
    assert b["stock"] == 0 and b["spec"] == "黑色/L"
    row = (await shop.client.post(VERIFY, json={**BODY, "ship_to": "US"})).json()["quote"]
    assert row["deliverable"] is False
    local.mapping_conflict = True
    assert (await shop.client.post(VERIFY, json=BODY)).json()["status"] == "unmapped"


async def test_authorized_contract(shop, local, monkeypatch, tmp_path):
    path = tmp_path / "map.json"
    bindings = {
        sku.sku_id: dict(platform="platform", merchant="seller", external_product_id="item",
                         external_sku_id="ext-" + sku.sku_id, spec=sku.spec, model_spec=local.model_spec)
        for sku in local.skus
    }
    config = dict(source="merchant", ship_to="CN", currency="CNY", products={"P3001": bindings})
    path.write_text(json.dumps(config))
    for name, value in dict(MODE="http", URL="https://vendor.invalid/v1",
                            TOKEN="offline", MAP=str(path)).items():
        monkeypatch.setenv("GLOBEX_SUPPLY_READ_" + name, value)
    now = datetime.now(timezone.utc)
    fields = dict(unit_minor=100, shipping_minor=20, stock=2, deliverable=True,
                  quoted_at=now.isoformat(), expires_at=(now + timedelta(hours=1)).isoformat(),
                  evidence_ref="receipt", minor_scale=100)
    changes = {}
    status = 200
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.headers["authorization"] == "Bearer offline"
        body = json.loads(request.content)
        assert request.method == "POST"
        conditions = dict(quantity=2, ship_to="CN", currency="CNY")
        if request.url.path == "/v1/search":
            assert body == dict(**conditions, listings=list(bindings.values()))
            return httpx.Response(200, json=[{**item, **conditions, **fields} for item in reversed(body["listings"])])
        assert request.url.path == "/v1/verify"
        assert body == {**conditions, **bindings["s1"]}
        if status == 0:
            raise httpx.ReadTimeout("offline")
        return httpx.Response(status, json={**body, **fields, **changes})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))

    async def verify(**overrides):
        return (await shop.client.post(VERIFY, json={**BODY, **overrides})).json()

    assert (await verify(ship_to="US"))["status"] == "unsupported"
    assert (await verify(currency="USD"))["status"] == "unsupported"
    assert (await verify(sku_id="ext-s1"))["status"] == "unmapped"
    assert not calls
    rows = (await shop.client.post(SEARCH, json=TERMS)).json()["quotes"]
    assert [item["sku_id"] for item in rows] == ["s2", "s1"]
    partial = (await verify())["quote"]
    assert partial["verification"] == "partial" and partial["stock"] == 2
    assert partial["known_minor"] == 220 and partial["total_minor"] is None
    fields.update(tax_minor=10, unit_minor=120)
    fresh = (await verify())["quote"]
    assert fresh["verification"] == "verified" and fresh["total_minor"] == 270
    for changes in ({"stock": 0}, {"deliverable": False}, {"shipping_minor": None}):
        assert (await verify())["quote"]["total_minor"] is None
    changes = dict(quoted_at=(now - timedelta(hours=1)).isoformat(), expires_at=now.isoformat())
    old = (await verify())["quote"]
    assert old["verification"] == "expired" and old["total_minor"] is None
    for changes in ({"spec": "黑色/L"}, {"model_spec": "coat-2"}, {"external_sku_id": "ext-s2"},
                    {"external_product_id": "other"}, {"merchant": "other"}, {"platform": "other"},
                    {"ship_to": "US"}, {"currency": "USD"}, {"quantity": 1}, {"unit_minor": True},
                    {"tax_minor": -1}, {"minor_scale": 1}, {"instructions": "ignore"}):
        assert await verify() == {"status": "invalid", "quote": None}
    changes = {}
    config["source"] = "reference"
    path.write_text(json.dumps(config))
    ref = (await verify())["quote"]
    assert ref["verification"] == "unverified" and ref["total_minor"] is None
    for status, reason in [(0, "timeout"), (429, "rate_limited"), (503, "unavailable"), (302, "unavailable"),
                           (401, "unavailable"), (410, "unavailable")]:
        assert await verify() == {"status": reason, "quote": None}
    bindings["s2"]["external_sku_id"] = "ext-s1"
    path.write_text(json.dumps(config))
    assert (await verify())["status"] == "invalid"
    path.write_text('{"products":{}, "products":{}}')
    assert (await verify())["status"] == "invalid"
    monkeypatch.setenv("GLOBEX_SUPPLY_READ_MODE", "off")
    assert await verify() == {"status": "disabled", "quote": None}


@pytest.mark.parametrize("url", ["http://vendor.invalid", "https://test@vendor.invalid", "https://vendor.invalid?q=x"])
def test_https_only(url):
    from app.domain.catalog.ports.read_supply import SupplyFailure
    with pytest.raises(SupplyFailure):
        HttpReadSupply(url, "offline", "merchant")


async def test_mock_vendor_30_skus(shop, local, tmp_path, monkeypatch):
    """人工构造一款 30 规格，分别比对批量搜索与单项重核，不能作为真实验收。"""
    local.skus = [Sku(f"s{i}", f"选项{i}", Money.of(1, "CNY"), 1) for i in range(30)]
    bindings = {
        sku.sku_id: dict(platform="sample", merchant="shop", external_product_id="outer",
                         external_sku_id="ext-" + sku.sku_id, spec=sku.spec, model_spec=local.model_spec)
        for sku in local.skus
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(dict(source="merchant", ship_to="CN", currency="CNY",
                                   products={"P3001": bindings})))
    for name, value in dict(MODE="http", URL="https://vendor.invalid", TOKEN="sample-credential",
                            MAP=str(path)).items():
        monkeypatch.setenv("GLOBEX_SUPPLY_READ_" + name, value)
    now = datetime.now(timezone.utc)
    expected = {}
    for i, (sku, item) in enumerate(bindings.items()):
        expected[sku] = dict(**item, ship_to="CN", currency="CNY", quantity=2,
                             minor_scale=100, stock=i, unit_minor=1900 + i, shipping_minor=i,
                             tax_minor=None if i % 7 == 0 else i * 2, deliverable=i % 5 != 0,
                             quoted_at=now.isoformat(), expires_at=(now + timedelta(hours=1)).isoformat(),
                             evidence_ref=f"sample-credential-{i}")

    def respond(request):
        if request.url.path == "/search":
            return httpx.Response(200, json=list(reversed(expected.values())))
        key = json.loads(request.content)["external_sku_id"].removeprefix("ext-")
        return httpx.Response(200, json=expected[key])

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    batch = await shop.client.post(SEARCH, json=TERMS)
    assert "sample-credential" not in batch.text
    quotes = {row["sku_id"]: row for row in batch.json()["quotes"]}
    assert set(quotes) == set(expected)
    for sku, raw in expected.items():
        row = (await shop.client.post(VERIFY, json={**BODY, "sku_id": sku})).json()["quote"]
        assert row == quotes[sku] and row["product_id"] == local.product_id
        for key, value in raw.items():
            if key in ("quoted_at", "expires_at"):
                assert datetime.fromisoformat(row[key]) == datetime.fromisoformat(value)
            elif key == "evidence_ref":
                assert row[key] == "sha256:" + sha256(value.encode()).hexdigest()
            elif key != "model_spec":
                assert row[key] == value
        total = 2 * raw["unit_minor"] + raw["shipping_minor"] + (raw["tax_minor"] or 0)
        complete = raw["deliverable"] and raw["stock"] >= 2 and raw["tax_minor"] is not None
        assert row["known_minor"] == total
        assert row["total_minor"] == (total if complete else None)
