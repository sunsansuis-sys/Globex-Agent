"""真实目录、AG-UI 运行时和 SQLite 日志。仅首轮由脚本模拟模型决策。"""
from ag_ui.core import RunAgentInput
from agentscope.message import AssistantMsg
import pytest

from app.application.agent_runtime import AGUIRuntime
from app.application.tools.product_search_tool import build_product_search_tool
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.eventbus import observe_run_events
from app.infrastructure.persistence.context_evidence import ContextEvidenceStore
from app.presentation.ag_ui import parse_intent
from tests.test_ag_ui import make_orchestrator
from tests.test_ag_ui_journal import body


async def test_budget_refresh_exact_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("GLOBEX_REQUIREMENT_EDITOR", "1")
    order = ["P1002-S1", "P1033-S1", "P1001-S2"]
    query = " ".join(order)
    orch, agent, _ = make_orchestrator(query=query)
    evidence = ContextEvidenceStore(tmp_path / "evidence.db")
    orch._evidence_store = evidence
    orch._budget_search = build_product_search_tool(agent.usecase, orch._bus, evidence)
    runtime = AGUIRuntime(AGUIJournal(tmp_path / "journal.db"), orch)

    async def submit(data):
        request = RunAgentInput.model_validate(data)
        events = []
        with observe_run_events(events.append):
            await runtime.start(request, parse_intent(request))
            await runtime.running[request.run_id].task
        state = (await runtime.journal.session("s1", "b1"))["state"]
        return state, events

    async def no_tool(*args, **kwargs):
        agent.calls += 1
        yield AssistantMsg(agent.name, "没有调用检索工具。")

    await runtime.startup()
    try:
        state, _ = await submit(body("first", query=f"比较 {query}，买两件，送到中国，商品小计不超过2000元"))
        task = state["shoppingTask"]
        task_id = task["taskId"]
        assert task["exactSelection"] == order
        assert [card["default_sku_id"] for card in state["products"]] == order
        agent.reply_stream = no_tool
        refs = set()
        for revision, (action, amount, expected) in enumerate([
            ("set", 398, order[1:]),
            ("set", 0, []),
            ("set", None, order),
            ("undo", 0, []),
            ("undo", 398, order[1:]),
        ], start=2):
            label = f"预算上限 {amount}，预算口径 商品合计，币种 CNY" if amount is not None else "移除预算上限"
            data = body(f"edit-{revision}", query=label if action == "set" else "撤销并重新核验")
            data["state"] = {"shoppingTask": {"terms": {"ship_to": "JP"}, "exactSelection": ["P9999-S1"]},
                             "products": [{"product_id": "P9999"}]}
            edit = dict(taskId=task_id, revision=task["revision"], action=action)
            if action == "set":
                edit["changes"] = (dict(price_max_major=amount, price_scope="subtotal", target_currency="CNY")
                                   if amount is not None else dict(price_max_major=None))
            data["forwardedProps"]["requirementEdit"] = edit
            state, events = await submit(data)
            task = state["shoppingTask"]
            tools = [e for e in events if e.type in ("tool.invoke", "tool.result")]
            assert [(e.type, e.payload["tool"]) for e in tools] == [
                ("tool.invoke", "product_search_tool"), ("tool.result", "product_search_tool")]
            assert agent.calls == 1
            args = tools[0].payload["args"]
            assert args["normalized_query"] == query and args["top_k"] == len(order)
            assert args["quantity"] == 2 and args["ship_to"] == "CN"
            assert args["price_max_major"] == amount and args["target_currency"] == "CNY"
            assert args["price_scope"] == ("unit" if amount is None else "subtotal")
            assert state["searchCompleted"] and task["checked"] and task["readOnly"]
            assert task["revision"] == task["evidenceRevision"] == revision
            assert task["taskId"] == task_id and task["exactSelection"] == order
            assert task["candidates"] == [sku.split("-")[0] for sku in expected]
            assert [card["default_sku_id"] for card in state["products"]] == expected
            ref = tools[1].payload["result_ref"]
            assert ref not in refs
            refs.add(ref)
            saved = (await evidence.get("b1", "s1", ref))["data"]
            assert saved["taskId"] == task_id and saved["evidenceRevision"] == revision
            assert [card["default_sku_id"] for card in saved["hits"]] == expected
    finally:
        await runtime.shutdown()


async def test_keyword_refresh_widens_catalog_and_waits_for_destination(tmp_path, monkeypatch):
    from tests import test_ag_ui as scripted
    from tests.test_shopping_task import turn

    monkeypatch.setenv("GLOBEX_REQUIREMENT_EDITOR", "1")
    orch, agent, _ = make_orchestrator(query="旅行三件套")
    store = ContextEvidenceStore(tmp_path / "evidence.db")
    orch._evidence_store = store
    orch._budget_search = build_product_search_tool(
        agent.usecase, orch._bus, store, governance_enabled=True, planner_enabled=True, controller_enabled=True)
    monkeypatch.setattr(scripted, "build_product_search_tool", lambda usecase, bus: orch._budget_search)
    runtime = AGUIRuntime(AGUIJournal(tmp_path / "journal.db"), orch)
    await runtime.startup()
    try:
        initial = await turn(runtime, "initial", "旅行三件套，单价不超过300元")
        assert initial["products"] and initial["shoppingTask"]["searchRef"]
        agent.fail = True
        low = await turn(runtime, "low", "单价0元")
        assert low["searchCompleted"] and low["products"] == []
        assert low["shoppingTask"]["stage"] == "empty"
        restored = await turn(runtime, "high", "预算改为300")
        assert restored["searchCompleted"]
        assert [p["product_id"] for p in restored["products"]] == [p["product_id"] for p in initial["products"]]
        assert restored["shoppingTask"]["searchRef"] != initial["shoppingTask"]["searchRef"]
        waiting = await turn(runtime, "landed", "到手价不超过500元")
        assert not waiting["searchCompleted"] and waiting["shoppingTask"]["stage"] == "clarify"
        completed = await turn(runtime, "region", "中国")
        assert completed["searchCompleted"] and completed["products"]
        assert all(p["pricing"]["ship_to"] == "CN" for p in completed["products"])
        assert agent.calls == 1
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize("query", ["预算改为300，帮我下单", "比较 P1002 和 P1003", "新任务", "继续"])
def test_other_intents_are_not_replaced_by_budget_search(monkeypatch, query):
    from app.application.shopping_task import prepare_task
    monkeypatch.setenv("GLOBEX_REQUIREMENT_EDITOR", "1")
    before = prepare_task({}, "P1001，单价不超过200元")
    after = prepare_task({"shoppingTask": before}, query)
    assert not after.get("budgetRefresh")


async def test_reference_is_scoped_and_does_not_replay_prior_price_or_private_exclusions(tmp_path):
    from app.application.budget_refresh import search_target

    store = ContextEvidenceStore(tmp_path / "scoped.db")
    ref = await store.save("b1", "s1", "products", dict(taskId="t1", query_conditions=dict(
        normalized_query="登机箱", price_max_major=900, target_currency="USD", quantity=2,
        excluded_material_tags=["金属"], max_weight_kg=4)))
    task = dict(taskId="t1", searchRef=ref, terms=dict(price_max_major=100))
    assert await search_target(task, store, "b1", "s1") == dict(normalized_query="登机箱", max_weight_kg=4)
    assert await search_target(task, store, "b2", "s1") is None
    assert await search_target(task, store, "b1", "s2") is None
    assert await search_target(dict(task, taskId="t2"), store, "b1", "s1") is None


async def test_explicit_sku_rechecks_only_its_own_price_and_rejects_stale_results(tmp_path, monkeypatch):
    from tests.test_shopping_task import turn
    monkeypatch.setenv("GLOBEX_REQUIREMENT_EDITOR", "1")
    orch, agent, _ = make_orchestrator(query="P1001-S2")
    orch._budget_search = build_product_search_tool(agent.usecase, orch._bus)
    runtime = AGUIRuntime(AGUIJournal(tmp_path / "runs.db"), orch)
    await runtime.startup()
    try:
        initial = await turn(runtime, "first", "只查 P1001-S2，单价不超过200元")
        assert initial["products"][0]["default_sku_id"] == "P1001-S2"
        agent.fail = True
        # 同款 S1 售价 189，不能为命中预算而把 S2 换成 S1。
        low = await turn(runtime, "low", "单价190元")
        assert low["searchCompleted"] and not low["products"]
        boundary = await turn(runtime, "equal", "单价199元")
        assert [p["default_sku_id"] for p in boundary["products"]] == ["P1001-S2"]
        assert agent.calls == 1
    finally:
        await runtime.shutdown()
