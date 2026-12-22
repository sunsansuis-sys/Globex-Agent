"""G3 离线合同。以真实目录、可控库存及模拟知识片段验证证据边界。"""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.tools.category_insight_tool import build_category_insight_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from tests.test_buyer_journey import shop  # noqa: F401
from tests.trade_test_helpers import confirmation_env  # noqa: F401


def compare(pid="P3001", **terms):
    return ProductSearchSpec(product_id=pid, compare_platforms=True, ship_to="CN", **terms)


async def test_offers_authorized_repriced_and_bound(shop):
    path = "/commerce/catalog/offers?buyer_id=buyer-1"
    data = dict(product_id="P3001", quantity=2, ship_to="CN", target_currency="CNY", price_scope="landed")
    assert (await shop.client.post(path, json=data, headers=shop.other)).status_code == 403
    assert (await shop.client.post(path, json={**data, "quantity": True})).status_code == 422
    result = (await shop.client.post(path, json=data)).json()
    assert result["comparison_status"] == "comparable"
    rows = result["hits"]
    assert rows[0]["product_id"] == "P3001"
    assert len({row["source_platform"] for row in rows}) == len(rows) >= 2
    assert len({row["canonical_product_id"] for row in rows}) == 1
    for row in rows:
        product = await shop.products.find_by_id(row["product_id"])
        ev, price = row["evidence"], row["pricing"]
        assert ev["product_id"] == product.product_id and ev["listing"] == product.external_product_id
        assert ev["sku_id"] == price["sku_id"] == row["default_sku_id"]
        assert ev["model_code"] == "gx-01-1" and ev["can_compare"]
        assert ev["warranty"] is ev["delivery_date"] is None
        assert price["quantity"] == 2 and price["ship_to"] == "CN" and price["landed_total_major"] > 0
        assert price["source_unit_minor"] == product.find_sku(price["sku_id"]).price.amount_in_minor_units
    capped = await shop.client.post(path, json={**data, "price_max_major": 1})
    assert capped.json()["hits"] == []
    assert (await shop.client.post(path, json={**data, "quantity": 10000})).json()["hits"] == []


async def test_no_merging_by_title_or_conflicting_mapping():
    repo = InMemoryProductRepository()
    engine = CatalogSearchUseCase(repo)
    assert (await engine.execute(compare("P1001")))["comparison_status"] == "unverified"
    assert (await engine.execute(compare("P2000")))["comparison_status"] == "mapping_conflict"
    assert (await engine.execute(compare("P10001")))["comparison_status"] == "comparable"
    a, b = await repo.find_by_id("P3001"), await repo.find_by_id("P3002")
    for changed in (replace(b, brand="other"), replace(b, title="Roamix ZZ-99-2"),
                    replace(b, material_tags=["unknown"]), replace(b, model_spec="20L")):
        limited = CatalogSearchUseCase(InMemoryProductRepository([a, changed]))
        assert (await limited.execute(compare()))["comparison_status"] == "mapping_conflict"
    limited = CatalogSearchUseCase(InMemoryProductRepository([a, replace(b, canonical_product_id="")]))
    assert (await limited.execute(compare()))["comparison_status"] == "insufficient_offers"
    assert a.identity
    from app.application.harness.search_planner import SearchPlanner
    planner = SearchPlanner()
    scope = ("catalog", "buyer", "session", 1)
    for request, action in ((compare(), "compare"), (compare("P2000"), "report"),
                            (ProductSearchSpec(normalized_query="背包", product_type="背包", ship_to="CN"), "compare")):
        result = await engine.execute(request)
        plan = planner.assess(scope, request, result, result)
        assert plan["action"] == action
        if not request.compare_platforms:
            assert plan["qualified"] >= 4
    with pytest.raises(ValueError):
        compare(sku_id="P3001-S1")


async def test_unknown_attributes_do_not_satisfy_constraints():
    p = await InMemoryProductRepository().find_by_id("P1001")
    engine = CatalogSearchUseCase(InMemoryProductRepository([replace(p, material_tags=[], updated_at="bad")]))
    for filters in [dict(max_weight_kg=1), dict(excluded_material_tags=["合成聚合物"])]:
        assert not (await engine.execute(ProductSearchSpec(product_id=p.product_id, **filters)))["hits"]
    card = (await engine.execute(ProductSearchSpec(sku_id="P1001-S2")))["hits"][0]
    assert card["known_weight_kg"] is None and card["evidence"]["weight_conflict"]
    assert "420g" not in str(card["highlights"])
    assert card["evidence"]["catalog_date"] is None
    assert card["evidence"]["sku_id"] == "P1001-S2"


async def test_cross_language_keyword_evidence():
    from app.domain.catalog.product_attributes import infer_product_type
    assert infer_product_type("登山背包防雨罩") is None
    assert infer_product_type("登山背包 15L 无防雨罩") == "背包"
    repo = InMemoryProductRepository()
    engine = CatalogSearchUseCase(InMemoryProductRepository([await repo.find_by_id("P3001")]))
    result = await engine.execute(ProductSearchSpec(normalized_query="hiking backpack", ship_to="CN"))
    ev = result["hits"][0]["evidence"]
    assert ev["basis"] == "type" and "ships_to" in ev["checked"]
    assert not (await engine.execute(ProductSearchSpec(normalized_query="the and for")))["hits"]


def chunk(doc, score, content, **meta):
    return SimpleNamespace(document_id=doc, score=score, chunk=SimpleNamespace(content=content, metadata=meta))


async def ask(rows, question="美国关税政策", **kwargs):
    kb = SimpleNamespace(search=AsyncMock(return_value=rows))
    tool = build_category_insight_tool(kb, TradeEventBus(), **kwargs)
    return json.loads((await tool(question=question, top_k=1)).content[0].text)


async def test_policy_authority_region_time_and_conflict():
    meta = dict(topic="policy", source_type="official_snapshot", source_reference="fixture",
                region="US", effective_from="2000-01-01", effective_to="2099-01-01")
    good = chunk("a", .9, "测试条款甲", **meta)
    assert (await ask([good]))["insights"][0]["usage"] == "regional_policy"
    for change in (dict(region="JP"), dict(effective_to="2001-01-01"), dict(source_reference=" "),
                   dict(effective_from="2098-01-01"), dict(source_type="synthetic")):
        assert (await ask([chunk("b", .9, "测试条款", **{**meta, **change})]))["unanswerable"]
    assert (await ask([good, chunk("b", .9, "测试条款乙", **meta)]))["unanswerable"]
    assert (await ask([good], "关税政策"))["unanswerable"]
    assert (await ask([good], "美国和日本关税政策"))["unanswerable"]


async def test_low_scores_and_unverified_merchant_terms():
    rows = [chunk("a", .01, "低分"), chunk("b", float("inf"), "无效"), chunk("c", .8, "背包选购")]
    assert (await ask(rows, "背包选购"))["insights"][0]["source"] == "c"
    assert (await ask(rows, "这个背包保修几年"))["unanswerable"]


async def test_fallback_cannot_bypass_policy_gate(tmp_path):
    (tmp_path / "test.md").write_text("# 美国关税政策\n临时政策说明", encoding="utf-8")
    kb = SimpleNamespace(search=AsyncMock(side_effect=RuntimeError("offline")))
    tool = build_category_insight_tool(kb, TradeEventBus(), fallback_knowledge_dir=tmp_path)
    result = json.loads((await tool(question="美国关税政策")).content[0].text)
    assert result["retrieval_mode"] == "keyword_fallback" and result["insights"] == []


async def test_conflict_fields_and_missing_spec_are_not_merge_keys():
    from app.domain.catalog.facts import can_compare, reconcile, specification_clues
    repo = InMemoryProductRepository()
    a, b = await repo.find_by_ids(["P3001", "P3002"])
    assert can_compare(a)
    for bad in ({"unit":"L"}, {"value":None, "unit":"L"}, {"value":False}, {"value":[]}, True, " "):
        assert not can_compare(replace(a, model_spec=bad))
    mixed = reconcile([a, replace(b, product_type="台灯")])
    assert all("product_type" in p.conflict_fields and not p.identity for p in mixed)
    conflict = reconcile([a, replace(b, canonical_product_id="different",
        source_platform=a.source_platform, external_product_id=a.external_product_id)])
    assert all("listing" in p.conflict_fields and not can_compare(p) for p in conflict)
    same = reconcile([a, replace(b, canonical_product_id=" "+a.canonical_product_id+" ", brand="other")])
    assert all("brand" in p.conflict_fields for p in same)
    assert not any(p.mapping_conflict for p in reconcile([a,b]))
    legacy = await repo.find_by_id("P1003")
    assert specification_clues(legacy) == [{"value":35,"unit":"L","source":"title"}]
    assert not can_compare(legacy)
    assert not specification_clues(replace(legacy,title="承重 15kg 适配 13 英寸",highlights=[]))
    assert not specification_clues(a)


async def test_catalog_conflicts_are_explained_without_merging():
    repo = InMemoryProductRepository()
    rows = [p for p in await repo.list_all() if p.mapping_conflict]
    assert len(rows)==440 and len({p.rejected_mapping for p in rows})==88
    assert all(not p.canonical_product_id for p in rows)
    assert all(p.conflict_fields and not p.identity for p in rows)
    card = (await CatalogSearchUseCase(repo).execute(ProductSearchSpec(product_id="P2050")))["hits"][0]
    assert "brand" in card["evidence"]["conflict_fields"]
    assert not card["evidence"]["can_compare"]


def test_null_attributes_do_not_create_facts():
    from app.infrastructure.persistence.seed_products import _product_from_record
    from app.domain.catalog.facts import reconcile, can_compare

    for invalid in (None, True, "NaN", "unknown", "inf"):
        item = _product_from_record(dict(
            product_id="P0", title="旅行包", brand="TEST", category="旅行",
            origin_country="CN", description="", canonical_product_id=None,
            skus=[dict(sku_id="P0-S1", spec="标准", price_major=10, currency="CNY", stock=1)],
            dimensions_cm=None, material_tags=None, highlights=None, weight_kg=invalid,
        ))
        assert item.known_weight_kg is None and not can_compare(reconcile([item])[0])


async def test_variant_specs_are_traceable_and_conflicts_detached():
    from app.domain.catalog.facts import reconcile, variant_specification, can_compare

    repo = InMemoryProductRepository()
    rows = await repo.list_all()
    legacy = [p for p in rows if not p.model_spec]
    assert len(legacy) == 500
    assert all(not can_compare(p) for p in legacy)
    assert all(variant_specification(s)["sku_id"] == s.sku_id for p in legacy for s in p.skus)
    assert all(not p.canonical_product_id for p in rows if p.rejected_mapping)
    assert reconcile(rows) == rows
    sample = await repo.find_by_id("P2050")
    assert variant_specification(replace(sample.skus[0], spec="未知")) is None
    for sku in sample.skus:
        result = await CatalogSearchUseCase(repo).execute(ProductSearchSpec(sku_id=sku.sku_id))
        if not sku.stock:
            assert not result["hits"]
            continue
        card = result["hits"][0]
        assert card["evidence"]["variant_spec"] == variant_specification(sku)
        assert not card["canonical_product_id"] and "model_spec" in card["evidence"]["unknown"]


def test_pinned_catalog_review_is_atomic_and_bound_to_snapshot(tmp_path, monkeypatch):
    from hashlib import sha256
    from app.infrastructure.persistence import seed_products, reviewed_catalog
    from app.domain.catalog.facts import can_compare, evidence
    catalog = seed_products._CATALOG_FIXTURE.read_bytes()
    primary = tmp_path / "catalog-v3.jsonl"
    primary.write_bytes(catalog)
    monkeypatch.setattr(seed_products, "_CATALOG_FIXTURE", primary)
    original = seed_products.build_seed_products()
    first = original[0]
    assert first.weight_conflict
    entry = dict(product_id=first.product_id, source_platform=first.source_platform,
                 external_product_id=first.external_product_id, reference="TEST-001",
                 model="EX-99", weight_g=420)
    digest = sha256(catalog).hexdigest()

    def encode(entries, version=digest):
        return json.dumps(dict(catalog_sha256=version, entries=entries)).encode()

    payload = encode([entry])
    package = tmp_path / "catalog-reviewed.json"
    package.write_bytes(payload)
    assert seed_products.build_seed_products()[0].weight_conflict
    monkeypatch.setattr(reviewed_catalog, "APPROVED_SHA256", sha256(payload).hexdigest())
    current = seed_products.build_seed_products()[0]
    assert current.known_weight_kg == .42 and not can_compare(current)
    proof = evidence(current, current.skus[0], ProductSearchSpec(product_id=current.product_id))
    assert proof["review"] == dict(reference="TEST-001", fields=["model", "weight"])
    assert proof["model_code"] == "ex-99" and "model_spec" in proof["unknown"]
    package.write_bytes(payload + b" ")
    with pytest.raises(ValueError, match="批准"):
        seed_products.build_seed_products()
    for bad in [encode([entry], "wrong"), encode([entry, entry]), encode([dict(entry, weight_g=150)]),
                encode([dict(entry, weight_g=True)]), encode([dict(entry, source_platform="x")]),
                encode([dict(entry, stock=100)]), encode([dict(entry, external_product_id="x")]),
                encode([dict(entry, model="未知")]), encode([entry, dict(entry, product_id="P999999")])]:
        with pytest.raises(ValueError):
            reviewed_catalog.apply_review(original[:2], digest, bad, sha256(bad).hexdigest())
    assert first.weight_conflict and not first.review_reference and not first.model_spec
