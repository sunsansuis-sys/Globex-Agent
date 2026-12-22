"""对同一批模拟检索计划执行两份 Skill 的标准增补条款。禁止推断自由文本的模型效果。"""
from dataclasses import asdict
from pathlib import Path

from app.application.rsi_practice import CASES, verify_result
from app.domain.learning import digest
from app.domain.skill_optimization import RULES
from scripts import rsi_walkthrough as demo

# 单独标注模拟任务事实，执行器不读取评分器的期望参数。只支持有明确语义的两类增补。
# 库存题的两个标记分别表示需要当前数据、已有本轮有效结果。
FACTS = {
    "stock": ({"current": True, "valid": False}, {"current": False, "valid": True}),
    "keyboard": ({"current": True, "valid": False}, {"current": False, "valid": True}),
    "budget": ({"limit": 3500}, {"limit": 500}),
    "camp": ({"limit": 300}, {"limit": 450}),
    "coffee": ({"limit": 150}, {"limit": 156}),
}


def rules_for(document):
    sections = document["body"].split("\n\n")
    return {key for key, (title, action, exception) in RULES.items()
            if f"【{title}】{action}\n例外处理　{exception}" in sections}


def apply_rules(key, initial, facts, rules):
    # 两臂共用同一执行器。未识别到结构化条款时保留输入动作，不能据此推断模型会犯错。
    if key not in rules:
        return initial
    if key == "missing_search":
        return facts["current"] and not facts["valid"]
    if key == "price_max_major":
        return facts["limit"]
    raise ValueError("未支持的模拟条款")


async def execute_plan(search, case, initial, facts, latest, rules):
    value = apply_rules(case["key"], initial, facts, rules)
    result = await demo.execute(search, case, value)
    passed = verify_result(case, result, latest)
    if value != latest:
        reason = ("重复查询" if value else "漏查") if case["key"] == "missing_search" else "沿用旧条件"
    else:
        reason = "符合预期" if passed else "返回结果未通过核验"
    return dict(passed=passed, reason=reason, adjusted=value != initial,
                args=demo.args_for(case, value), **snapshot_result(result))


def snapshot_result(result):
    return dict(calls=len(result["calls"]), items=[
        dict(id=p["product_id"], title=p["title"], sku=p["pricing"]["sku_id"],
             amount=p["pricing"]["subtotal_major"], currency=p["pricing"]["currency"])
        for p in result["products"]])


async def compare(documents, checks):
    arms = {arm: rules_for(doc) for arm, doc in documents.items()}
    added = arms["candidate"] - arms["baseline"]
    cases = [CASES[key] for key in FACTS if CASES[key]["key"] in added]
    if not cases or not added <= set(checks):
        raise ValueError("缺少适用的标准检索任务")
    catalog = demo.with_extension(Path(__file__).resolve().parents[2] / demo.CATALOG)
    catalog_hash = digest([asdict(product) for product in catalog])
    search = demo.CatalogSearchUseCase(demo.InMemoryProductRepository(catalog))
    rows = []
    for case in cases:
        # 正常输入检验是否误改，故障输入复现漏查或旧条件，边界输入检查反向变更。
        main, boundary = FACTS[case["id"]]
        for kind, initial, latest, facts in [
            ("故障注入", case["old"], case["new"], main),
            ("正常输入", case["new"], case["new"], main),
            ("边界变更", case["new"], case["reverse"], boundary),
        ]:
            row = dict(title=case["title"], kind=kind, key=case["key"],
                       task=case["counter"] if kind == "边界变更" else " ".join(case["lines"]),
                       facts=facts, initial=demo.args_for(case, initial), expected=demo.args_for(case, latest))
            for arm, rules in arms.items():
                row[arm] = await execute_plan(search, case, initial, facts, latest, rules)
            rows.append(row)
    return dict(mode="offline_rules_v1", catalog=catalog_hash, suite=digest([(c, FACTS[c["id"]]) for c in cases]),
                versions={k: doc["version"] for k, doc in documents.items()},
                uncovered=sorted(added - {case["key"] for case in cases}), rows=rows)
