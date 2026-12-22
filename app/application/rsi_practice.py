"""按管理主体保存的离线实训。输入限固定场景，无正式评审、发布或流量入口。"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory

from app.application.skill_optimizer import check_lifecycle, distill
from app.domain.learning import digest
from app.domain.skill_optimization import RULES
from scripts import critic
from scripts import rsi_walkthrough as demo

EXTRA_CASES = json.loads((Path(__file__).resolve().parents[2]/"configs/rsi-practice.json").read_bytes())
CASES = {case["id"]: case for case in [*demo.CASES, *EXTRA_CASES]}


def verify_result(case, result, value):
    """核对调用及实际返回的报价，允许明确标注的无匹配对照。"""
    if case["id"] == "coffee" and value == 150:
        return not result["products"] and not demo.check_calls(
            {"expected": demo.args_for(case, value)}, result["calls"])
    if not demo.verify_result(case, result, value):
        return False
    args = demo.args_for(case, value)
    for card in result["products"]:
        q = card["pricing"]
        if args.get("product_id") and card["product_id"] != args["product_id"]:
            return False
        if args.get("sku_id") and (q["sku_id"] != args["sku_id"] or card["eligible_sku_ids"] != [args["sku_id"]]):
            return False
        if q["ship_to"] != args["ship_to"] or q["ship_to"] not in card["ships_to"]:
            return False
        if q["currency"] != args.get("target_currency", "CNY") or card["currency"] != q["currency"]:
            return False
        if args.get("price_scope") == "subtotal" and (
            q["price_scope"] != "subtotal" or q["quantity"] != args["quantity"]
            or q["subtotal_major"] > args["price_max_major"]
        ):
            return False
    return True
NEXT = {"trace": "diagnose", "diagnose": "draft", "draft": "retest"}


class Conflict(Exception):
    pass


def require(ok, message="步骤已变化，请重新加载进度。"):
    if not ok:
        raise Conflict(message)


def latest(db, owner, scenario):
    row = db.execute("SELECT body FROM attempts WHERE owner=? AND scenario=? "
                     "ORDER BY revision DESC LIMIT 1", (owner, scenario)).fetchone()
    return json.loads(row[0]) if row else {"revision": 0, "stage": "ready"}


def project(state, case):
    result = {k: v for k, v in state.items() if not k.startswith("_")}
    result.update(title=case["title"], lines=case["lines"], simulated=True, published=False)
    return result


def snapshot(result):
    return dict(calls=len(result["calls"]), ms=result["ms"], items=[
        dict(id=p["product_id"], title=p["title"], price=p["price_major"], currency=p["currency"],
             quantity=p["pricing"]["quantity"], subtotal=p["pricing"]["subtotal_major"],
             spec=p["pricing"]["spec"], destination=p["pricing"]["ship_to"],
             freight=p["pricing"]["freight_major"],
             stock=[dict(spec=s["spec"], count=s["stock"]) for s in p["skus"]])
        for p in result["products"]])


def engine():
    return demo.CatalogSearchUseCase(demo.InMemoryProductRepository(demo.with_extension(demo.CATALOG)))


async def step(c, state, action, candidate, folder):
    if action == "start":
        bad = await demo.execute(engine(), c, c["old"])
        require(not verify_result(c, bad, c["new"]), "本次未复现原故障。")
        journal = demo.AGUIJournal(folder/"practice.db")
        journal.business_enabled = True
        fault = await demo.log_turn(journal, c, "fault", bad)
        require(fault.get("case"), "未捕获业务失败记录。")
        return dict(stage="trace", run=secrets.token_hex(12), trace=fault, before=snapshot(bad),
                    _case=digest(c), _bad=bad, attempts=0)

    stage = state["stage"]
    require(state.get("_case") == digest(c), "场景已更新，请重新运行。")
    if action in {"diagnose", "draft"}:
        require(NEXT.get(stage) == action)
        if action == "diagnose":
            good = await demo.execute(engine(), c, c["new"])
            require(verify_result(c, good, c["new"]), "正确对照未通过，请检查模拟目录。")
            state["_good"] = good
        pair, report = folder/"pair", folder/"critic"
        demo.paired(pair, c, state["_good"], state["_bad"])
        await critic.generate(pair, report)
        proposals = json.loads((report/"proposals.json").read_bytes())
        require(len(proposals) == 1 and proposals[0]["checks"] == [c["key"]], "诊断证据不足。")
        evidence = digest(proposals)
        if action == "diagnose":
            state.update(stage=action, diagnosis=dict(rule=RULES[c["key"]][0], risk=c["risk"],
                         old=c["old"], latest=c["new"], key=c["key"], evidence=evidence,
                         control=snapshot(state["_good"])))
        else:
            require(state["diagnosis"]["evidence"] == evidence, "诊断结果已变化，请重新运行。")
            stats, docs = await distill(report, pair)
            require(stats["status"] == "draft" and list(stats["matches"]) == [c["key"]], "未提炼出对应规则。")
            state.update(stage=action, skill=docs["candidate"], candidate=digest(docs["candidate"]),
                         _docs=docs, boundary=c["counter"])
        return state

    require(stage in {"draft", "retest"} and candidate == state.get("candidate") == digest(state["skill"]))
    require(state["skill"] == state["_docs"]["candidate"])
    if action in {"retest", "repeat_fault"}:
        require(stage == "draft")
        lifecycle = check_lifecycle(state["_docs"])
        title, instruction, _ = RULES[c["key"]]
        require("【"+title+"】"+instruction in state["skill"]["body"], "草稿检查项与诊断不符。")
        search = engine()
        actual = await demo.execute(search, c, c["new"] if action == "retest" else c["old"])
        reverse = await demo.execute(search, c, c["reverse"])
        main_ok = verify_result(c, actual, c["new"]) and actual["products"] == state["_good"]["products"]
        reverse_ok = verify_result(c, reverse, c["reverse"])
        passed = main_ok and reverse_ok and all(lifecycle.values())
        state.update(stage="retest" if passed else "draft", attempts=state["attempts"]+1,
                     test=dict(candidate=candidate, passed=passed, main=main_ok, reverse=reverse_ok,
                               result=snapshot(actual), boundary=snapshot(reverse), lifecycle=lifecycle))
    else:
        require(stage == "retest" and state["test"]["passed"] and state["test"]["candidate"] == candidate)
        require(action in {"approve", "return_coverage", "return_quality"})
        state.update(stage="review", review=dict(action=action, candidate=candidate, proof=digest(state["test"])))
    return state


def run(data, actor, scenario, action=None, revision=None, candidate=None):
    """昂贵回放在独立线程完成。提交时再次核验版本，避免双击、跨页旧操作覆盖。"""
    owner, case = digest(actor), CASES[scenario]
    path = Path(data)/"rsi_practice.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS attempts(owner TEXT, scenario TEXT, revision INTEGER, "
                   "body TEXT NOT NULL, PRIMARY KEY(owner, scenario, revision))")
        state = latest(db, owner, scenario)
        if action is None:
            return project(state, case)
        require(state["revision"] == revision)
        with TemporaryDirectory() as temp:
            state = asyncio.run(step(case, state, action, candidate, Path(temp)))
        state.update(revision=revision+1, updated=datetime.now(timezone.utc).isoformat())
        db.execute("BEGIN IMMEDIATE")
        require(latest(db, owner, scenario)["revision"] == revision)
        db.execute("INSERT INTO attempts VALUES(?,?,?,?)",
                   (owner, scenario, revision+1, json.dumps(state, ensure_ascii=False, allow_nan=False)))
        return project(state, case)
