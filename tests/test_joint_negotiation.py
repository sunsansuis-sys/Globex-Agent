"""联合反馈不应在参照、报价或规格证据不足时部分提交。"""
import pytest
import numpy as np
from app.application.dialog_negotiation import capacity, combine
from app.application.semantic_negotiation import EXAMPLES, SemanticNegotiation, action_label
from app.application.shopping_task import prepare_task
from app.application.tools.order_tools import _check_task_evidence
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from tests.test_dialog_negotiation import current
from tests.test_semantic_negotiation import fake
from tests.test_shopping_task import AGUIJournal, AGUIRuntime, make_orchestrator, turn


async def test_joint_through_runtime(tmp_path):
    orch, agent, _ = make_orchestrator()
    agent.query = "背包"
    runtime = AGUIRuntime(AGUIJournal(tmp_path/"joint.db"), orch)
    await runtime.startup()
    try:
        initial = await turn(runtime, "a", "比较背包，单价不超过500元")
        ids = {p["product_id"] for p in initial["products"]}
        state = await turn(runtime, "b", "这几款都不太喜欢，换个品牌，价格再低一点，但容量不能减少")
        task = state["shoppingTask"]
        assert task["pendingFeedback"] == "batch+brand+cheaper+minimum"
        assert not task.get("feedback") and task["terms"]["price_max_major"] == 500
        state = await turn(runtime, "c", "第一款")
        task = state["shoppingTask"]
        assert task["pendingReference"] == "P1018" and not task.get("feedback")
        final = await turn(runtime, "d", "30L")
        task = final["shoppingTask"]
        assert task["readOnly"] and not task["questions"]
        assert task["terms"]["price_max_major"] == 218.99
        assert task["feedback"]["capacityFloor"] == 30000
        assert ids == task["feedback"]["rejected"].keys()
        assert final["products"]
        for p in final["products"]:
            assert p["product_id"] not in ids and p["brand"] != "DryPack"
            assert p["pricing"]["unit_major"] < 219 and capacity(p["pricing"]["spec"]) >= 30000
    finally:
        await runtime.shutdown()


@pytest.mark.parametrize("change", [{}, {"sku_id":"P1001-S2"}, {"product_id":"P1002"},
    {"verified_requirements":["毫升≥10000"]}, {"mapping":"conflict"}, {"source":"unknown"}])
def test_model_spec_evidence_binding(change):
    task = dict(terms={}, feedback={"capacityFloor":30000})
    token = ShoppingContext.set(ShoppingContextSnapshot("s","b","zh-CN","CNY",shopping_task=task))
    try:
        ids = dict(product_id="P1001", sku_id="P1001-S1")
        evidence = dict(**ids, source="catalog_snapshot", verified_requirements=["毫升≥30000"])
        card = dict(product_id="P1001",pricing=dict(**ids,spec="绿色",quote_id="verified"),evidence=evidence)
        evidence.update(change)
        if change:
            with pytest.raises(ValueError,match="协商条件"):
                _check_task_evidence(card,"P1001-S1",{})
        else:
            _check_task_evidence(card,"P1001-S1",{})
    finally:
        ShoppingContext.reset(token)


def test_conditions_are_atomic():
    result = prepare_task(current(), "换一批，换个品牌，价格低一点，容量不能减少，改寄日本")
    assert result["questions"] and not result.get("feedback")
    assert combine(["brand", "reject", "cheaper"]) == "brand+cheaper"
    assert not action_label("capacity+minimum")
    assert not action_label("reject+batch")
    assert not action_label("brand+pay")


async def test_multi_clause_never_drops_uncertain_intent():
    client = fake()
    model = await SemanticNegotiation.build(client)
    keys = list(EXAMPLES)
    vectors = np.eye(len(keys))
    for code in ("cheaper", "other"):
        client.embed_batch.side_effect = None
        client.embed_batch.return_value = [vectors[keys.index(k)] for k in ("brand",code)]
        result = await model.suggest("one clause; another clause")
        assert result == ("brand+cheaper" if code=="cheaper" else None)
    assert await model.suggest("I don't want cheaper ones") is None


@pytest.mark.parametrize("spec",["10L","蓝色","30L","45L"])
def test_minimum_capacity_order(spec):
    task = dict(terms={}, feedback={"capacityFloor":30000})
    token = ShoppingContext.set(ShoppingContextSnapshot("s","b","zh-CN","CNY",shopping_task=task))
    try:
        card = dict(product_id="P1001",pricing=dict(sku_id="P1001-S1",spec=spec))
        if spec in ("10L","蓝色"):
            with pytest.raises(ValueError,match="协商条件"):
                _check_task_evidence(card,"P1001-S1",{})
        else:
            _check_task_evidence(card,"P1001-S1",{})
    finally:
        ShoppingContext.reset(token)
