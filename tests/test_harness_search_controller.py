"""执行前控制的真实目录、并发、工具中间件和证据边界。"""
import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import pytest
from agentscope.message import ToolResultState

from app.application.agents.product_candidate_projection import ProductCandidateProjection
from app.application.agents.search_agent import SearchAgentFactory
from app.application.harness.search_controller import MAX_DISCOVERY_CALLS
from app.application.harness.search_governance import search_turn
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.context_usage import context_diagnostic_sink
from app.infrastructure.eventbus import TradeEventBus, observe_run_events
from app.infrastructure.persistence.context_evidence import ContextEvidenceStore
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.resilience import CircuitBreakerRegistry
from app.infrastructure.settings import load_settings
from app.infrastructure.throttle import GatewayThrottle
from scripts.eval.harness.contracts import load_suite
from tests.test_harness_middleware import _call
from tests.test_retrieval import _settings

OWNER = ("synthetic", "session")
BAG = dict(normalized_query="背包", product_type="背包")


@pytest.fixture
def context():
    events, records = [], []
    token = ShoppingContext.set(ShoppingContextSnapshot("session", "synthetic", "zh-CN", "CNY"))
    sink = context_diagnostic_sink.set(records.append)
    try:
        with observe_run_events(events.append):
            yield events, records
    finally:
        context_diagnostic_sink.reset(sink)
        ShoppingContext.reset(token)


@pytest.fixture(scope="module")
def catalog():
    return CatalogSearchUseCase(InMemoryProductRepository(), hybrid_enabled=True)


def build(catalog, store=None, **options):
    return build_product_search_tool(catalog, TradeEventBus(), store, "layered", controller_enabled=True, **options)


async def success(tool, **kwargs):
    result = await tool(**kwargs)
    assert result.state == ToolResultState.SUCCESS, result.content[0].text
    return json.loads(result.content[0].text)


async def blocked(tool, context, reason, **kwargs):
    events, records = context
    chunk = await tool(**kwargs)
    assert chunk.state == ToolResultState.ERROR and chunk.content[0].text.startswith("[error]")
    notice = events[-1].payload
    assert records[-1]["type"] == "search_decision"
    assert records[-1]["reason"] == notice["search_decision"]["reason"] == reason
    assert not notice["search_decision"]["allowed"]
    assert "hits" not in notice and "result_ref" not in notice


def test_independent_configuration(monkeypatch):
    for flag in ("SEARCH_PLANNER_ENABLED", "SEARCH_GOVERNANCE_ENABLED", "SEARCH_CONTROLLER_ENABLED"):
        monkeypatch.setenv(flag, "0")
    assert not load_settings(require_llm_key=False).search_planning_active
    monkeypatch.setenv("SEARCH_CONTROLLER_ENABLED", "1")
    settings = load_settings(require_llm_key=False)
    assert settings.search_planning_active and not settings.search_governance_enabled
    strategies = load_suite()["strategies"]
    assert strategies["search_controller"]["overrides"] == {
        **strategies["search_planner"]["overrides"], "search_controller_enabled": True}


@pytest.mark.parametrize("reuse", [False, True])
async def test_exact_repairs_are_real_and_auditable(tmp_path, catalog, context, reuse):
    events, records = context
    store = ContextEvidenceStore(tmp_path/"evidence.db")
    tool = build(catalog, store, governance_enabled=reuse)
    with search_turn(owner=OWNER, request="预算改为180元人民币，仍寄到中国。只查询 P1003-S1 的到手价。"):
        for params in ({"sku_id": "P1003-S1"}, {"normalized_query": "核对 p1003-s1"}):
            data = await success(tool, **params)
            assert data["recall_strategy"] == "exact_id_lookup"
            assert data["hits"][0]["landed_price"]["ship_to"] == "CN"
            assert data["search_plan"]["reason"] == "exact_checked"
            decision = events[-1].payload["search_decision"]
            assert set(decision["corrected_fields"]) == {"price_max_major", "ship_to"}
            assert decision["remaining_discovery_calls"] == MAX_DISCOVERY_CALLS
            assert data["query_conditions"] == events[-2].payload["args"]
            saved = (await store.get(*OWNER, data["result_ref"]))["data"]
            assert saved["query_conditions"]["price_max_major"] == 180
            assert saved["search_decision"] == decision
        assert len(await store.search(*OWNER, kind="products")) == 2
    with search_turn(owner=OWNER, request="预算改为1元，寄到中国"):
        data = await success(tool, sku_id="P1003-S1")
        assert not data["hits"] and data["filtered_out"][0]["reason"] == "over_price_cap"
    assert "P1003" not in json.dumps(records) and "synthetic" not in json.dumps(records)


@pytest.mark.parametrize("text,params,reason", [
    ("预算不限", {"price_max_major": 10}, "unexpected_price_limit"),
    ("预算180元", {"price_max_major": 181}, "budget_mismatch"),
    ("预算30美元", {"target_currency": "CNY"}, "budget_mismatch"),
    ("寄到中国", {"ship_to": "US"}, "destination_mismatch"),
    ("找耳机", {}, "type_mismatch"),
    ("请算到手价", {}, "destination_required"),
    ("预算100元到200元", {}, "ambiguous"),
    ("预算100元，预算200元", {}, "ambiguous"),
    ("不要寄到美国", {}, "ambiguous"),
    ("不能寄到中国", {}, "ambiguous"),
    ("寄到中国还是美国", {}, "ambiguous"),
    ("如果预算200元会怎样", {}, "ambiguous"),
])
async def test_conflicts_never_reach_catalog_or_store(text, params, reason, context):
    service, store = AsyncMock(), AsyncMock()
    with search_turn(owner=OWNER, request=text):
        await blocked(build(service, store), context, reason, **BAG, **params)
    service.execute.assert_not_awaited()
    store.save.assert_not_awaited()


async def test_independent_condition_does_not_hide_explicit_constraints(catalog, context):
    tool = build(catalog)
    with search_turn(owner=OWNER, request="找背包送CN，按CNY展示，预算不限。如果重复检索受限，直接用第一次的证据回答。"):
        view = await success(tool, **BAG)
        assert view["query_conditions"]["ship_to"] == "CN"
        await blocked(tool, context, "compare", **BAG)


async def test_only_blank_soft_preference_is_treated_as_absent(catalog, context):
    tool = build(catalog)
    with search_turn(owner=OWNER, request="预算改为180元人民币，仍寄到中国"):
        view = await success(tool, sku_id="P1003-S1", preferred_product_type="")
        assert view["query_conditions"]["preferred_product_type"] is None
        assert set(view["search_decision"]["corrected_fields"]) == {"ship_to", "price_max_major", "preferred_product_type"}
        assert (await tool(sku_id="P1003-S1", preferred_product_type="未知")).state == ToolResultState.ERROR
        assert (await tool(sku_id="P1003-S1", product_type="")).state == ToolResultState.ERROR


async def test_compare_preserves_projection_and_fresh_id_access(catalog, context, tmp_path):
    events, _ = context
    store = ContextEvidenceStore(tmp_path/"results.db")
    tool = build(catalog, store)
    with search_turn(owner=OWNER, request="找背包送CN，预算不限"):
        first = await success(tool, **BAG)
        assert first["search_plan"]["action"] == "compare"
        projection = ProductCandidateProjection("背包")
        assert projection.apply(events[-1].payload)
        await blocked(build(catalog, store), context, "compare", normalized_query="双肩包 旅行",
                      product_type="背包", top_k=10, prefer_lightweight=True)
        assert not projection.apply(events[-1].payload)
        assert len(projection.result["hits"]) == len(first["hits"]) >= 3
        assert [p["product_id"] for p in projection.result["hits"]] == [p["product_id"] for p in first["hits"]]
        assert len(await store.search(*OWNER, kind="products")) == 1
        exact = await success(tool, product_id="P1003")
        assert exact["result_ref"] != first["result_ref"] and exact["search_decision"]["reason"] == "exact"
        other = await success(tool, **BAG, required_material_tags=["金属"])
        assert not other["hits"] and other["search_decision"]["group_attempt"] == 1


async def test_single_rewrite_or_truncation_retry(context):
    from tests.test_harness_search_planner import three_bags
    catalog = three_bags()
    tool = build(catalog)
    with search_turn(owner=OWNER, request="推荐四款背包，送CN"):
        first = await success(tool, **BAG)
        assert first["search_plan"]["action"] == "expand"
        await blocked(tool, context, "duplicate", **BAG, top_k=8)
        second = await success(tool, normalized_query="双肩包 通勤", product_type="背包")
        assert second["search_decision"]["reason"] == "expand"
        await blocked(tool, context, "clarify", **BAG)
    with search_turn(owner=OWNER, request="推荐三款背包送CN"):
        first = await success(tool, **BAG, top_k=1)
        assert first["search_plan"]["next_top_k"] == 3
        await blocked(tool, context, "limit_required", **BAG, top_k=1)
        await blocked(tool, context, "limit_required", **BAG, top_k=3, prefer_lightweight=True)
        await blocked(tool, context, "limit_required", normalized_query="其他背包", product_type="背包", top_k=3)
        second = await success(tool, **BAG, top_k=3)
        assert second["search_decision"]["reason"] == "increase_limit"
        assert second["search_plan"]["action"] == "compare"


@pytest.mark.parametrize("action", ["read_page", "verify"])
async def test_page_and_targeted_verification_do_not_restart_discovery(tmp_path, action, context):
    from tests.test_harness_search_planner import three_bags
    catalog = three_bags()
    async def execute(spec):
        result = await catalog.execute(spec)
        if not spec.exact_identifiers():
            if action == "read_page":
                result["hits"][0]["description"] = " ".join(map(str, range(16000)))
            else:
                result["hits"][0].pop("landed_price")
        return result

    service = AsyncMock()
    service.execute.side_effect = execute
    store = ContextEvidenceStore(tmp_path/"evidence.db")
    tool = build(service, store)
    with search_turn(owner=OWNER, request="预算不限送到中国"):
        first = await success(tool, **BAG)
        assert first["search_plan"]["action"] == action
        await blocked(tool, context, action, **BAG)
        assert service.execute.await_count == 1
        assert (await store.get(*OWNER, first["result_ref"]))["data"]["hits"]
        assert (await success(tool, sku_id="P1003-S1"))["search_plan"]["reason"] == "exact_checked"


async def test_budget_turn_owner_fence_and_bypass(catalog, context):
    tool = build(catalog)
    await blocked(tool, context, "missing_scope", **BAG)
    with search_turn(owner=("other", "session"), request="预算1元"):
        await blocked(tool, context, "missing_scope", **BAG)
    with search_turn(owner=OWNER):
        for i in range(MAX_DISCOVERY_CALLS):
            view = await success(tool, **BAG, price_max_major=i)
            assert view["search_decision"]["remaining_discovery_calls"] == MAX_DISCOVERY_CALLS - i - 1
        await blocked(tool, context, "turn_limit", **BAG, price_max_major=500)
        for args in ({"sku_id":"P1003-S1"}, {"normalized_query":"P1003"}, {"product_id":"P1003"}):
            assert (await success(tool, **args))["recall_strategy"] == "exact_id_lookup"
        ShoppingContext.set_session_fence(2)
        assert (await success(tool, **BAG))["search_decision"]["group_attempt"] == 1
    with search_turn(owner=OWNER):
        assert (await success(tool, **BAG))["search_decision"]["group_attempt"] == 1


async def test_concurrent_cancel_failure_and_retry(context, catalog):
    entered = asyncio.Event()
    async def wait(spec):
        entered.set()
        await asyncio.Event().wait()
    service = AsyncMock()
    service.execute.side_effect = wait
    tool = build(service)
    with search_turn(owner=OWNER):
        pending = asyncio.create_task(tool(**BAG))
        await asyncio.wait_for(entered.wait(), 2)
        await blocked(tool, context, "in_progress", **BAG)
        assert service.execute.await_count == 1
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        service.execute.side_effect = ValueError("目录读取失败")
        assert (await tool(**BAG)).state == ToolResultState.ERROR
        service.execute.side_effect = catalog.execute
        view = await success(tool, **BAG)
        assert view["search_decision"]["group_attempt"] == 1
        assert view["search_decision"]["remaining_discovery_calls"] == MAX_DISCOVERY_CALLS - 3


async def test_factory_block_is_not_a_completed_prerequisite_or_order_evidence(tmp_path, context, catalog):
    settings = replace(_settings(tmp_path), harness_enabled=True, search_controller_enabled=True)
    factory = SearchAgentFactory(settings, catalog, TradeEventBus(), None, CircuitBreakerRegistry(), GatewayThrottle(1, 0))
    tool = factory.build_tools()[0]
    with search_turn(owner=OWNER, request="预算180元，寄到中国"):
        blocked_call = await _call(tool, sku_id="P1003-S1", ship_to="US")
        assert blocked_call.state == ToolResultState.ERROR
        assert not factory._sequencing.called("session")
        assert not await factory.evidence_store.find_product(*OWNER, sku_id="P1003-S1")
        success_call = await _call(tool, sku_id="P1003-S1")
        assert success_call.state == ToolResultState.SUCCESS
        assert factory._sequencing.called("session") == ["product_search_tool"]
        assert await factory.evidence_store.find_product(*OWNER, sku_id="P1003-S1")
