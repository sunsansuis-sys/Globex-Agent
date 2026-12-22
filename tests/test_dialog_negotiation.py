"""离线走日志、Agent、商品工具和确认前证据校验。"""
from unittest.mock import AsyncMock

import pytest
from agentscope.message import ToolResultState

from app.application.dialog_negotiation import capacity, remember_cards
from app.application.shopping_task import prepare_task
from app.application.tools.order_tools import build_create_order_tool
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from tests.test_shopping_task import AGUIJournal, AGUIRuntime, make_orchestrator, turn


async def test_chat_resolution_history_and_reset(tmp_path):
    orch, agent, _ = make_orchestrator()
    agent.query = "背包"
    runtime = AGUIRuntime(AGUIJournal(tmp_path/"chat.db"), orch)
    await runtime.startup()
    try:
        initial = await turn(runtime, "one", "比较背包，单价不超过500元")
        first = initial["products"][0]
        unclear = await turn(runtime, "two", "这款太贵了")
        assert unclear["shoppingTask"]["stage"] == "clarify" and not unclear["products"]
        cheaper = await turn(runtime, "three", "第一款")
        assert cheaper["shoppingTask"]["readOnly"] and cheaper["products"]
        assert all(p["pricing"]["unit_major"] < first["pricing"]["unit_major"] for p in cheaper["products"])
        changed = await turn(runtime, "four", "第一款换个品牌")
        brand = cheaper["products"][0]["brand"]
        assert changed["products"] and all(p["brand"] != brand for p in changed["products"])
        skipped = await turn(runtime, "five", "之前推荐过的不要再推荐")
        history = {p["product_id"] for r in [initial, cheaper, changed] for p in r["products"]}
        assert history <= skipped["shoppingTask"]["feedback"]["rejected"].keys()
        assert not history.intersection(p["product_id"] for p in skipped["products"])
        restored = await turn(runtime, "six", "清除选购反馈")
        assert "feedback" not in restored["shoppingTask"]
        assert restored["shoppingTask"]["terms"]["price_max_major"] < first["pricing"]["unit_major"]
        reset = await turn(runtime, "seven", "重新开始，比较背包")
        assert "feedback" not in reset["shoppingTask"] and "price_max_major" not in reset["shoppingTask"]["terms"]
    finally:
        await runtime.shutdown()


async def test_capacity_followup(tmp_path):
    orch, agent, _ = make_orchestrator()
    agent.query = "背包"
    runtime = AGUIRuntime(AGUIJournal(tmp_path/"capacity.db"), orch)
    await runtime.startup()
    try:
        await turn(runtime, "one", "比较背包，单价不超过500元")
        unclear = await turn(runtime, "two", "颜色可以变，但容量不能变")
        assert unclear["shoppingTask"]["stage"] == "clarify"
        result = await turn(runtime, "three", "20L")
        assert result["shoppingTask"]["feedback"]["capacity"] == 20000
        assert result["products"] and all(capacity(p["pricing"]["spec"]) == 20000 for p in result["products"])
    finally:
        await runtime.shutdown()


def current():
    task = prepare_task({}, "比较背包，买两件，寄到美国，到手价不超过500元")
    task["candidates"] = ["P1001"]
    remember_cards(task, [dict(product_id="P1001", canonical_product_id="group", brand="Demo",
                               pricing=dict(spec="蓝色 20L", price_scope="landed", quantity=2, currency="CNY",
                                            ship_to="US", landed_total_major=289.13))])
    return {"shoppingTask":task}


def test_scopes_and_negation():
    cheaper = prepare_task(current(), "这款太贵了")
    assert cheaper["terms"]["price_max_major"] == 289.12 and cheaper["terms"]["price_scope"] == "landed"
    both = prepare_task(current(), "这款太贵了，换个品牌")
    assert both["feedback"]["brands"] == ["demo"] and both["terms"]["price_max_major"] == 289.12
    assert prepare_task(current(), "换一批，不提高预算")["feedback"]["fixed"]
    assert prepare_task(current(), "这款太贵了，改寄日本")["questions"]
    assert prepare_task(current(), "颜色可以变，但容量不能变")["feedback"]["capacity"] == 20000
    assert prepare_task(current(), "不要换一款")["questions"]
    assert prepare_task(current(), "不要 第一款")["feedback"]["rejected"] == {"P1001":"group"}
    assert "feedback" not in prepare_task(current(), "换个品牌", automatic=True)
    assert "feedback" not in prepare_task(current(), "换一批", resume=True)


@pytest.mark.parametrize("pid",["P1001","P1002"])
async def test_cannot_reuse_rejected_order_evidence(pid):
    _, agent, _ = make_orchestrator()
    rejected = prepare_task(current(), "换一款")
    task = prepare_task({"shoppingTask":rejected}, "继续")
    assert not task["readOnly"]
    token = ShoppingContext.set(ShoppingContextSnapshot("s", "b", "zh-CN", "CNY", shopping_task=task))
    try:
        service, evidence = AsyncMock(), AsyncMock()
        sku = pid+"-S1"
        evidence.find_product.return_value = {"data":{"hits":[dict(product_id=pid, canonical_product_id="group",
            default_sku_id=sku, skus=[dict(sku_id=sku)])]}}
        result = await build_create_order_tool(service, agent.bus, evidence)(
            product_id=pid, quantity=2, shipping_address={"country":"US"})
        assert result.state == ToolResultState.ERROR and "协商条件" in result.content[0].text
        assert not service.mock_calls
    finally:
        ShoppingContext.reset(token)
