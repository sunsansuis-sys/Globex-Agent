"""依赖探测不调用模型或写业务数据，公开响应不回传异常正文。"""
import asyncio
from sqlalchemy import text


async def probe(container, timeout=2.0):
    async def bounded(check):
        try:
            async with asyncio.timeout(timeout):
                return await check()
        except TimeoutError:
            return "timeout"
        except Exception:
            return "error"

    async def sql(engine):
        if engine is None:
            return "disabled"
        async with engine.connect() as conn:
            await conn.execute(text("select 1"))
        return engine.url.get_backend_name()

    async def cache():
        client = getattr(container, "cache", None)
        if not client or not client.enabled:
            return "disabled"
        return "ok" if await client.ping() else "error"

    async def queue():
        client = getattr(container, "task_queue", None)
        if client is None:
            settings = container.settings
            if getattr(settings, "queue_enabled", False) and getattr(settings, "redis_url", ""):
                return "error"
            return "disabled"
        check = getattr(client, "probe_depth", None) or client.depth
        depth = await check()
        return depth if type(depth) is int and depth >= 0 else "error"

    async def prompt():
        registry = getattr(container, "prompt_registry", None)
        return await asyncio.to_thread(registry.describe) if registry else "disabled"

    async def journal():
        runtime = getattr(container, "ag_ui_runtime", None)
        if not runtime:
            return "disabled"
        async with runtime.journal._db() as db:
            await db.execute("SELECT run_id FROM agui_runs LIMIT 1")
        return "ok"

    async def catalog():
        repo = getattr(container, "product_repo", None)
        if repo is None:
            return "disabled"
        # 版本化目录中稳定的商品锚点，走库存读取，不触发外部向量或模型服务。
        return "ok" if await repo.find_by_id("P1001") else "error"

    checks = {"database": lambda: sql(getattr(container, "db_engine", None)),
              "trade_database": lambda: sql(getattr(container, "trade_db_engine", None)),
              "redis": cache, "queue": queue, "journal": journal,
              "catalog": catalog, "prompt_registry": prompt}
    values = dict(zip(checks, await asyncio.gather(*(bounded(check) for check in checks.values()))))
    ready = not any(v in ("error", "timeout") for v in values.values())
    strict = ready and all(values[k] != "disabled" for k in ("trade_database", "journal", "catalog"))
    depth = values["queue"]
    values.update(status="ok" if ready else "degraded", model=getattr(container.settings,"llm_model",None),
                  model_check="unknown", runtime=getattr(container,"runtime",{}),
                  semantic_cache=getattr(getattr(container,"semantic_cache",None),"enabled",False),
                  queue="enabled" if type(depth) is int else depth,
                  queue_depth=depth if type(depth) is int else 0 if depth=="disabled" else None)
    if values["prompt_registry"] in ("timeout","error"):
        values["prompt_registry"] = {"status":"unavailable"}
    return values, strict
