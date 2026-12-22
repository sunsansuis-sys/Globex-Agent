"""用真实主模型验证本地演示购物链路。python -m scripts.verify_six_live，不读取买家库。"""
import asyncio
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx


def record(**values):
    print(json.dumps(values, ensure_ascii=False), flush=True)


async def run(root):
    from app.infrastructure.settings import load_settings
    from app.infrastructure.accounts import Accounts
    from app.presentation.server import build_app
    from app.infrastructure.supply.simulated_reviews import HOODIE, SHIRT

    settings = load_settings()
    base = settings.llm_base_url.rstrip("/")
    assert settings.data_dir.resolve() == root.resolve() and settings.database_url.endswith("globex.db")
    assert base == "https://dashscope.aliyuncs.com/compatible-mode/v1" and settings.llm_model == "qwen3.8-flash"
    assert not settings.llm_fallback_model
    targets={base+"/chat/completions":settings.llm_model}
    if settings.gateway_ha_enabled:
        assert settings.gateway_backup_url=="https://api.openai.com/v1"
        assert settings.gateway_backup_model=="gpt-5.4-mini"
        targets[settings.gateway_backup_url+"/chat/completions"]=settings.gateway_backup_model
    record(model=settings.llm_model, gateway=hashlib.sha256(base.encode()).hexdigest(),
           source=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), direct=bool(settings.llm_direct_gateway_sha256))
    original = httpx.AsyncClient.send
    calls = []
    async def guard(client, request, *args, **kwargs):
        if request.url.host == "fixture" and isinstance(client._transport, httpx.ASGITransport):
            return await original(client, request, *args, **kwargs)
        target=targets.get(str(request.url))
        if not target or len(calls) >= 10:
            raise RuntimeError("目标不在本次验证范围")
        data=json.loads(request.content)
        assert data["model"] == target
        if target!=settings.llm_model:
            assert data.get("store") is False and calls
        calls.append(time.monotonic())
        record(call=len(calls),target=target,payload_bytes=len(request.content),connect=request.extensions.get("timeout",{}).get("connect"))
        try:
            response = await original(client, request, *args, **kwargs)
            record(model_http=response.status_code, elapsed_ms=round((time.monotonic()-calls[-1])*1000))
            return response
        except Exception as exc:
            record(model_failure=type(exc).__name__,elapsed_ms=round((time.monotonic()-calls[-1])*1000))
            raise

    password=secrets.token_urlsafe(24)
    Accounts(root/"accounts.db").create("fixture",password)
    app = build_app()
    with patch.object(httpx.AsyncClient, "send", guard):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture",
                                         headers={"X-Globex-Client":"shop"}) as c:
                login=await c.post("/commerce/account/login",json={"name":"fixture","password":password})
                record(login=login.status_code)
                assert login.status_code==200
                account=login.json()["account"]
                c.headers["Authorization"]="Bearer "+account["binding"]
                await shop(c, HOODIE, SHIRT,account["buyer"], calls)
                assert (await c.post("/commerce/account/logout",json={})).status_code==200
                assert (await c.get("/commerce/catalog/bundle",params={"buyer_id":account["buyer"],"task_id":"fixture-shopping"})).status_code==401
                record(logout=True,stale_access="blocked")
    assert calls
    record(passed=True, requests=len(calls))


async def shop(client, hoodie, shirt, buyer, calls):
    session="fixture-shopping"
    async def api(path, body=None, method=None):
        params={} if path.endswith("/run") else {"buyer_id":buyer}
        if path.endswith("/bundle"):
            params["task_id"]=session
        response=await client.request(method or ("GET" if body is None else "POST"),"/commerce/"+path,
                                      params=params,json=body)
        record(route=path, status=response.status_code)
        assert response.status_code == 200
        if path.endswith("/run"):
            return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
        return response.json()

    body=dict(threadId=session,runId="fixture-query",state={},tools=[],context=[],
              messages=[dict(id="u1",role="user",content="只查 P820010-S1 和 P820021-S2，寄到中国，各一件，人民币含运税分别多少钱？不要下单。")],
              forwardedProps=dict(buyerId=buyer,locale="zh-CN",currency="CNY",shipTo="CN"))
    events=await api("ag-ui/run",body)
    kinds=[e["type"] for e in events]
    record(events=kinds,tools=[e.get("toolCallName") for e in events if e["type"]=="TOOL_CALL_START"])
    assert kinds[-1]=="RUN_FINISHED" and "TOOL_CALL_RESULT" in kinds
    state=(await api("ag-ui/sessions/"+session))["state"]
    cards=state.get("products",[])
    task=state.get("shoppingTask") or {}
    record(products=[p["default_sku_id"] for p in cards],revision=task.get("revision"),
           confirmed=len(state.get("confirmations") or []),fallback=state.get("openaiFallback",False))
    assert not state.get("confirmations") and not state.get("toolApprovals")
    assert not state.get("openaiFallback") or "--ha" in sys.argv
    assert [p["default_sku_id"] for p in cards]==[hoodie.sku_id,shirt.sku_id]
    if "--edit" in sys.argv:
        assert task["revision"]==1
        body.update(runId="fixture-edit",messages=[dict(id="u2",role="user",content="预算上限 200，预算口径 单价，币种 CNY")])
        body["forwardedProps"]["requirementEdit"]=dict(taskId=task["taskId"],revision=task["revision"],
            action="set",changes=dict(price_max_major=200,price_scope="unit",target_currency="CNY"))
        before_edit = len(calls)
        edit=await api("ag-ui/run",body)
        record(edit_events=[e["type"] for e in edit if e["type"] in ("RUN_FINISHED","RUN_ERROR","TOOL_CALL_START","TOOL_CALL_RESULT")])
        assert edit[-1]["type"]=="RUN_FINISHED"
        changed=(await api("ag-ui/sessions/"+session))["state"]
        current=changed["shoppingTask"]
        cards=changed["products"]
        record(edit_revision=current["revision"],budget=current["terms"].get("price_max_major"),
               products=[p["default_sku_id"] for p in cards],fallback=changed.get("openaiFallback",False))
        record(edit_model_calls=len(calls)-before_edit, checked=current.get("checked"),
               search_completed=changed.get("searchCompleted"), stage=current.get("stage"))
        assert len(calls) == before_edit and current.get("checked") and changed.get("searchCompleted")
        assert current["taskId"]==task["taskId"] and current["revision"]==2
        assert current["terms"]["price_max_major"]==200
        assert [p["default_sku_id"] for p in cards]==[hoodie.sku_id,shirt.sku_id]
        assert all(p["recommendation"]["task_revision"]==2 for p in cards)
        assert not changed.get("confirmations") and not changed.get("toolApprovals")
    items=[]
    terms=dict(quantity=1,ship_to="CN",currency="CNY")
    for p,scope in zip(cards,(hoodie,shirt),strict=True):
        assert p["recommendation"]["offer_id"]==p["pricing"]["quote_id"]
        assert p["recommendation"]["eligibility"]=="eligible"
        item=dict(product_id=p["product_id"],sku_id=p["default_sku_id"])
        items.append(item)
        quote=(await api("catalog/supply/verify",dict(**item,**terms)))["quote"]
        assert quote["verification"]=="unverified" and quote["total_minor"] is None
        summary=(await api("catalog/review-risk",vars(scope)))["summary"]
        record(sku=scope.sku_id,sample=summary["sample_size"],simulated=summary["source"],
               known_minor=quote["known_minor"],landed=p["pricing"].get("landed_total_major"))
        assert summary["sample_size"]==(4 if scope==hoodie else 3)
    comparison=await api("catalog/compare",dict(items=items,same_model=False,**terms))
    assert not comparison["comparable"] and not comparison["winner_ids"]
    plan=dict(budget_minor=80000,ship_to="CN",currency="CNY",
              items=[dict(item_id=str(i),purpose="试用",quantity=1,candidates=[dict(item, action="keep")])
                     for i,item in enumerate(items)])
    for revision in range(2):
        if revision:
            plan["items"][1]["owned"]=True
        saved=await api("catalog/bundle",dict(revision=revision,plan=plan),"PUT")
        restored=await api("catalog/bundle")
        assert restored==saved and restored["revision"]==revision+1
        result=saved["result"]
        assert result["subtotal_minor"]==[29800,15900][revision] and result["remaining_minor"] is None
        record(revision=saved["revision"],subtotal=result["subtotal_minor"],estimate=result["estimated_total_minor"])


if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("需要启用断言")
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        flags=dict.fromkeys(("GLOBEX_BUNDLE_PLANNER","GLOBEX_COMPARISON_DECISION","GLOBEX_REVIEW_RISK",
                            "GLOBEX_REQUIREMENT_EDITOR","GLOBEX_RECOMMENDATION_EVIDENCE","SESSION_OWNER_BINDING"),"1")
        os.environ.update(flags,DATA_DIR=temp,GLOBEX_SUPPLY_READ_MODE="simulation",GLOBEX_DEMO_CATALOG="configs/demo-goods.jsonl",
            GLOBEX_CATALOG_API="1",GLOBEX_BUSINESS_CAPTURE="0",LOCAL_CATALOG_MODEL="",EMBEDDING_BASE_URL="http://127.0.0.1:1/v1",
            EMBEDDING_API_KEY="disabled",DATABASE_URL="",MYSQL_URL="",QDRANT_URL="",REDIS_URL="",LANGFUSE_BASE_URL="",
            LANGFUSE_PUBLIC_KEY="",LANGFUSE_SECRET_KEY="",TAVILY_API_KEY="",SEMANTIC_CACHE_ENABLED="0",
            IDENTITY_MODE="hmac",IDENTITY_HMAC_SECRET=secrets.token_hex(32),AUTOMATION_WORKER_MODE="off",
            LLM_GATEWAY_HA_ENABLED="0",LLM_GATEWAY_SCHEDULER_ENABLED="0",LLM_GATEWAY_BACKUP_MODEL="",
            LLM_GATEWAY_BACKUP_API_KEY="",LLM_GATEWAY_BACKUP_URL="",LLM_FALLBACK_MODEL="",LLM_MAX_RETRIES="0")
        if "--ha" in sys.argv:
            from dotenv import dotenv_values
            config=dotenv_values(".env")
            assert config.get("LLM_GATEWAY_HA_ENABLED")=="1"
            os.environ.update({k:v for k,v in config.items() if k.startswith("LLM_GATEWAY_") and v})
        try:
            asyncio.run(asyncio.wait_for(run(Path(temp)),timeout=330))
        except Exception as exc:
            import traceback
            record(passed=False,error=type(exc).__name__,frames=[(Path(f.filename).name,f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-8:]])
            sys.exit(1)

