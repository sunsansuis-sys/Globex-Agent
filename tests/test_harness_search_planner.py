"""检索规划按可见事实和买家要求给出建议，不绕过实时取证。"""
import json
from dataclasses import replace

import pytest

from app.application.harness.search_governance import search_turn
from app.application.harness.search_planner import SearchGoal, SearchPlanner, plan_query
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.context_usage import context_diagnostic_sink
from app.infrastructure.eventbus import TradeEventBus, observe_run_events
from app.infrastructure.persistence.context_evidence import ContextEvidenceStore
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.settings import load_settings
from scripts.eval.harness.contracts import load_suite

OWNER = ("buyer", "session")
SCOPE = ("catalog", *OWNER, 1)
SPEC = ProductSearchSpec(normalized_query="背包", product_type="背包", ship_to="CN")


def test_isolated_switch(monkeypatch):
    monkeypatch.setenv("SEARCH_PLANNER_ENABLED", "0")
    assert not load_settings(require_llm_key=False).search_planner_enabled
    monkeypatch.setenv("SEARCH_PLANNER_ENABLED", "1")
    monkeypatch.setenv("SEARCH_GOVERNANCE_ENABLED", "0")
    settings = load_settings(require_llm_key=False)
    assert settings.search_planner_enabled and not settings.search_governance_enabled
    strategies = load_suite()["strategies"]
    assert strategies["search_planner"]["overrides"] == {
        **strategies["search_reuse"]["overrides"], "search_planner_enabled": True}


@pytest.mark.parametrize("text,count", [
    ("给我推荐一款", 1), ("对比两款，买5件", 2), ("给我 4 款", 4),
    ("我要5件", 3), ("看第2款", 3), ("一款背包和两款耳机", 3), ("只要10款", 10),
])
def test_count_is_not_order_quantity(text, count):
    assert SearchGoal.parse(text).count == count


def test_plan_does_not_rewrite_filters_or_specific_queries():
    spec = replace(SPEC, price_max_major=300, required_material_tags=["布"], top_k=2)
    assert plan_query(spec) == replace(spec, normalized_query="背包 双肩包")
    for change in ({"sku_id": "P1003-S1"}, {"product_id": "P1003"}, {"product_type": None},
                   {"normalized_query": "背包 35L"}, {"normalized_query": "P1003-S1"},
                   {"normalized_query": "耳机"}, {"normalized_query": "背包 防雨罩"}):
        original = replace(spec, **change)
        assert plan_query(original) == original


def three_bags():
    """明确限定三款，保证故障注入后只剩两款；目录新增款式不改变实验前提。"""
    from app.infrastructure.persistence.seed_products import build_seed_products
    bags = [p for p in build_seed_products() if p.product_id in {"P1003", "P1018", "P1049"}]
    assert len(bags) == 3
    return CatalogSearchUseCase(InMemoryProductRepository(bags), hybrid_enabled=True)


@pytest.fixture
async def result():
    row = await three_bags().execute(plan_query(SPEC))
    assert len(row["hits"]) >= 3
    return row


def assess(result, *, planner=None, spec=SPEC, view=None, scope=SCOPE):
    return (planner or SearchPlanner()).assess(scope, spec, result, view if view is not None else result)


@pytest.mark.parametrize("issue", ["sku", "stock", "price", "currency", "quote", "ship", "type", "duplicate"])
def test_missing_inconsistent_or_duplicate_facts_are_not_sufficient(result, issue):
    hit = result["hits"][0]
    if issue == "sku":
        hit["eligible_sku_ids"] = []
    if issue == "stock":
        for sku in hit["skus"]:
            sku["stock"] = 0
    if issue == "price":
        hit["price_major"] = float("nan")
    if issue == "currency":
        hit["currency"] = "USD"
    if issue == "quote":
        hit["landed_price"] = {"unavailable_reason": "unsupported"}
    if issue == "ship":
        hit["landed_price"]["ship_to"] = "US"
    if issue == "type":
        hit["product_type"] = "耳机"
    if issue == "duplicate":
        hit["canonical_product_id"] = result["hits"][1]["canonical_product_id"] = "same"
    plan = assess(result)
    assert plan["qualified"] == 2 and plan["action"] != "compare"
    if issue not in {"type", "duplicate"}:
        assert plan["action"] == "verify"


def test_visibility_limit_and_request_context(result):
    assert assess(result)["action"] == "compare"
    visible = {"hits": result["hits"][:1], "next_offset": 1}
    assert assess(result, view=visible)["action"] == "read_page"
    truncated = {**result, "hits": result["hits"][:1]}
    plan = assess(truncated, spec=replace(SPEC, top_k=1))
    assert plan["action"] == "increase_limit" and plan["next_top_k"] == 3
    for query, spec, reason in [
        ("给我到手价", replace(SPEC, ship_to=None), "destination_required"),
        ("送到美国", SPEC, "destination_mismatch"),
        ("预算不限", replace(SPEC, price_max_major=300), "unexpected_price_limit"),
        ("预算200元", SPEC, "budget_mismatch"),
        ("预算300美元", replace(SPEC, price_max_major=300), "budget_mismatch"),
        ("预算原是300元，预算不限，预算改为200元", SPEC, "ambiguous_budget"),
        ("找耳机", SPEC, "type_mismatch"),
    ]:
        plan = assess(result, planner=SearchPlanner(query, OWNER), spec=spec)
        assert plan["reason"] == reason and plan["action"] != "compare"
    assert assess(result, planner=SearchPlanner("预算300元，寄到中国", OWNER),
                  spec=replace(SPEC, price_max_major=300))["action"] == "compare"


def test_limit_rewrites_without_counting_prior_stock_or_crossing_scope(result):
    planner = SearchPlanner("推荐两款", OWNER)
    single = {**result, "hits": result["hits"][:1], "total_candidates": 1}
    assert assess(single, planner=planner)["action"] == "expand"
    other = {**single, "hits": result["hits"][1:2]}
    plan = assess(other, planner=planner, spec=replace(SPEC, normalized_query="双肩包", prefer_lightweight=True))
    assert plan["qualified"] == 1 and plan["reason"] == "no_progress"
    for change in ({"price_max_major": 300}, {"excluded_material_tags": ["金属"]}, {"max_weight_kg": 3}):
        assert assess(single, planner=planner, spec=replace(SPEC, **change))["action"] == "expand"
    for scope in (("catalog", "other", "session", 1), ("catalog", "buyer", "other", 1),
                  ("catalog", *OWNER, 2), ("other", *OWNER, 1)):
        plan = assess(single, planner=planner, scope=scope)
        assert plan["action"] == "expand"
        assert plan["target"] == (2 if scope[1:3] == OWNER else 3)
    assert assess({**single, "hits": [], "filtered_out": [{"reason": "over_price_cap"}]})["reason"] == "hard_constraints"


@pytest.mark.parametrize("reuse", [False, True])
async def test_real_tool_with_and_without_stage_reuse(tmp_path, reuse):
    token = ShoppingContext.set(ShoppingContextSnapshot("session", "buyer", "zh-CN", "CNY"))
    records, events = [], []
    sink = context_diagnostic_sink.set(records.append)
    try:
        store = ContextEvidenceStore(tmp_path/"evidence.db")
        catalog = three_bags()
        args = dict(normalized_query="背包", product_type="背包", ship_to="CN")
        tool = build_product_search_tool(catalog, TradeEventBus(), store, "layered",
                                         planner_enabled=True, governance_enabled=reuse)
        off = build_product_search_tool(catalog, TradeEventBus(), store, "layered")

        async def call(fn=tool, **params):
            chunk = await fn(**params)
            return json.loads(chunk.content[0].text)

        with search_turn(request="推荐两款背包送CN", owner=OWNER), observe_run_events(events.append):
            original = await call(off, **args)
            assert "search_plan" not in original and "effective_query" not in original
            view = await call(**args)
            plan = view["search_plan"]
            assert plan["action"] == "compare" and plan["target"] == 2
            assert plan["expanded"] and "search_guidance" not in view
            assert view["query_conditions"]["normalized_query"] == "背包"
            assert events[-1].payload["search_plan"] == plan
            assert ("search_governance" in events[-1].payload) == reuse
            assert records[-1] == {"type": "search_plan", **plan}
            assert "背包" not in json.dumps(records, ensure_ascii=False)
            archive = (await store.get(*OWNER, view["result_ref"]))["data"]
            assert archive["effective_query"] == "背包 双肩包"
            assert archive["hits"] == events[-1].payload["hits"]
            assert "search_plan" not in archive
            for sku_id, reason in [("P1003-S1", "exact_checked"), ("P1003-S99", "exact_incomplete")]:
                exact = await call(sku_id=sku_id, **args)
                assert exact["search_plan"]["reason"] == reason and "effective_query" not in exact
                assert exact["recall_strategy"] == "exact_id_lookup"
        assert "search_plan" not in await call(**args)
        with search_turn(request="推荐四款", owner=OWNER):
            first = await call(**args)
            assert first["search_plan"]["action"] == "expand"
            assert (await call(**args))["search_plan"]["action"] == "clarify"
    finally:
        context_diagnostic_sink.reset(sink)
        ShoppingContext.reset(token)
