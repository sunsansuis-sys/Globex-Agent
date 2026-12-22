"""F4 合成多轮脚本。检验条件和检索参数，独立于模型推荐效果。"""
import asyncio

import pytest

from app.application.requirement_edit import RequirementEdit
from app.application.shopping_task import bind_search, clarification, prepare_task
from app.infrastructure.ag_ui_journal import AGUIJournal, JournalConflict, JournalForbidden, RequirementConflict
from tests.test_ag_ui_journal import body


@pytest.fixture(autouse=True)
def editor(monkeypatch):
    monkeypatch.setenv("GLOBEX_REQUIREMENT_EDITOR", "1")


def panel(task, action="set", **changes):
    return RequirementEdit(taskId=task["taskId"], revision=task["revision"], action=action, changes=changes or None)


def search(task):
    args = dict(quantity=9, ship_to="US", price_max_major=800, price_scope="subtotal", target_currency="USD",
                sku_spec="S", required_material_tags=[], excluded_material_tags=[], product_id=None, sku_id=None)
    bind_search(task, args)
    return args


def budget(amount, scope="unit", currency="CNY"):
    return dict(price_scope=scope, price_max_major=amount, target_currency=currency)


@pytest.mark.parametrize("query,delta", [
    ("预算改为500", budget(500)), ("change budget to 500", budget(500)),
    ("单价300元", budget(300)), ("unit price USD 60", budget(60, currency="USD")),
    ("subtotal 40 EUR", budget(40, "subtotal", "EUR")), ("商品小计500元", budget(500, "subtotal")),
    ("含运税总价200元", budget(200, "landed")), ("landed total 250 CNY", budget(250, "landed")),
    ("买两件", dict(quantity=2)), ("buy 3", dict(quantity=3)), ("quantity: 5", dict(quantity=5)),
    ("寄到美国", dict(ship_to="US")), ("改寄日本", dict(ship_to="JP")), ("ship to SG", dict(ship_to="SG")),
    ("deliver to China", dict(ship_to="CN")), ("ship to the EU", dict(ship_to="EU")),
    ("size XL", dict(size="XL")), ("尺码改成S", dict(size="S")), ("XXL码", dict(size="XXL")),
    ("灰色", dict(color="灰色")), ("white", dict(color="白色")), ("红色", dict(color="红色")),
    ("blue size L", dict(size="L", color="蓝色")), ("移除尺码", dict(size=None)),
    ("remove color", dict(color=None)), ("清除预算", dict(price_max_major=None)),
    ("clear budget", dict(price_max_major=None)), ("取消数量", dict(quantity=None)),
    ("remove destination", dict(ship_to=None)), ("移除配送地区", dict(ship_to=None)),
])
def test_dialog_panel_equivalence(query, delta):
    before = prepare_task({}, "黑色连帽卫衣 M 码，单价不超过300元，买两件，送到中国")
    state = {"shoppingTask": before}
    chat = prepare_task(state, query)
    form = prepare_task(state, "显示消息不作为增量，寄到日本", edit=panel(before, **delta))
    assert chat["terms"] == form["terms"]
    assert chat["questions"] == form["questions"] == {}
    assert chat["constraints"] == form["constraints"]
    assert chat["taskId"] == form["taskId"] == before["taskId"]
    assert chat["revision"] == form["revision"] == 2
    assert search(chat) == search(form)
    for key, value in delta.items():
        assert chat["terms"].get(key) == value
    undo = prepare_task({"shoppingTask": chat}, "undo")
    assert undo["terms"] == before["terms"] and undo["revision"] == 3 and not undo["canUndo"]


def test_preview_and_one_question():
    initial = prepare_task({}, "到手价不超过300元")
    assert clarification(initial, []) == "到手价需要配送地区。"
    with pytest.raises(ValueError):
        search(initial)
    for action in ("skip", "preview"):
        preview = prepare_task({"shoppingTask": initial}, "", edit=panel(initial, action))
        assert preview["readOnly"] and not clarification(preview, [])
        assert search(preview)["price_max_major"] is None and search(preview)["ship_to"] is None
        answered = prepare_task({"shoppingTask": preview}, "日本")
        assert search(answered)["price_max_major"] == 300 and search(answered)["ship_to"] == "JP"
    cleared = prepare_task({"shoppingTask": initial}, "取消预算")
    assert not clarification(cleared, [])
    conflict = prepare_task({"shoppingTask": initial}, "size M or XL")
    assert len(conflict["questions"]) == 2
    assert clarification(conflict, []) == "到手价需要配送地区。"


def test_conflicts_and_memory():
    gift = prepare_task({}, "I am shopping for a friend")
    assert gift["readOnly"] and gift["forOthers"]
    assert prepare_task({"shoppingTask": gift}, "预算300")["readOnly"]
    assert "forOthers" not in prepare_task({"shoppingTask": gift}, "new task")
    task = prepare_task({}, "替朋友选背包", quote_defaults={"ship_to": "CN"})
    assert task["constraints"]["ship_to"] == dict(source="default", required=False, confirmed=False)
    assert task["readOnly"]
    task = prepare_task({"shoppingTask": task}, "", edit=panel(task, required_material_tags=["金属"]))
    assert "冲突" in clarification(task, ["金属"])
    assert prepare_task({"shoppingTask": task}, "继续")["readOnly"]
    task.update(candidates=["P1001"], references={"P1001": {"price": 1}})
    new = prepare_task({"shoppingTask": task}, "new task")
    assert not new["canUndo"] and not new["terms"] and not new["candidates"] and "references" not in new
    assert new["taskId"] != task["taskId"] and "forOthers" not in new


def test_bilingual_amount_followup():
    old = prepare_task({}, "subtotal USD 300")
    new = prepare_task({"shoppingTask": old}, "改到500")
    assert new["terms"] == budget(500, "subtotal", "USD")
    assert prepare_task({"shoppingTask": new}, "undo")["terms"] == old["terms"]


@pytest.mark.parametrize("delta", [dict(quantity=True), dict(quantity=0), dict(ship_to="XY"),
                                   dict(price_max_major=20), budget(-1), budget(float("inf")),
                                   dict(size="malformed"), dict(readOnly=False)])
def test_invalid_delta(delta):
    with pytest.raises(ValueError):
        panel(prepare_task({}, "预算300"), **delta)


async def test_atomic_version_and_replay(tmp_path):
    path = tmp_path / "session.db"
    journal = AGUIJournal(path)
    first, _ = await journal.reserve(body(query="预算300"), "b1", "owner", prepare_task=prepare_task)
    old = first["input"]["state"]["shoppingTask"]
    await journal.end_owned("r1", "owner")
    journal = AGUIJournal(path)

    def request(run):
        req = body(run, query="预算改成500")
        req["forwardedProps"]["requirementEdit"] = panel(old, **budget(500)).model_dump(exclude_none=True)
        return journal.reserve(req, "b1", "owner", prepare_task=prepare_task)

    attempts = await asyncio.gather(request("r2"), request("r3"), return_exceptions=True)
    (run, created), = [a for a in attempts if isinstance(a, tuple)]
    conflict, = [a for a in attempts if isinstance(a, RequirementConflict)]
    assert created and conflict.task["revision"] == 2 and conflict.task["terms"]["price_max_major"] == 500
    run_id = run["input"]["runId"]
    assert not (await request(run_id))[1]
    await journal.end_owned(run_id, "owner")
    with pytest.raises(RequirementConflict):
        await request("late")
    with pytest.raises(JournalForbidden):
        await journal.reserve(body("cross", buyer="b2"), "b2", "other", prepare_task=prepare_task)
    with pytest.raises(JournalConflict):
        await journal.reserve(body(run_id), "b1", "owner", prepare_task=prepare_task)


def test_default_off(monkeypatch):
    monkeypatch.delenv("GLOBEX_REQUIREMENT_EDITOR")
    assert "revision" not in prepare_task({}, "单价不超过300元")


async def test_undo_and_preview_do_not_authorize_old_evidence():
    from unittest.mock import AsyncMock
    from app.application.tools.order_tools import _verified_order_items
    from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot

    initial = prepare_task({}, "黑色连帽卫衣 M 码")
    changed = prepare_task({"shoppingTask": initial}, "白色")
    restored = prepare_task({"shoppingTask": changed}, "撤销")
    task = prepare_task({"shoppingTask": restored}, "继续")
    assert task["terms"] == initial["terms"] and task["evidenceRevision"] == restored["revision"]
    store = AsyncMock()
    data = {"hits": [{"product_id": "P1001", "product_type": "连帽卫衣", "skus": [{"sku_id": "P1001-S1"}],
                      "pricing": {"sku_id": "P1001-S1"}}], "taskId": task["taskId"], "evidenceRevision": 1}
    store.find_product.return_value = {"data": data}
    token = ShoppingContext.set(ShoppingContextSnapshot("s", "b", "zh-CN", "CNY", shopping_task=task))
    try:
        items = [{"product_id": "P1001", "sku_id": "P1001-S1"}]
        with pytest.raises(ValueError, match="重新核价"):
            await _verified_order_items(store, "b", "s", items)
        data.update(evidenceRevision=task["evidenceRevision"], preview=True)
        with pytest.raises(ValueError, match="重新核价"):
            await _verified_order_items(store, "b", "s", items)
        data.update(preview=False)
        assert (await _verified_order_items(store, "b", "s", items))[0]
    finally:
        ShoppingContext.reset(token)


@pytest.mark.parametrize("query", ["旅行背包 20 L", "充电线 2 M", "model M 背包", "2 m cable", "背包 20L"])
def test_non_apparel_units(query):
    assert "size" not in (prepare_task({}, query) or {}).get("terms", {})


async def test_http_editor_roundtrip_and_rollback(tmp_path, monkeypatch):
    import httpx
    from app.application.agent_runtime import AGUIRuntime
    from tests.test_ag_ui_journal import ControlledOrchestrator, application

    runtime = AGUIRuntime(AGUIJournal(tmp_path / "runs.db"), ControlledOrchestrator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(application(runtime)), base_url="http://test") as client:
        async def submit(run, edit=None, buyer="b1"):
            request = body(run, buyer=buyer, query="预算300")
            if edit:
                request["forwardedProps"]["requirementEdit"] = edit.model_dump(exclude_unset=True)
            return await client.post("/commerce/ag-ui/run", json=request)

        async def latest():
            response = await client.get("/commerce/ag-ui/sessions/s1?buyer_id=b1")
            return response.json()["state"]["shoppingTask"]

        assert (await submit("first")).status_code == 200
        initial = await latest()
        change = panel(initial, **budget(500))
        assert (await submit("edit", change)).status_code == 200
        saved = await latest()
        assert saved["terms"]["price_max_major"] == 500
        conflict = await submit("late", panel(initial, "check"))
        assert conflict.status_code == 409 and conflict.json()["detail"]["shoppingTask"] == saved
        denied = await submit("other", change, buyer="b2")
        assert denied.status_code == 403 and saved["taskId"] not in denied.text
        assert (await submit("restore", panel(saved, "undo"))).status_code == 200
        restored = await latest()
        assert restored["terms"] == initial["terms"] and restored["revision"] == 3
        monkeypatch.delenv("GLOBEX_REQUIREMENT_EDITOR")
        assert (await submit("disabled", panel(restored, **budget(600)))).status_code == 409
        assert (await submit("legacy")).status_code == 200
        assert "taskId" not in await latest()
    await runtime.shutdown()


async def test_material_preference_projection(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.application.agent_runtime import AGUIRuntime
    from app.domain.buyer.preference import BuyerPreference
    from tests.test_ag_ui import make_orchestrator
    from tests.test_shopping_task import turn

    orch, agent, _ = make_orchestrator()
    prefs = [BuyerPreference(buyer_id="b1", kind="dislike", statement="不要塑料材质")]
    orch._preference_store = SimpleNamespace(list_by_buyer=AsyncMock(return_value=prefs))
    runtime = AGUIRuntime(AGUIJournal(tmp_path / "journal.db"), orch)
    await runtime.startup()
    try:
        state = await turn(runtime, "a", "比较旅行三件套，这次只要塑料")
        task = state["shoppingTask"]
        assert not agent.calls and task["stage"] == "clarify"
        assert task["constraints"]["preference_material"] == dict(source="preference", required=True, confirmed=False)
        assert not task["constraints"]["required_material_tags"]["confirmed"]
        assert prefs[0].statement not in str(task)
    finally:
        await runtime.shutdown()
