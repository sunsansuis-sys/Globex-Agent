"""只传媒体编号的本地检索，独立验证身份、纯文字回退和交易约束。"""
import httpx
import pytest
from fastapi import FastAPI

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.presentation.product_media import media_manifest
from app.presentation.visual_search import register_visual_routes

URL = "/commerce/catalog/visual-search?buyer_id=test"
VERSION = media_manifest()["version"]


@pytest.fixture(scope="module")
def repo():
    return InMemoryProductRepository()


@pytest.fixture
async def client(repo):
    app = FastAPI()
    register_visual_routes(app, lambda: repo)
    policy = app.state.identity_policy = IdentityPolicy(mode="hmac", secret="local-test"*4)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline",
                                 headers={"Authorization": "Bearer "+policy.issue("test")}) as c:
        yield c


async def search(client, asset, query="", **terms):
    r = await client.post(URL, json=dict(asset=asset, media_version=VERSION, query=query, **terms))
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("asset,kind", [
    ("backpack", "背包"), ("headphones","耳机"), ("desk-lamp","台灯"),
    ("mug","咖啡杯"), ("suitcase","行李箱"), ("packing-cubes","收纳袋"),
])
async def test_image_only_family_never_claims_identity(client, asset, kind):
    result = await search(client, asset)
    assert result["mode"] == "image" and result["reason"] == "family"
    assert result["hits"] and result["visual_type"] == kind
    for hit in result["hits"]:
        assert hit["product_type"] == kind and hit["evidence"]["basis"] != "identifier"
        assert media_manifest()["products"][hit["product_id"]] == asset
        assert hit["default_sku_id"] in hit["eligible_sku_ids"]


@pytest.mark.parametrize("asset", ["P1003","P1018","P1049"])
async def test_dedicated_illustration_has_no_sku_authority(client, asset):
    r = await search(client, asset)
    assert r["reason"] == "dedicated"
    assert [h["product_id"] for h in r["hits"]] == [asset]
    assert r["hits"][0]["evidence"]["basis"] != "identifier"


async def test_joint_model_and_deduplication(client):
    r = await search(client, "backpack", "ML-01-3")
    assert r["mode"] == "joint" and r["hits"]
    assert all(h["evidence"]["model_code"] == "ml-01-3" for h in r["hits"])
    assert len({h["canonical_product_id"] for h in r["hits"]}) == len(r["hits"])
    assert not (await search(client, "backpack", "ML-99-123"))["hits"]


@pytest.mark.parametrize("asset,query", [
    ("backpack", "台灯"), ("backpack", "不要背包，找一个水壶"), ("backpack", "背包扣"),
    ("backpack", "P1018-S1"), ("mug", "P99999999"), (None, "旅行三件套"), ("missing", "颈枕"),
])
async def test_text_preserved_exactly(client, repo, asset, query):
    result = await search(client, asset, query)
    expected = await CatalogSearchUseCase(repo).execute(ProductSearchSpec(normalized_query=query))
    assert result["mode"] == "text"
    assert {k:v for k,v in result.items() if k not in {"mode","reason"}} == expected


async def test_missing_assets_empty_and_old_manifest(client, monkeypatch):
    assert (await search(client, "passport-pouch"))["mode"] == "need_text"
    assert (await search(client, None))["hits"] == []
    assert (await client.post(URL, json={"asset":"P1018","media_version":"old"})).json()["mode"] == "need_text"
    def missing():
        raise OSError()
    monkeypatch.setattr("app.presentation.visual_search.media_manifest", missing)
    assert (await search(client, "P1018", "P1003"))["hits"][0]["product_id"] == "P1003"


async def test_budget_delivery_and_explicit_spec_are_hard_filters(client):
    assert not (await search(client, "P1003", ship_to="US"))["hits"]
    assert not (await search(client, "P1003", sku_spec="不存在的颜色"))["hits"]
    assert not (await search(client, "P1003", quantity=2, price_max_major=200, price_scope="subtotal"))["hits"]
    assert not (await search(client, "P1003", quantity=9999))["hits"]
    r = await search(client, "P1003", ship_to="CN", price_scope="landed", price_max_major=350,
                     quantity=2, sku_spec="石墨黑")
    hit = r["hits"][0]
    assert hit["pricing"]["landed_total_major"] <= 350 and hit["default_sku_id"] == "P1003-S1"
    assert hit["pricing"]["quantity"] == 2


async def test_no_upload_arbitrary_url_or_identity_bypass(client):
    assert (await client.post(URL, json={"asset":"backpack"},headers={"Authorization":""})).status_code == 401
    assert (await client.post(URL+"x",json={"query":"背包"})).status_code == 403
    for bad in ({"asset":"https://invalid.example"}, {"pixels":[1]}, {"image":"data:"},
                {"query":"a"*181}, {"quantity":True}, {"asset":"P1003","media_version":VERSION,"price_scope":"landed"}):
        assert (await client.post(URL,json=bad)).status_code in (400,422), bad


@pytest.mark.parametrize("asset,query,expected", [
    ("P1003", "DryPack", "P1018"), ("backpack", "drypack", "P1018"),
    ("P1003", "BudgetPack", "P1049"), ("P1003", "ML-01-3", "P10002"),
    ("P1003", "P1018", "P1018"), ("P1003", "台灯", "P3384"),
])
async def test_conflict_recovers_text_without_relaxing_filters(client, asset, query, expected):
    result = await search(client, asset, query)
    assert result["mode"] == "text"
    assert result["hits"][0]["product_id"] == expected
    assert not (await search(client, asset, query, price_max_major=0))["hits"]


@pytest.mark.parametrize("query", ["DryPack ML-01-3", "DryPack 台灯", "P1003 DryPack",
                                   "品牌:MissingBrand 背包", "ML-99-123"])
async def test_incompatible_constraints_reject_on_both_paths(client, query):
    for asset in (None, "P1003"):
        assert not (await search(client, asset, query))["hits"]


async def test_brand_exclusion_and_similarity(client):
    result = await search(client, "P1003", "不要Wanderlite，找背包")
    assert result["hits"] and all(h["brand"] != "Wanderlite" for h in result["hits"])
    assert (await search(client, "P1003", "类似DryPack的背包"))["mode"] == "joint"
    assert (await search(client, None, "只要DryPack背包"))["hits"][0]["brand"] == "DryPack"
