"""F2 目录排序、证据与真实工具投影。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.agents.ag_ui_adapter import AGUIRunAdapter
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.application.usecases.recommendation import apparel_terms
from app.domain.catalog.money import Money
from app.domain.catalog.product import Product
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.catalog.sku import Sku
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.eventbus import TradeEventBus, observe_run_events
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository

FLAG = "GLOBEX_RECOMMENDATION_EVIDENCE"
QUERY = ProductSearchSpec("长袖黑色 M 码衬衫", ship_to="CN", price_scope="landed", price_max_major=300,
                          prefer_lightweight=True, excluded_material_tags=["合成聚合物"])


@pytest.fixture(autouse=True)
def active(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


def item(n=1, amount=274, spec="黑色 / 长袖 / M", **kwargs):
    pid = f"P{1000+n}"
    return Product(pid, "衬衫", "Sample", "服装鞋帽", "CN", "衬衫", product_type="衬衫",
                   skus=[Sku(pid+"-S1", spec, Money.of(amount*100, "CNY"), 2)],
                   ships_to=kwargs.pop("ships_to", ["CN"]), material_tags=kwargs.pop("material_tags", ["天然纤维"]),
                   **kwargs)


class MissingTax(CatalogSearchUseCase):
    def _pricing(self, product, sku, spec):
        q = super()._pricing(product, sku, spec)
        if product.product_id == "P1003":
            q.pop("tariff_major", None)
        return q


async def test_hard_filters_pending_and_no_preference_reentry():
    rows = [item(), item(2, 276), item(3), item(4, 1, "长袖 黑色 L", weight_kg=.001),
            item(5, ships_to=["US"]), item(6, material_tags=["合成聚合物"]), item(7, material_tags=[])]
    result = await MissingTax(InMemoryProductRepository(rows)).execute(QUERY)
    trace = result["rank_trace"]
    assert trace["display"] == trace["rerank"] == ["P1001"]
    assert trace["removed"] == dict(P1002="over_price_cap", P1003="tax_unknown", P1004="sku_spec_unavailable",
                                    P1005="ship_to_unavailable", P1006="material_excluded", P1007="material_unknown")
    assert [p["product_id"] for p in result["pending"]] == ["P1003", "P1007"]
    assert result["pending"][0]["recommendation"]["unknown"][0]["field"] == "pricing.tariff_major"
    card, = result["hits"]
    proof = card["recommendation"]
    assert proof["offer_id"] == card["pricing"]["quote_id"]
    assert proof["matched"][1]["value"] == "299.00 CNY"
    assert proof["total"] == sum(c["points"] for c in proof["components"].values())
    assert proof["components"]["price"]["input"] == card["pricing"]["landed_total_major"]


async def test_budget_relaxation_is_single_and_not_applied():
    result = await CatalogSearchUseCase(InMemoryProductRepository([item(1, 276), item(2, 277)])).execute(QUERY)
    assert not result["hits"] and "301.00" in result["relaxations"][0]
    assert QUERY.price_max_major == 300


async def test_scoring_before_limit_and_rollback(monkeypatch):
    engine = CatalogSearchUseCase(InMemoryProductRepository([item(), item(2, 200)]))
    query = replace(QUERY, top_k=1)
    assert (await engine.execute(query))["hits"][0]["product_id"] == "P1002"
    monkeypatch.delenv(FLAG)
    result = await engine.execute(query)
    assert "rank_trace" not in result and "recommendation" not in result["hits"][0]
    assert result["hits"][0]["product_id"] == "P1001"


@pytest.mark.parametrize("hybrid", [True, False])
async def test_failed_reranker_never_sees_rejected_or_returns_it(hybrid):
    rerank = AsyncMock(side_effect=RuntimeError("offline"))
    rows = [replace(p, title="背包", product_type="背包", category="旅行装备") for p in [item(), item(2, 300)]]
    engine = CatalogSearchUseCase(InMemoryProductRepository(rows),
                                  reranker=SimpleNamespace(rerank=rerank), hybrid_enabled=hybrid)
    result = await engine.execute(replace(QUERY, normalized_query="背包", sku_spec="长袖 黑色 M",
                                          category="旅行装备"))
    assert result["rank_trace"]["display"] == ["P1001"]
    assert len(rerank.await_args.args[1]) == 1
    assert result["retrieval_diagnostics"]["rerank_status"] == "failed"


def test_explicit_edit_and_alternatives():
    assert apparel_terms(replace(QUERY, sku_spec="白色 L")).sku_spec == "白色 L 长袖"
    assert apparel_terms(ProductSearchSpec("不想要黑色要白色短袖或长袖衬衫")).sku_spec == "白色"


def test_lost_stock_cannot_be_ranked_even_after_recall():
    from app.application.usecases.recommendation import Ranking
    product = item()
    product.skus = [replace(sku, stock=0) for sku in product.skus]
    ranking = Ranking()
    assert ranking.rank(CatalogSearchUseCase(InMemoryProductRepository([product])),
                        [(1.0, product)], QUERY) == []
    assert ranking.removed == {product.product_id: "no_eligible_sku"}


async def test_prior_rerank_does_not_change_empty_selection_or_repeat_external_call():
    from app.application.harness.search_governance import begin_search, search_turn
    from app.domain.catalog.ports.retrieval_ports import VectorHit

    ctx = ShoppingContextSnapshot("s", "b", "zh-CN", "CNY")
    rerank = AsyncMock(return_value=[0.9])
    # 服装独立品名直接走类型检索，使用目录双肩包触发向量与精排链路。
    product = await InMemoryProductRepository().find_by_id("P1003")
    engine = CatalogSearchUseCase(InMemoryProductRepository([product]),
        SimpleNamespace(embed=AsyncMock(return_value=[1.])),
        SimpleNamespace(search=AsyncMock(return_value=[VectorHit("P1003", 0.9)])),
        SimpleNamespace(rerank=rerank))
    query = ProductSearchSpec("双肩包")
    strict = replace(query, price_max_major=0)
    with search_turn():
        cold = await engine.execute(strict, reuse=begin_search(ctx, engine))
        assert cold["hits"] == [] and rerank.await_count == 0
        assert (await engine.execute(query, reuse=begin_search(ctx, engine)))["hits"]
        run = begin_search(ctx, engine)
        warm = await engine.execute(strict, reuse=run)
        assert warm["hits"] == [] and warm["rank_trace"]["removed"] == cold["rank_trace"]["removed"]
        assert "rerank" in run.reused and "keyword" not in run.executed and rerank.await_count == 1


async def test_tool_snapshot_revision_pending_and_clear():
    engine = MissingTax(InMemoryProductRepository([item(), item(3), item(4, material_tags=["合成聚合物"])]))
    tool = build_product_search_tool(engine, TradeEventBus())
    adapter = AGUIRunAdapter(SimpleNamespace(messages=[], run_id="r", thread_id="s"), lambda _: None)
    task = dict(taskId="t", evidenceRevision=7, questions=[], overrides=[], terms={})
    token = ShoppingContext.set(ShoppingContextSnapshot("s", "b", "zh-CN", "CNY", ("合成聚合物",), shopping_task=task))
    try:
        with observe_run_events(adapter.on_trade_event):
            await tool("长袖黑色 M 码衬衫", ship_to="CN", price_scope="landed", price_max_major=300)
            card, = adapter.state["products"]
            assert card["recommendation"]["task_revision"] == 7
            assert adapter.state["pending"][0]["product_id"] == "P1003"
            await tool(product_id="P1001")
            assert not adapter.state["pending"] and not adapter.state["relaxations"]
    finally:
        ShoppingContext.reset(token)


async def test_unknown_spec_is_pending_only_absent_a_known_conflict():
    rows = [item(1, spec="黑色 / M"), item(2, spec="黑色 / L"), item(3, ships_to=[], material_tags=[]),
            item(4, material_tags=["unknown"])]
    result = await CatalogSearchUseCase(InMemoryProductRepository(rows)).execute(QUERY)
    assert not result["hits"]
    assert {p["product_id"] for p in result["pending"]} == {"P1001", "P1004"}
    assert result["rank_trace"]["removed"]["P1003"] == "ship_to_unavailable"


async def test_exact_sku_missing_tax_does_not_fall_back_to_cheaper_variant():
    row = item(3)
    row.skus.insert(0, Sku("P1003-S2", "长袖 黑色 L", Money.of(10, "CNY"), 20))
    engine = MissingTax(InMemoryProductRepository([row]))
    result = await engine.execute(replace(QUERY, sku_id="P1003-S1"))
    assert not result["hits"] and result["pending"][0]["product_id"] == "P1003"


async def test_low_price_does_not_override_relevance_in_a_large_pool():
    rows = [replace(item(), title="星云背包", product_type="背包")]
    rows.extend(replace(item(i, 1), title="背包", product_type="背包") for i in range(2, 25))
    result = await CatalogSearchUseCase(InMemoryProductRepository(rows)).execute(
        ProductSearchSpec("星云背包", product_type="背包", top_k=1))
    assert result["rank_trace"]["display"] == ["P1001"]
