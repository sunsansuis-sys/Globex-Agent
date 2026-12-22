"""检索路由、品类冲突和最终商品证据的离线回归。"""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.agents.product_candidate_projection import ProductCandidateProjection
from app.application.harness.search_governance import search_turn
from app.application.shopping_task import prepare_task
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.retrieval.dense_catalog import SemanticMatch
from tests.test_retrieval_algorithm_contracts import _product


def fixture(label="台灯", hybrid=False):
    products = [_product(i, title=f"台灯 {i}", kind="台灯") for i in range(8011,8015)]
    products.append(_product(9001, title="台灯旁的背包", kind="背包"))
    repo = InMemoryProductRepository(products)
    ranking = SimpleNamespace(rank=lambda rows, kind: list(reversed(rows)))
    repo.dense_catalog = SimpleNamespace(item_vectors=True,
        match=AsyncMock(return_value=SemanticMatch(label, .85, .15, ranking)))
    return CatalogSearchUseCase(repo, hybrid_enabled=hybrid, capture_retrieval_stages=True)


@pytest.mark.parametrize("hybrid",[False, True])
async def test_joint_rank_never_pads(hybrid):
    engine = fixture(hybrid=hybrid)
    spec = ProductSearchSpec(normalized_query="想选台灯用来看书", top_k=5)
    r = await engine.execute(spec)
    assert len(r["hits"]) == 4 and all(h["product_type"]=="台灯" for h in r["hits"])
    assert r["shortfall"]["returned"] == 4 and r["rerank_applied"]
    assert r["retrieval_diagnostics"]["decision"]=="agree"
    assert "P9001" not in r["retrieval_stages"]["ranked_candidates"]
    assert not (await engine.execute(replace(spec, price_max_major=5)))["hits"]


async def test_conflict_is_not_a_purchase_and_choice_rechecks():
    engine = fixture("背包")
    spec = ProductSearchSpec(normalized_query="想找能放台灯的东西")
    r = await engine.execute(spec)
    assert not r["hits"] and r["recovery"]["status"]=="choose_category"
    assert {x["kind"]:x["count"] for x in r["recovery"]["categories"]}=={"台灯":4,"背包":1}
    with pytest.raises(ValueError):
        await engine.execute(spec,selected_kind="外套")
    selected = await engine.execute(spec,selected_kind="背包")
    assert [h["product_id"] for h in selected["hits"]]==["P9001"]
    assert not (await engine.execute(replace(spec, price_max_major=2),selected_kind="背包"))["hits"]
    engine._product_repo.dense_catalog.match.return_value=SemanticMatch("台灯",.9,.3)
    with pytest.raises(ValueError):
        await engine.execute(spec,selected_kind="背包")


async def test_name_and_failure_protect_scope():
    engine=fixture("背包")
    pure=await engine.execute(ProductSearchSpec(normalized_query="台灯"))
    assert len(pure["hits"])==4
    engine._product_repo.dense_catalog.match.assert_not_awaited()
    engine._product_repo.dense_catalog.match.side_effect=RuntimeError("offline")
    fallback=await engine.execute(ProductSearchSpec(normalized_query="买台灯看书"))
    assert len(fallback["hits"])==4 and not fallback["rerank_applied"]
    assert fallback["retrieval_diagnostics"]["semantic_recall"]=="unavailable"


async def test_keyword_rerank_without_embedding():
    engine=fixture()
    engine._product_repo.dense_catalog=None
    engine._reranker=SimpleNamespace(rerank=AsyncMock(return_value=[1,2,3,4]))
    r=await engine.execute(ProductSearchSpec(normalized_query="台灯"))
    assert r["rerank_applied"] and len(r["hits"])==4
    assert r["hits"][0]["product_id"]=="P8014"


async def test_rewrite_and_same_turn_retries():
    engine=fixture("背包")
    tool=build_product_search_tool(engine,TradeEventBus())
    text="想找能放台灯的东西"
    task=prepare_task({},text)
    token=ShoppingContext.set(ShoppingContextSnapshot("s","b","zh-CN","CNY",shopping_task=task))
    try:
        with search_turn(request=text, owner=("b","s")):
            for q in ("台灯","P8011"):
                result=await tool(normalized_query=q)
                data=json.loads(result.content[0].text)
                assert not data["hits"] and data["recovery"]["status"]=="choose_category"
        with search_turn(request="台灯",owner=("b","s")):
            assert (await tool(normalized_query="背包")).content[0].text.startswith("[error]")
    finally:
        ShoppingContext.reset(token)


def test_answer_and_selection_preserve_constraints():
    p=ProductCandidateProjection("找台灯")
    p.apply(dict(tool="product_search_tool",hits=[dict(product_id="P8011")]))
    assert "P9999" not in p.verified_answer("推荐 P9999")
    assert p.verified_answer("查看 P8011")=="查看 P8011"
    p.apply(dict(tool="product_search_tool",hits=[],recovery=dict(status="choose_category",message="请选择方向")))
    assert p.verified_answer("推荐 P9999")=="请选择方向"
    old=prepare_task({},"比较台灯，单价不超过500元，寄到中国")
    old.update(stage="clarify",categoryChoices=[dict(kind="背包", count=1),dict(kind="台灯",count=4)])
    new=prepare_task({"shoppingTask":old},"沿用其他条件，改找背包")
    assert new["terms"]["product_type"]=="背包" and new["terms"]["price_max_major"]==500
    assert new["terms"]["ship_to"]=="CN" and new["readOnly"]


async def test_agui_choice_preserves_budget_and_filters(tmp_path):
    from tests.test_shopping_task import make_orchestrator, turn, AGUIRuntime, AGUIJournal
    orch, agent, _ = make_orchestrator()
    agent.usecase = fixture("背包")
    agent.query = "台灯"
    runtime = AGUIRuntime(AGUIJournal(tmp_path/"r.db"), orch)
    await runtime.startup()
    try:
        state = await turn(runtime,"direction1","想找能放台灯的东西，单价不超过500元，寄到中国")
        assert state["shoppingTask"]["stage"] == "clarify" and not state["products"]
        assert {d["kind"] for d in state["shoppingTask"]["categoryChoices"]} == {"台灯","背包"}
        agent.query = "背包"
        state = await turn(runtime,"direction2","沿用其他条件，改找背包")
        assert state["shoppingTask"]["terms"]["price_max_major"]==500
        assert [p["product_id"] for p in state["products"]]==["P9001"]
    finally:
        await runtime.shutdown()


async def test_semantic_missing_is_not_an_exclusion():
    engine=fixture()
    model=engine._product_repo.dense_catalog
    model.match.return_value=SemanticMatch("台灯",.8,.13,SimpleNamespace(rank=lambda rows,kind:[]))
    r=await engine.execute(ProductSearchSpec(normalized_query="想找台灯看书"))
    assert len(r["hits"])==4 and not r["rerank_applied"]
    assert all("item_ranking" not in h["evidence"] for h in r["hits"])
