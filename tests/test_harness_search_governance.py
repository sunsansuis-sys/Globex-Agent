"""检索阶段复用、交易事实新鲜度及收敛提示的确定性契约。"""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.harness import search_governance as governance
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.money import Money
from app.domain.catalog.ports.retrieval_ports import VectorHit
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.context_usage import context_diagnostic_sink
from app.infrastructure.eventbus import TradeEventBus, observe_run_events
from app.infrastructure.persistence.context_evidence import ContextEvidenceStore
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.settings import load_settings
from scripts.eval.harness.contracts import load_suite


@pytest.fixture
def turn():
    ctx = ShoppingContextSnapshot("session", "buyer", "zh-CN", "CNY")
    token = ShoppingContext.set(ctx)
    stats = []
    sink = context_diagnostic_sink.set(stats.append)
    try:
        with governance.search_turn():
            yield stats
    finally:
        context_diagnostic_sink.reset(sink)
        ShoppingContext.reset(token)


@pytest.fixture
async def repo():
    product = await InMemoryProductRepository().find_by_id("P1003")
    return InMemoryProductRepository([product])


async def search(tool, query="双肩包", **kwargs):
    result = await tool(normalized_query=query, **kwargs)
    assert result.state.value == "success"
    return json.loads(result.content[0].text)


def test_default_disabled_and_only_one_experimental_variable(monkeypatch):
    monkeypatch.setenv("SEARCH_GOVERNANCE_ENABLED", "0")
    assert not load_settings(require_llm_key=False).search_governance_enabled
    monkeypatch.setenv("SEARCH_GOVERNANCE_ENABLED", "1")
    assert load_settings(require_llm_key=False).search_governance_enabled
    strategies = load_suite()["strategies"]
    assert strategies["search_reuse"]["overrides"] == {
        **strategies["current"]["overrides"], "search_governance_enabled": True}


async def test_opt_in_and_explicit_scope_required(repo, turn):
    tool = build_product_search_tool(CatalogSearchUseCase(repo), TradeEventBus())
    for _ in range(3):
        assert "search_guidance" not in await search(tool)
    assert not turn
    assert governance.begin_search(None, repo) is None
    assert governance.begin_search(replace(ShoppingContext.current(), buyer_id=""), repo) is None


async def test_fresh_evidence_and_no_progress_despite_rewording(repo, turn, tmp_path):
    store = ContextEvidenceStore(tmp_path / "evidence.db")
    tool = build_product_search_tool(CatalogSearchUseCase(repo), TradeEventBus(), store,
                                     "layered", governance_enabled=True)
    events = []
    with observe_run_events(events.append):
        a = await search(tool, "旅行 双肩包", ship_to="CN")
        b = await search(tool, "双肩包 旅行", ship_to="CN")
        c = await search(tool, "双肩包", ship_to="CN")
    assert a["hits"] == b["hits"] == c["hits"] and "score" not in a["hits"][0]
    assert "search_guidance" not in b and "停止" in c["search_guidance"]
    assert turn[1]["reused"] == ["keyword"] and turn[2]["executed"] == ["keyword"]
    assert turn[2]["relation"] == "same_results" and turn[2]["repeated_cards"] == 1
    assert len({x["result_ref"] for x in (a, b, c)}) == 3
    assert [e.type for e in events] == ["tool.invoke", "tool.result"] * 3
    saved = await store.get("buyer", "session", c["result_ref"])
    assert saved["data"]["hits"] == events[-1].payload["hits"]
    assert "score" in saved["data"]["hits"][0] and "landed_price" in c["hits"][0]
    assert "双肩包" not in json.dumps(turn, ensure_ascii=False)
    assert not await store.get("other", "session", c["result_ref"])
    for change in ({"top_k": 1}, {"price_max_major": 0}, {"ship_to": "US"},
                   {"target_currency": "USD"}, {"required_material_tags": ["未知"]},
                   {"sku_spec": "无此规格"}, {"prefer_lightweight": True}):
        result = await search(tool, **{"ship_to": "CN", **change})
        assert not turn[-1]["converge"] and "search_guidance" not in result
    ShoppingContext.set_excluded_material_tags(["金属"])
    await search(tool, ship_to="CN")
    assert turn[-1]["unchanged"] == 1


@pytest.mark.parametrize("hybrid", [False, True])
async def test_reprice_refilter_and_invalidate_text(repo, turn, hybrid):
    tool = build_product_search_tool(CatalogSearchUseCase(repo, hybrid_enabled=hybrid),
                                     TradeEventBus(), governance_enabled=True)
    product = await repo.find_by_id("P1003")
    assert (await search(tool))["hits"]
    product.skus[0].price = Money.from_major_units(25, "CNY")
    assert (await search(tool))["hits"][0]["price_major"] == 25
    assert turn[-1]["relation"] == "changed" and turn[-1]["reused"]
    product.title += " 新款"
    await search(tool)
    assert not turn[-1]["reused"]
    for sku in product.skus:
        sku.stock = 0
    assert not (await search(tool))["hits"]
    assert turn[-1]["reused"] and not turn[-1]["converge"]
    product.skus[0].stock = 4
    for kwargs in ({"sku_id": "P1003-S1"}, {"product_id": "P1003"}, {"query": "P1003"}):
        assert (await search(tool, **kwargs))["hits"][0]["skus"][0]["stock"] == 4
        assert turn[-1]["relation"] == "verification" and not turn[-1]["reused"]
    invalid = await tool(sku_id="P1003-S1", product_id="P1002")
    assert invalid.state.value == "error"


async def test_vector_coalescing_and_rerank_retry(repo, turn):
    async def embed(query):
        await asyncio.sleep(0)
        return [1.0]
    embedding = SimpleNamespace(embed=AsyncMock(side_effect=embed))
    index = SimpleNamespace(search=AsyncMock(return_value=[VectorHit("P1003", .9)]))
    rerank = SimpleNamespace(rerank=AsyncMock(side_effect=[[float("nan")], [.7], [.6]]))
    catalog = CatalogSearchUseCase(repo, embedding, index, rerank)
    tool = build_product_search_tool(catalog, TradeEventBus(), governance_enabled=True)
    a, b = await asyncio.gather(search(tool), search(tool))
    assert {a["rerank_applied"], b["rerank_applied"]} == {False, True}
    assert any("embedding" in s["joined"] for s in turn)
    assert not (await search(tool, price_max_major=0))["hits"]
    assert turn[-1]["reused"] == ["embedding", "vector", "rerank"]
    assert embedding.embed.await_count == index.search.await_count == 1
    assert rerank.rerank.await_count == 2
    await search(tool, "背包")
    assert embedding.embed.await_count == index.search.await_count == 2
    assert rerank.rerank.await_count == 3


async def test_invalid_index_response_not_reused(repo, turn):
    index = SimpleNamespace(search=AsyncMock(side_effect=[
        [VectorHit("P1003", float("nan"))], [VectorHit("P1003", 1.)]]))
    catalog = CatalogSearchUseCase(repo, SimpleNamespace(embed=AsyncMock(return_value=[1.])), index)
    tool = build_product_search_tool(catalog, TradeEventBus(), governance_enabled=True)
    assert (await search(tool))["recall_strategy"] == "keyword_2gram"
    assert (await search(tool))["recall_strategy"] == "embedding_only"
    assert index.search.await_count == 2


async def test_empty_results_and_unrelated_queries_do_not_suppress_search(repo, turn):
    tool = build_product_search_tool(CatalogSearchUseCase(repo), TradeEventBus(), governance_enabled=True)
    for query in ("zz111", "yy222", "xx333"):
        assert "search_guidance" not in await search(tool, query)
    for _ in range(2):
        result = await search(tool, "xx333")
    assert "停止" in result["search_guidance"]
    assert turn[-1]["executed"] == ["keyword"]
    assert (await search(tool))["hits"] and not turn[-1]["converge"]


async def test_hybrid_permitted_set_and_candidate_limit(repo, turn):
    index = SimpleNamespace(search_filtered=AsyncMock(side_effect=lambda emb, top_n, product_ids:
                            [VectorHit(pid, 1.0) for pid in product_ids]))
    catalog = CatalogSearchUseCase(repo, SimpleNamespace(embed=AsyncMock(return_value=[1.])),
                                   index, hybrid_enabled=True)
    tool = build_product_search_tool(catalog, TradeEventBus(), governance_enabled=True)
    await search(tool)
    await search(tool)
    assert set(turn[-1]["reused"]) == {"embedding", "filtered_vector", "bm25"}
    await search(tool, top_k=20)
    assert not (await search(tool, price_max_major=0))["hits"]
    assert index.search_filtered.await_count == 3
    assert index.search_filtered.await_args.kwargs["product_ids"] == []


async def test_window_scope_ttl_and_bounded_storage(turn, monkeypatch):
    ctx = ShoppingContext.current()
    catalog = object()
    run = governance.begin_search(ctx, catalog)
    fetch = AsyncMock(side_effect=lambda: [42])
    clock = [0]
    monkeypatch.setattr(governance, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    result = await run.stage("embedding", "key", fetch)
    result.clear()
    assert await run.stage("embedding", "key", fetch) == [42]
    assert fetch.await_count == 1
    for changes in ({"buyer_id": "other"}, {"shopping_session_id": "other"}, {"session_fence": 1}):
        other = governance.begin_search(replace(ctx, **changes), catalog)
        await other.stage("embedding", "key", fetch)
    await governance.begin_search(ctx, object()).stage("embedding", "key", fetch)
    with governance.search_turn():
        await governance.begin_search(ctx, catalog).stage("embedding", "key", fetch)
    assert fetch.await_count == 6
    clock[0] += 31
    await run.stage("embedding", "key", fetch)
    assert fetch.await_count == 7
    for i in range(40):
        await run.stage("embedding", i, fetch)
    assert len(run.turn.entries) == 32


async def test_cancel_and_failure_never_poison_later_reads(turn):
    run = governance.begin_search(ShoppingContext.current(), object())
    started = asyncio.Event()
    async def wait():
        started.set()
        await asyncio.Event().wait()
    leader = asyncio.create_task(run.stage("vector", "same", wait))
    await started.wait()
    cancelled = asyncio.create_task(run.stage("vector", "same", wait))
    fallback = asyncio.create_task(run.stage("vector", "same", AsyncMock(return_value=[1])))
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert not leader.done()
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert await asyncio.wait_for(fallback, 2) == [1]
    fetch = AsyncMock(side_effect=[ValueError(), [], None, [1]])
    with pytest.raises(ValueError):
        await run.stage("vector", "other", fetch)
    for expected in ([], None, [1]):
        assert await run.stage("vector", "other", fetch) == expected
    assert not run.turn.pending
