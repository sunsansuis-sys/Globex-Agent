"""运行 python -m scripts.verify_six_flow。使用测试模型、合成目录和临时会话。"""
import asyncio
import json
import os
import secrets
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from app.application.agent_runtime import AGUIRuntime
from app.application.tools.product_search_tool import build_product_search_tool
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.money import Money
from app.domain.catalog.sku import Sku
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.bundle_store import BundleStore
from app.infrastructure.eventbus import observe_run_events
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.catalog_extension import with_extension
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.persistence.json_file_stores import JsonFileSessionStore
from app.infrastructure.supply.simulated_reviews import HOODIE
from app.presentation.ag_ui import register_ag_ui_routes
from app.presentation.bundle import register_bundle_routes
from app.presentation.comparison import register_comparison_routes
from app.presentation.read_supply import register_supply_routes
from app.presentation.review_risk import register_review_risk_routes
from tests.test_ag_ui import make_orchestrator
from tests.test_ag_ui_journal import body

FLAGS = dict.fromkeys(("GLOBEX_BUNDLE_PLANNER", "GLOBEX_COMPARISON_DECISION", "GLOBEX_REVIEW_RISK",
                       "GLOBEX_REQUIREMENT_EDITOR", "GLOBEX_RECOMMENDATION_EVIDENCE"), "1")
FLAGS["GLOBEX_SUPPLY_READ_MODE"] = "simulation"
PRICES = {"P820010": 15900, "P910011": 17900, "P910012": 21900}
SESSION = "/commerce/ag-ui/sessions/s1"


def catalog():
    base = next(p for p in with_extension("configs/demo-goods.jsonl") if p.product_id == HOODIE.product_id)
    products = [replace(base, ships_to=["CN", "JP"])]
    for pid, price in list(PRICES.items())[1:]:
        products.append(replace(base, product_id=pid, model_spec=pid, ships_to=["CN", "JP"],
                                title="模拟 连帽卫衣 灰色 M码 " + pid, external_product_id=pid,
                                canonical_product_id=pid, skus=[Sku(pid+"-S1", base.skus[0].spec,
                                                                   Money.of(price, "CNY"), 8)]))
    return InMemoryProductRepository(products)


async def flow(client, policy):
    async def request(path, data=None, *, method=None, buyer="b1", expected=200):
        endpoint = path if path.startswith("/") else "/commerce/catalog/" + path
        params = {} if path.endswith("/run") else {"buyer_id": buyer}
        if path == "bundle":
            params.update(task_id="s1")
        response = await client.request(method or ("GET" if data is None else "POST"), endpoint, params=params,
                                        json=data, headers={"Authorization": "Bearer " + policy.issue(buyer)})
        print(response.request.method, path, buyer, response.status_code)
        assert response.status_code == expected
        if path.endswith("/run") and expected == 200:
            return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
        return response.json()

    async def turn(index, budget, region, previous=None):
        data = body(str(index), query="灰色连帽卫衣 M 码，单价不超过300元，买两件，送到中国" if not previous else "修改条件")
        if previous:
            data["forwardedProps"]["requirementEdit"] = dict(taskId=previous["taskId"], revision=index-1,
                action="set", changes=(dict(price_max_major=budget, price_scope="unit", target_currency="CNY")
                                       if index == 2 else dict(ship_to=region)))
        events = await request("/commerce/ag-ui/run", data)
        kinds = [e["type"] for e in events]
        print(kinds)
        assert kinds[0] == "RUN_STARTED" and kinds[-1] == "RUN_FINISHED"
        if index == 2:
            # 面板预算编辑直接重查目录，仅发布业务事件，不伪造模型调用。
            assert "TOOL_CALL_START" not in kinds
        else:
            assert kinds.index("TOOL_CALL_START") < kinds.index("TOOL_CALL_END") < kinds.index("TOOL_CALL_RESULT")
        state = (await request(SESSION))["state"]
        snapshot = [e["snapshot"] for e in events if e["type"] == "STATE_SNAPSHOT"][-1]
        assert state["products"] == snapshot["products"] and state["searchCompleted"]
        task = state["shoppingTask"]
        terms = task["terms"]
        cards = state["products"]
        print(index, terms, [c["product_id"] for c in cards])
        assert task["revision"] == index and (not previous or previous["taskId"] == task["taskId"])
        assert (terms["size"], terms["price_max_major"], terms["ship_to"], terms["quantity"]) == ("M", budget, region, 2)
        assert {c["product_id"] for c in cards} == {p for p, price in PRICES.items() if price <= budget*100}
        for card in cards:
            rec = card["recommendation"]
            print(card["product_id"], rec["eligibility"], rec["task_revision"], rec["rank_version"])
            assert rec["eligibility"] == "eligible" and rec["matched"] and rec["rank_version"]
            assert rec["task_revision"] == index and rec["offer_id"] == card["pricing"]["quote_id"]
        return task, {c["product_id"]: dict(product_id=c["product_id"], sku_id=c["default_sku_id"]) for c in cards}

    initial, _ = await turn(1, 300, "CN")
    changed, items = await turn(2, 200, "CN", initial)
    versions = set()
    unexpected = []
    for region in ("CN", "JP"):
        if region == "JP":
            changed, items = await turn(3, 200, region, changed)
        current = changed["terms"]
        terms = dict(quantity=current["quantity"], currency=current["target_currency"], ship_to=current["ship_to"])
        for pid, item in items.items():
            quote = (await request("supply/verify", dict(**terms, **item)))["quote"]
            print(region, pid, quote["known_minor"], quote["verification"])
            assert quote["known_minor"] == 2*PRICES[pid] and quote["ship_to"] == region
            assert quote["sku_id"] == item["sku_id"] and quote["quantity"] == 2
            assert quote["total_minor"] is None and quote["verification"] == "unverified"
        comparison = dict(items=list(items.values()), same_model=False, **terms,
                          price_scope=current["price_scope"], budget_minor=int(current["price_max_major"]*100),
                          size=current["size"], color=current["color"])
        compare = await request("compare", comparison)
        print(compare["status"], compare["comparable"], compare["reasons"])
        assert compare["status"] == "ok" and not compare["comparable"] and compare["reasons"]
        assert not compare["winner_ids"] and not compare["delta"]
        assert len(compare["quote_versions"]) == len(compare["rows"]) == 2
        versions.add(compare["conditions_version"])
        expected = {"参考或模拟报价未核实", "运费或税费待核实"}
        assert expected.issubset(compare["reasons"])
        unexpected.extend(set(compare["reasons"]) - expected)
        # 目录估价与模拟供给分开判定，同地区两件续重后运费分别为 40 / 72 元。
        with patch.dict(os.environ, GLOBEX_SUPPLY_READ_MODE="off"):
            priced = await request("compare", comparison)
        amounts = {r["product_id"]: r["total_minor"] for r in priced["rows"]}
        print("catalog", region, amounts, priced["winner_ids"], priced["delta"], priced["reasons"])
        assert priced["comparable"] and all(r["source"] == "catalog" for r in priced["rows"])
        assert priced["winner_ids"] == [HOODIE.product_id]
        freight = 4000 if region == "CN" else 7200
        assert amounts == {pid: PRICES[pid]*2 + freight for pid in items}
        pair, = priced["delta"]
        assert (pair["from_id"], pair["to_id"], pair["amount_minor"]) == (HOODIE.product_id, "P910011", 4000)
    assert len(versions) == 2

    rows = [dict(item_id=str(i), purpose="日用", quantity=1, candidates=[dict(items[pid], action="keep")])
            for i, pid in enumerate(sorted(items))]
    plan = dict(ship_to="JP", currency="CNY", budget_minor=40000, items=rows)
    for revision, amount in enumerate([33800, 31800]):
        if revision:
            rows[1]["candidates"] = [dict(items[HOODIE.product_id], action="keep")]
        saved = await request("bundle", dict(revision=revision, plan=plan), method="PUT")
        restored = await request("bundle")
        assert restored["plan"] == saved["plan"] and restored["revision"] == revision+1
        result = restored["result"]
        assert all("keep" in row["reasons"] for row in result["rows"])
        print(result["status"], result.get("subtotal_minor"), result.get("remaining_minor"))
        assert result["subtotal_minor"] == amount and result["remaining_minor"] is result["total_minor"] is None
        assert {r["item_id"]:r["sku_id"] for r in result["rows"]} == {
            r["item_id"]:r["candidates"][0]["sku_id"] for r in rows}
    stale = await request("bundle", dict(revision=1, plan=plan), method="PUT", expected=409)
    assert stale["revision"] == 2 and stale["plan"] == restored["plan"]
    summary = (await request("review-risk", vars(HOODIE)))["summary"]
    print(summary["source"], summary["sample_size"])
    assert summary["source"] == "simulation" and summary["sample_size"] == 4
    assert len(set(summary["evidence_refs"])) == 4 and summary["topics"]
    assert (await request("review-risk", dict(vars(HOODIE), product_version="old")))["summary"] is None
    await request(SESSION, buyer="b2", expected=403)
    await request("bundle", buyer="b2", expected=403)
    await request("bundle", dict(revision=2, plan=plan), method="PUT", buyer="b2", expected=403)
    assert (await request("bundle"))["revision"] == 2
    return unexpected


async def main(root):
    print("ASGI synthetic / ScriptedAgent / simulation", sha256(Path(__file__).read_bytes()).hexdigest())
    api = FastAPI()
    api.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    api.state.session_store = JsonFileSessionStore(root)
    repo = catalog()
    orchestrator, agent, _ = make_orchestrator(query="连帽卫衣")
    agent.usecase = CatalogSearchUseCase(repo)
    orchestrator._budget_search = build_product_search_tool(agent.usecase, orchestrator._bus)
    runtime = AGUIRuntime(AGUIJournal(root/"runs.db"), orchestrator)
    register_ag_ui_routes(api, lambda: orchestrator, get_runtime=lambda: runtime)
    for register in (register_supply_routes, register_comparison_routes, register_review_risk_routes):
        register(api, lambda: repo)
    register_bundle_routes(api, lambda: repo, lambda: BundleStore(root/"plans.db"))
    events = []
    await runtime.startup()
    try:
        with observe_run_events(lambda e: events.append((e.type, e.payload.get("tool") if e.type=="tool.invoke" else None))):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local") as client:
                unexpected = await flow(client, api.state.identity_policy)
        print(events)
        assert agent.calls == 2
        assert [tool for kind, tool in events if kind=="tool.invoke"] == ["product_search_tool"]*3
        assert {kind for kind, _ in events} == {
            "token.delta", "tool.invoke", "tool.result", "final.result", "usage.summary"}
        assert not unexpected, unexpected
    finally:
        await runtime.shutdown()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请开启断言")
    with TemporaryDirectory() as temp, patch.dict(os.environ, FLAGS):
        asyncio.run(main(Path(temp)))
    print("PASS")

