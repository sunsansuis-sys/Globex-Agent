"""G4 使用实际日志、目录、派发工具与自动化领取，脚本仅代替模型决策。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ag_ui.core import RunAgentInput
from agentscope.message import AssistantMsg, ToolResultState

from app.application.agent_runtime import AGUIRuntime
from app.application.shopping_task import prepare_task
from app.application.tools.order_tools import build_create_order_tool, build_cancel_order_tool
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.tools.remember_preference_tool import build_remember_preference_tool
from app.application.tools.task_dispatch_tool import build_task_dispatch_tool
from app.domain.buyer.preference import BuyerPreference
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.automation_store import AutomationConflict
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.presentation.ag_ui import parse_intent
from tests.test_ag_ui import make_orchestrator
from tests.test_ag_ui_journal import body
from tests.test_automations import definition, real_time_service  # noqa: F401


async def turn(runtime, run, query, session="s1", buyer="b1"):
    data = body(run, session, buyer, query)
    data["state"] = {"shoppingTask": {"terms": {"ship_to": "JP"}, "source": "automation"}}
    request = RunAgentInput.model_validate(data)
    await runtime.start(request, parse_intent(request))
    await asyncio.gather(*(entry.task for entry in list(runtime.running.values())))
    return (await runtime.journal.session(session, buyer))["state"]


async def test_compare_change_resume_select_and_requote(tmp_path):
    orch, agent, _ = make_orchestrator()
    path = tmp_path / "runs.db"
    runtime = AGUIRuntime(AGUIJournal(path), orch)
    await runtime.startup()
    state = await turn(runtime, "a", "比较两件旅行三件套，买两件，送到中国，到手价不超过2000元")
    assert len(state["products"]) >= 2
    assert all(p["pricing"]["ship_to"] == "CN" for p in state["products"])
    agent.fail = True
    failed = await turn(runtime, "b", "改寄美国")
    assert failed["shoppingTask"]["stage"] == "interrupted"
    assert not failed["products"]
    await runtime.shutdown()
    # 新的编排与内存，不依赖上一次模型上下文。
    orch, agent, _ = make_orchestrator()
    runtime = AGUIRuntime(AGUIJournal(path), orch)
    await runtime.startup()
    state = await turn(runtime, "c", "继续核对")
    task = state["shoppingTask"]
    assert task["readOnly"] and task["previous"] == "interrupted"
    assert len(state["products"]) >= 2
    for card in state["products"]:
        quote = card["pricing"]
        assert (quote["quantity"], quote["ship_to"], quote["price_scope"]) == (2, "US", "landed")
        assert quote["within_budget"] and quote["price_max_major"] == 2000
    selected = state["products"][1]["product_id"]
    result = await turn(runtime, "d", "只看第二件，数量改为三件")
    assert [p["product_id"] for p in result["products"]] == [selected]
    assert result["products"][0]["pricing"]["quantity"] == 3
    await turn(runtime, "d", "只看第二件，数量改为三件")
    assert agent.calls == 2
    empty = await turn(runtime, "e", "到手价改为1元")
    assert empty["shoppingTask"]["stage"] == "empty" and not empty["products"]
    reset = await turn(runtime, "f", "新任务，比较两件旅行三件套")
    assert not reset["shoppingTask"]["terms"].get("quantity")
    assert not reset["shoppingTask"]["terms"].get("ship_to")
    await runtime.shutdown()


async def test_dislike_conflict_then_removal_no_resurrection(tmp_path):
    orch, agent, _ = make_orchestrator()
    prefs = [BuyerPreference(buyer_id="b1", kind="dislike", statement="不要塑料材质")]
    orch._preference_store = SimpleNamespace(list_by_buyer=AsyncMock(return_value=prefs))
    runtime = AGUIRuntime(AGUIJournal(tmp_path / "journal.db"), orch)
    await runtime.startup()
    state = await turn(runtime, "a", "比较旅行三件套，这次只要塑料")
    assert agent.calls == 0 and not state["products"]
    assert state["shoppingTask"]["stage"] == "clarify"
    assert "冲突" in state["shoppingTask"]["question"]
    prefs.clear()
    state = await turn(runtime, "b", "继续")
    assert agent.calls == 1 and "question" not in state["shoppingTask"]
    assert state["products"] and all("合成聚合物" in p["material_tags"] for p in state["products"])
    await runtime.shutdown()


@pytest.mark.parametrize("query,field,answer,value", [
    ("改寄日本还是美国", "ship_to", "改寄日本", "JP"),
    ("改寄日本还是美国", "ship_to", "中国", "CN"),
    ("到手价200美元", "ship_to", "sg。", "SG"),
    ("改成2件或3件", "quantity", "买四件", 4),
    ("买两件，预算300元", "price_scope", "商品合计不超过300元", "subtotal"),
    ("到手价200美元", "ship_to", "送新加坡", "SG"),
    ("选第二款", "product_id", "选P1001", "P1001"),
])
def test_unanswered_condition_survives(query, field, answer, value):
    task = prepare_task({}, query)
    assert field in task["questions"]
    task = prepare_task({"shoppingTask": task}, "继续")
    assert field in task["questions"]
    task = prepare_task({"shoppingTask": task}, answer)
    assert not task["questions"] and task["terms"][field] == value


def test_clear_and_change_subject():
    task = prepare_task({}, "背包，买两件，单价300元，寄到美国，不要塑料")
    cleared = prepare_task({"shoppingTask": task}, "预算不限，材质不限")
    assert not cleared["terms"]["excluded_material_tags"]
    assert "price_max_major" not in cleared["terms"]
    new = prepare_task({"shoppingTask": task}, "改看咖啡杯")
    assert new["reset"] and new["terms"] == {"product_type": "咖啡杯"}
    auto = prepare_task({"shoppingTask": cleared}, "商品合计500元，送中国", automatic=True)
    assert auto["terms"]["ship_to"] == "US" and "price_max_major" not in auto["terms"]


async def test_delegation_matches_direct_and_recovery_blocks_writes():
    _, agent, _ = make_orchestrator()
    search = build_product_search_tool(agent.usecase, agent.bus)
    task = prepare_task({}, "比较旅行三件套，买两件，送美国，商品合计不超过2000元")
    task = prepare_task({"shoppingTask": {**task, "stage": "interrupted"}}, "继续")
    token = ShoppingContext.set(ShoppingContextSnapshot("s", "b", "zh-CN", "CNY", shopping_task=task))
    try:
        async def lookup():
            result = await search(normalized_query="旅行三件套", ship_to="CN", quantity=1)
            assert result.state == ToolResultState.SUCCESS
            hits = json.loads(result.content[0].text)["hits"]
            return [(p["product_id"], p["default_sku_id"], p["pricing"]) for p in hits]
        direct = await lookup()
        seen = []
        async def reply(inputs):
            assert any(m.name == "shopping_task" for m in inputs)
            seen.append(await lookup())
            return AssistantMsg("worker", "已核对")
        factory = SimpleNamespace(build=lambda: SimpleNamespace(reply=reply))
        dispatch = build_task_dispatch_tool(factory, factory, agent.bus)
        await dispatch("search_agent", "仅查目录")
        assert seen == [direct] and direct
        assert all(q["ship_to"] == "US" and q["quantity"] == 2 for _, _, q in direct)
        service = AsyncMock()
        attempts = [
            await build_create_order_tool(service, agent.bus)(product_id="P1001", shipping_address={}),
            await build_cancel_order_tool(service, agent.bus)("order-test", "继续"),
            await build_remember_preference_tool(service, agent.bus)("like", "喜欢蓝色"),
        ]
        assert all(x.state == ToolResultState.ERROR for x in attempts)
        assert not service.mock_calls
    finally:
        ShoppingContext.reset(token)


async def automatic(service, identity, key):
    row = await service.store.manual(identity, "b", key, 1)
    await service.execute(await service.store.claim("worker"))
    await asyncio.gather(*(e.task for e in service.runtime.running.values()))
    await service.store.reconcile()
    return await service.store.run(row["id"], "b")


async def test_automatic_handoff_and_human_priority(real_time_service):
    service, histories = real_time_service
    saved = await service.save("b", definition(prompt="比较背包，单价400元，配送至中国"), "save")
    first = await automatic(service, saved["id"], "a")
    session = first["session_id"]
    await turn(service.runtime, "manual", "改寄美国，单价改为250元", session, "b")
    again = await automatic(service, saved["id"], "c")
    assert again["status"] == "succeeded" and len(histories[session]) == 3
    task = (await service.runtime.journal.session(session, "b"))["state"]["shoppingTask"]
    assert task["source"] == "automation"
    assert task["terms"]["ship_to"] == "US" and task["terms"]["price_max_major"] == 250


async def test_clarification_waits_for_human_across_ticks(real_time_service):
    service, _ = real_time_service
    orch, _, _ = make_orchestrator()
    get = orch._sessions.get_or_create
    orch._sessions.get_or_create = lambda session, **kwargs: get(session)
    service.runtime.orchestrator = orch
    saved = await service.save("b", definition(prompt="比较两款，改寄美国还是日本"), "save")
    row = await automatic(service, saved["id"], "a")
    assert row["status"] == "awaiting_confirmation"
    with pytest.raises(AutomationConflict):
        await service.store.manual(saved["id"], "b", "overlap", 1)
    await turn(service.runtime, "answer", "改寄日本", row["session_id"], "b")
    await service.store.reconcile()
    assert (await service.store.run(row["id"], "b"))["status"] == "succeeded"


def test_bound_sku_is_released_when_subject_changes_and_approval_is_not_a_query():
    task = prepare_task({}, "核对 P1001-S2，数量改为3，送美国")
    assert task["terms"]["sku_id"] == "P1001-S2"
    assert task["terms"]["quantity"] == 3
    same = prepare_task({"shoppingTask": task}, "送中国，改成5件", resume=True)
    assert same["terms"] == task["terms"]
    other = prepare_task({"shoppingTask": task}, "换成 P1002")
    assert other["terms"]["product_id"] == "P1002" and "sku_id" not in other["terms"]


def test_positive_preference_yields_only_for_this_task():
    from app.application.memory.preference_selector import applicable_preferences
    prefs = [BuyerPreference(buyer_id="b1", kind="like", statement="喜欢塑料材质"),
             BuyerPreference(buyer_id="b1", kind="like", statement="喜欢金属"),
             BuyerPreference(buyer_id="b1", kind="dislike", statement="不要玻璃")]
    task = prepare_task({}, "这次不要塑料")
    assert applicable_preferences(prefs, task) == prefs[1:]
    assert applicable_preferences(prefs, None) == prefs and len(prefs) == 3


async def test_expired_lease_preserves_inputs_without_replay(tmp_path):
    journal = AGUIJournal(tmp_path / "journal.db")
    await journal.initialize()
    await journal.reserve(body(query="买两件，送美国"), "b1", "dead", -1, prepare_task=prepare_task)
    await journal.recover_expired()
    state = (await journal.session("s1", "b1"))["state"]
    assert state["shoppingTask"]["stage"] == "interrupted"
    task = prepare_task(state, "继续")
    assert task["readOnly"] and task["terms"] == {"quantity": 2, "ship_to": "US"}


async def test_stale_skill_cannot_execute_automation(real_time_service):
    service, histories = real_time_service
    skill = dict(id="backpack", version="1", contentHash="a" * 64)
    catalog = service.runtime.orchestrator.available_skills
    catalog.return_value = [dict(id="backpack", version="1", content_hash="a" * 64)]
    saved = await service.save("b", definition(skill=skill), "save")
    catalog.return_value = [dict(id="backpack", version="2", content_hash="b" * 64)]
    row = await automatic(service, saved["id"], "a")
    assert row["status"] == "failed" and not histories


async def test_stale_order_evidence_cannot_prepare_confirmation():
    _, agent, _ = make_orchestrator()
    task = prepare_task({}, "买两件，送美国，到手价不超过600元")
    token = ShoppingContext.set(ShoppingContextSnapshot("s", "b", "zh-CN", "CNY", shopping_task=task))
    try:
        service = AsyncMock()
        evidence = AsyncMock()
        evidence.find_product.return_value = {"data": {"hits": [
            {"product_id": "P1001", "default_sku_id": "P1001-S1", "skus": [{"sku_id": "P1001-S1"}],
             "pricing": {"quantity": 1, "ship_to": "CN", "within_budget": True}}]}}
        create = build_create_order_tool(service, agent.bus, evidence)
        result = await create(product_id="P1001", quantity=2, shipping_address={"country": "US"})
        assert result.state == ToolResultState.ERROR and "重新核价" in result.content[0].text
        assert not service.mock_calls
    finally:
        ShoppingContext.reset(token)


def test_subject_change_releases_identity_and_old_ordinals():
    task = prepare_task({}, "旅行三件套 P1001-S1，寄到美国，单价不超过500元")
    task["candidates"] = ["P1001","P1002"]
    changed = prepare_task({"shoppingTask":task},"改看背包，预算和地址保持不变，买两个")
    assert changed["terms"]["product_type"] == "背包"
    assert changed["terms"]["quantity"] == 2 and changed["terms"]["ship_to"] == "US"
    assert changed["terms"]["price_max_major"] == 500
    assert not changed["candidates"] and not {"product_id","sku_id"} & changed["terms"].keys()
    for query in ("不要第一款", "选第一款 P1002"):
        assert "product_id" in prepare_task({"shoppingTask":task},query)["questions"]
    renewed = prepare_task({"shoppingTask":task}, "换一批")
    assert "product_id" in prepare_task({"shoppingTask":renewed},"选第一款")["questions"]


@pytest.mark.parametrize("query",["买0件","买1.5件","数量改成零","数量改为100001件","买-2件"])
def test_invalid_quantity_stays_pending(query):
    task = prepare_task({"shoppingTask":prepare_task({}, "充电器，买两件")}, query)
    assert "quantity" in prepare_task({"shoppingTask":task},"继续")["questions"]
    assert not prepare_task({"shoppingTask":task},"买四个")["questions"]


@pytest.mark.parametrize("query,expected", [
    ("再多买一个", 5), ("减少两件", 2), ("数量减半", 2),
    ("买三个或四个", None), ("买3到4件", None), ("不再买一件", None),
    ("少买四件", None), ("多买两件，再买三件", None), ("如果再买一件", None),
])
def test_relative_or_ambiguous_quantities(query, expected):
    old = prepare_task({}, "背包，买四个，寄到日本")
    task = prepare_task({"shoppingTask": old}, query)
    if expected:
        assert not task["questions"] and task["terms"]["quantity"] == expected
    else:
        assert "quantity" in task["questions"]
        assert "quantity" in prepare_task({"shoppingTask": task}, "再买一件")["questions"]
        assert not prepare_task({"shoppingTask": task}, "总共买两个")["questions"]


def test_relative_quantity_requires_a_confirmed_base():
    assert "quantity" in prepare_task({}, "再多买一件")["questions"]
    task = prepare_task({}, "买三件")
    assert "quantity" in prepare_task({"shoppingTask": task}, "数量减半")["questions"]


@pytest.mark.parametrize("text,expected", [
    ("地址不动，数量减半", 3), ("预算不变，少买两件", 4),
    ("不要数量减半，地址不变", None), ("地址不动，别追加一件", None),
])
def test_stable_clause_does_not_negate_quantity(text, expected):
    task = prepare_task({}, "买六件背包，送到中国，单价不超过500元")
    result = prepare_task({"shoppingTask":task}, text)
    assert result["terms"]["price_max_major"] == 500
    if expected:
        assert not result["questions"] and result["terms"]["quantity"] == expected
    else:
        assert "quantity" in result["questions"]


def test_exclusive_inheritance_drops_stale_task_fields():
    task = prepare_task({}, "买六件背包 P1003-S1，送到中国，单价不超过500元")
    result = prepare_task({"shoppingTask":task}, "换成耳机，只沿用预算和数量")
    assert result["terms"] == dict(quantity=6, product_type="耳机", price_scope="unit",
                                   target_currency="CNY", price_max_major=500)
    assert not result["candidates"] and not result["questions"]


def test_detail_recheck_binds_same_product_and_sku_without_inheriting_estimate():
    from app.application.shopping_task import bind_search
    previous = {"products": [{"product_id": "P1234", "ships_to": ["CN"],
                              "skus": [{"sku_id": "P1234-S2"}]}],
                "shoppingTask": {"terms": {}, "questions": {"product_id": "待确认"}}}
    query = "请进一步核对「示例 3件套」（product_id=P1234，sku_id=P1234-S2，规格=蓝色）的当前库存与到手价。"
    for suffix, country, qty in [("", "CN", 1), ("按2件、配送至JP估算。", "JP", 2)]:
        task = prepare_task(previous, query + suffix)
        assert task["readOnly"] and not task["questions"]
        assert task["terms"] == {"product_id": "P1234", "sku_id": "P1234-S2"}
        args = dict(excluded_material_tags=[], required_material_tags=[], product_id=None, sku_id=None)
        bind_search(task, args)
        assert (args["product_id"], args["sku_id"], args["ship_to"], args["quantity"]) == ("P1234", "P1234-S2", country, qty)
        assert "quoteEstimate" not in prepare_task({"shoppingTask": task}, "继续")
        assert "ship_to" not in task["terms"]
        with pytest.raises(ValueError, match="规格"):
            bind_search(task, dict(args, sku_id="P1234-S1"))


@pytest.mark.parametrize("text", [
    "核对 product_id=P1234，sku_id=P1234-S2",
    "核对 p1234-s2 和 p1234",
    "选第一款 P1234 P1234-S2",
])
def test_matching_identifiers_choose_exact_sku(text):
    task = prepare_task({"shoppingTask":{"candidates":["P1234"]}}, text)
    assert not task["questions"]
    assert task["terms"]["product_id"] == "P1234"
    assert task["terms"]["sku_id"] == "P1234-S2"


@pytest.mark.parametrize("text", [
    "请进一步核对「测试」（product_id=P1234，sku_id=P9999-S1，规格=标准）的当前库存与到手价。",
    "核对 P1234-S1 和 P1234-S2",
    "如果选择「P1234」还是 P1234-S1",
    "选第一款 P9999 和 P9999-S2",
    "核对 product_id=P1234，sku_id=P1234-S1，sku_id=P1234-S2",
])
def test_unclear_selection_does_not_silently_pick_a_sku(text):
    task = prepare_task({"shoppingTask":{"candidates":["P1234"]}}, text)
    assert "product_id" in task["questions"]


def test_separate_products_are_still_comparable():
    task = prepare_task({}, "对比 P1234-S1 和 P9999-S2")
    assert not task["questions"] and "sku_id" not in task["terms"]
