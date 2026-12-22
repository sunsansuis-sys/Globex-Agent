"""本机业务诊断，不向模型或交易工具发送数据。"""
import asyncio
import json
import pytest

from app.application.business_rsi import dashboard, drain, queue_semantic_upgrade, review, watch
from app.application.rsi_semantic import inspect_run, explain
from app.application.shopping_traces import page
from app.infrastructure.ag_ui_journal import AGUIJournal
from tests.test_business_rsi import terminal


def clarification(field="product_id"):
    return dict(shoppingTask=dict(stage="clarify", questions={field:"待确认"}), searchCompleted=False)


def inspect(query, state, answer="", calls=0):
    return inspect_run(dict(status="completed", run_id="new",
        input_json=json.dumps(dict(messages=[dict(content=query)])),
        projection_json=json.dumps(dict(state=state, messages=[
            dict(role="assistant",runId="old",content="请提供商品编号"),
            dict(role="assistant",runId="new",content=answer)]))), calls)


def test_quoted_title_and_dual_id_are_independently_located():
    observed = inspect("核实「样品」 product_id=P4951，sku_id=P4951-S2 当前库存和到手价", clarification())
    assert observed["requested"] == ["stock","landed"]
    assert observed["issue"] == "redundant_field"
    result = explain(observed)
    assert len(result["causes"]) == len(result["suggestions"]) == 2
    assert all(p["passed"] for p in result["probes"])
    assert any("引号" in c for c in result["causes"])
    assert any("规格归属" in c for c in result["suggestions"])
    assert "P4951" not in json.dumps(result)
    assert not inspect("核实 P4951 和 P4951-S2 的库存", clarification(), calls=1)
    plain = explain(inspect("核对 P7123 和 P7123-S8 的单价", clarification()))
    assert len(plain["causes"]) == 1 and "引号" not in str(plain["causes"] + plain["suggestions"])
    quote_only = explain(inspect("核对「示意」P7123 的库存", clarification()))
    assert len(quote_only["causes"]) == 1 and "引号" in str(quote_only)


@pytest.mark.parametrize("text,field", [
    ("送到中国，需要多久", "ship_to"), ("数量为3件，请查询总价", "quantity"),
    ("查 P4000-S8 库存", "sku_id"), ("只核对 P5000", "product_id"),
])
def test_first_redundant_question(text, field):
    assert inspect(text, clarification(field))["fields"] == [field]


@pytest.mark.parametrize("text,field", [
    ("查询 P4000-S1，寄到哪里还没定", "ship_to"),
    ("P4000-S1 或 P4000-S2", "product_id"),
    ("P4000 和 P5500-S1", "product_id"),
    ("如果是 P4000-S1 怎么办", "product_id"),
    ("请问有货吗", "product_id"), ("我想买3件左右", "quantity"),
    ("请查 P4000 库存","sku_id"), ("产地中国","ship_to"),
])
def test_necessary_questions(text, field):
    assert inspect(text, clarification(field)) is None


def test_semantics_use_answer_and_structured_evidence():
    query = "核实 P4200-S2 的库存和到手价"
    card = dict(product_id="P4200", default_sku_id="P4200-S2",
                skus=[dict(sku_id="P4200-S2",stock=4)],
                pricing=dict(sku_id="P4200-S2",landed_total_major=91.5,currency="CNY"))
    state = dict(searchCompleted=True, products=[card])
    assert not inspect(query, state, "库存 4 件，到手价 91.50 元。", 1)
    assert not inspect(query, state, "", 1)
    assert not inspect(query, {"toolApprovals":[{}]}, "请提供商品编号")
    assert not inspect(query, dict(confirmations=[{"status":"pending"}]), "请提供商品编号")
    assert inspect(query, {}, "请补充商品编号")["issue"] == "redundant_field"
    assert inspect(query, {}, "商品好看")["issue"] == "lookup_skipped"
    assert inspect(query, state, "库存 4 件", 1)["issue"] == "answer_gap"
    error = inspect(query, state, "库存 20 件，到手价 91.50 元。", 1)
    assert error["issue"] == "answer_conflict" and error["fields"] == ["stock"]
    assert inspect(query, state, "库存 4 件，到手价 93 元", 1)["fields"] == ["landed"]
    card["default_sku_id"] = "P4200-S1"
    assert inspect(query, state, "库存 4 件", 1)["issue"] == "wrong_target"


async def test_automatic_upgrade_respects_prior_reviews_and_privacy(tmp_path):
    j=AGUIJournal(tmp_path/"business.db")
    j.business_enabled=True
    await terminal(j,"older",{"searchCompleted":True,"products":[]})
    await drain(j)
    item=(await dashboard(j,None))["items"][0]
    await review(j,"operator",item["id"],0,"investigate","c"*64)
    await terminal(j,"case",clarification(),query="核对「私有标题」P5209、P5209-S3 的到手价和库存")
    async with j._db(True) as db:
        await db.execute("UPDATE business_runs SET dirty=0 WHERE run_id='case'")
    assert await queue_semantic_upgrade(j)==1
    assert await queue_semantic_upgrade(j)==0
    await asyncio.gather(drain(j),drain(j))
    data=await dashboard(j,"b1")
    assert data["stats"]["cases"]==2 and not data["stats"]["pending"]
    assert next(x for x in data["items"] if x["id"]==item["id"])["review"]=="investigate"
    finding=next(x for x in data["items"] if x.get("analysis"))
    assert finding["sample"] and finding["job"]=="done" and len(finding["analysis"]["causes"])==2
    assert not (await dashboard(j,"b2"))["items"]
    assert (await page(j,0,"all"))["items"][0]["case"]==finding["id"]
    async with j._db() as db:
        for table in ("learning_jobs","training_samples"):
            payloads=await db.execute_fetchall(f"select payload_json from {table}")
            assert len(payloads)==2
            for row in payloads:
                assert "私有标题" not in row[0] and "P5209" not in row[0]
        assert not await db.execute_fetchall("select * from training_samples where learning_allowed=1")
        assert not await db.execute_fetchall("select * from strategy_candidates")
    await drain(j)
    assert (await dashboard(j,None))["stats"]["cases"]==2


async def test_worker_discovers_first_case_without_vote(tmp_path):
    j=AGUIJournal(tmp_path/"journal.db")
    j.business_enabled=True
    await terminal(j,"one",clarification(),query="核对 P8010 和 P8010-S8 的库存")
    runner=asyncio.create_task(watch(j))
    try:
        async with asyncio.timeout(8):
            while not any(x["sample"] for x in (await dashboard(j,None))["items"]):
                await asyncio.sleep(.05)
        case=(await dashboard(j,None))["items"][0]
        assert not case["vote"] and case["issue"]=="redundant_field"
    finally:
        runner.cancel()
        await asyncio.gather(runner,return_exceptions=True)


def test_numeric_explanation_requires_unique_evidence():
    query = "查 P4123-S1 到手价"
    pricing = dict(sku_id="P4123-S1", currency="CNY", landed_total_major=280, freight_major=21, tariff_major=8)
    state = dict(searchCompleted=True, products=[dict(product_id="P4123", pricing=pricing)])
    for amount, fee in [(259,"运费"), (272,"关税")]:
        report = explain(inspect(query, state, f"到手价 {amount} 元", 1))
        assert fee in report["causes"][-1] and fee in report["tests"][0]
    assert not inspect(query, state, "到手价 230 美元", 1)
    pricing["tariff_major"] = 21
    assert not inspect(query, state, "到手价 259 元", 1)["omissions"]


async def test_empty_catalog_web_result_and_failed_search_are_distinct(tmp_path):
    j=AGUIJournal(tmp_path/"journal.db")
    j.business_enabled=True
    for status in ("completed", "error"):
        await terminal(j,status,dict(searchCompleted=True,products=[],
            progress=[dict(id=status+":progress:shopping_web", status=status)]),query="浏览服装")
    await drain(j)
    report=await dashboard(j,None)
    assert len(report["items"]) == 1 and report["items"][0]["issue"] == "empty"
