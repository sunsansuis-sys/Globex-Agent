"""失败检索的端口、硬限制、补查次数及澄清合同。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json

import pytest

from app.application.harness.search_planner import SearchPlanner
from app.application.tools.product_search_tool import build_product_search_tool
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.catalog.ports.retrieval_ports import VectorHit
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.retrieval.dense_catalog import SemanticMatch
from tests.test_retrieval_algorithm_contracts import _product, _search
from tests.test_visual_search import client, repo, search


@pytest.mark.parametrize("path", ["keyword", "hybrid", "dense"])
async def test_catalog_check_once_and_dedup(path):
    products = [_product(1001, kind="背包", canonical="shared"),
                _product(1002, kind="背包", canonical="shared"),
                _product(1003, kind="台灯", title="灯")]
    engine, index = _search(products, path=path)
    index.search.side_effect = None
    index.search.return_value = [VectorHit("P1003", .9)]
    result = await engine.execute(ProductSearchSpec(normalized_query="opaque", product_type="背包"))
    assert [p["product_id"] for p in result["hits"]] == ["P1001"]
    assert result["recovery"]["status"] == "recovered"
    assert result["recall_strategy"] == "catalog_type" and "shortfall" in result
    assert index.search.await_count <= 1


@pytest.mark.parametrize("params,reason", [
    (dict(price_max_major=1), "over_price_cap"),
    (dict(quantity=500), "insufficient_quantity"),
    (dict(ship_to="JP"), "ship_to_unavailable"),
    (dict(sku_spec="绿色"), "sku_spec_unavailable"),
    (dict(required_material_tags=["天然纤维"]), "material_required_missing"),
    (dict(max_weight_kg=.01), "over_weight_limit"),
])
async def test_never_weaken_and_stop_expansion(params, reason):
    engine, _ = _search([_product(kind="背包")])
    spec = ProductSearchSpec(normalized_query="opaque", product_type="背包", **params)
    result = await engine.execute(spec)
    assert not result["hits"] and reason in result["recovery"]["reasons"]
    plan = SearchPlanner().assess(("catalog","b","s",1),spec,result,result)
    assert plan["action"] == "clarify"


async def test_conflict_exact_and_threshold_are_terminal():
    engine, _ = _search([_product(kind="背包")],path="dense")
    for args,code in [(dict(normalized_query="台灯", product_type="背包"),"type_conflict"),
                      (dict(normalized_query="P999999"),"missing_identifier"),
                      (dict(normalized_query="P1001-S99"),"missing_identifier")]:
        r = await engine.execute(ProductSearchSpec(**args))
        assert not r["hits"] and code in r["recovery"]["reasons"]
        assert not r["recovery"]["catalog_checked"]
    engine, _ = _search([_product(kind="背包")],min_relevance_score=999,relevance_score_kind="keyword")
    r = await engine.execute(ProductSearchSpec(normalized_query="背包"))
    assert not r["hits"] and "low_relevance" in r["recovery"]["reasons"]


@pytest.mark.parametrize("hybrid", [False,True])
async def test_abstention_requires_independent_support(hybrid):
    engine, _ = _search([_product(title="Crate",description="box in the room")],hybrid_enabled=hybrid)
    engine._product_repo.dense_catalog = SimpleNamespace(match=AsyncMock(return_value=SemanticMatch(None,.4,.01)))
    r = await engine.execute(ProductSearchSpec(normalized_query="repair box"))
    assert not r["hits"] and "low_relevance" in r["recovery"]["reasons"]
    r = await engine.execute(ProductSearchSpec(normalized_query="Crate"))
    assert r["hits"] and r["recovery"]["status"] == "confirm_intent"


async def test_image_and_text_diagnosis(client):
    for asset,query in [("P1003",""),(None,"P1003")]:
        r = await search(client,asset,query,price_max_major=1)
        assert not r["hits"] and r["recovery"]["field"] == "budget"


async def test_tool_receives_actionable_recovery():
    engine, _ = _search([_product(kind="背包")])
    tool = build_product_search_tool(engine, TradeEventBus())
    token = ShoppingContext.set(ShoppingContextSnapshot("test","buyer","zh-CN","CNY"))
    try:
        r = await tool(normalized_query="P1001", price_max_major=1)
        assert json.loads(r.content[0].text)["recovery"]["field"] == "budget"
    finally:
        ShoppingContext.reset(token)


async def test_canonical_types_round_trip_without_guessing_ambiguous_text():
    from dataclasses import replace
    from app.domain.catalog.product_attributes import KNOWN_PRODUCT_TYPES
    for kind in KNOWN_PRODUCT_TYPES:
        spec = ProductSearchSpec(normalized_query=kind, product_type=kind, preferred_product_type=kind)
        assert replace(spec, top_k=2).product_type == kind == spec.preferred_product_type
    engine, _ = _search([_product(title="笔记本电脑充电器",kind="充电器"),
                         _product(1002,title="手帳",kind="笔记本")])
    bare = await engine.execute(ProductSearchSpec(normalized_query="笔记本"))
    assert not bare["hits"] and "纸质笔记本" in bare["recovery"]["message"]
    confirmed = await engine.execute(ProductSearchSpec(normalized_query="笔记本",product_type="笔记本"))
    assert [x["product_id"] for x in confirmed["hits"]] == ["P1002"]

