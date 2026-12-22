"""G5 固定负载演练。只用临时日志、进程内 ASGI、真实目录及脚本决策。"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import statistics
import tempfile
import time
import tracemalloc
from types import SimpleNamespace


async def exercise(directory, levels=(1, 4, 8), count=16):
    import httpx
    from fastapi import FastAPI
    from app.application.agent_runtime import AGUIRuntime
    from app.application.tools.product_search_tool import build_product_search_tool
    from app.application.usecases.catalog_search import CatalogSearchUseCase
    from app.infrastructure.ag_ui_journal import AGUIJournal
    from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
    from app.infrastructure.eventbus import TradeEventBus
    from app.infrastructure.operational_metrics import percentile
    from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
    from app.infrastructure.runtime_version import app_source_fingerprint
    from app.presentation.ag_ui import register_ag_ui_routes

    directory = Path(directory)
    search = build_product_search_tool(CatalogSearchUseCase(InMemoryProductRepository()), TradeEventBus())
    calls = 0

    async def execute(intent, **kwargs):
        nonlocal calls
        calls += 1
        index = int(intent.shopping_session_id.split("-")[-1])
        await asyncio.sleep(.08 if index % 4 == 0 else .005)
        if index % 8 == 7:
            return SimpleNamespace(error="synthetic", error_code="MODEL_RESPONSE_INCOMPLETE")
        token = ShoppingContext.set(ShoppingContextSnapshot(
            intent.shopping_session_id, intent.buyer_id, "zh-CN", "CNY"))
        try:
            await search(normalized_query="旅行三件套", product_id="P1001", ship_to="CN")
        finally:
            ShoppingContext.reset(token)
        return SimpleNamespace(final_text="已核对。", error=None)

    runtime = AGUIRuntime(AGUIJournal(directory/"ag_ui_runs.db"), SimpleNamespace(handle_intent=execute))
    app = FastAPI()
    register_ag_ui_routes(app, lambda: runtime.orchestrator, get_runtime=lambda: runtime)
    await runtime.startup()
    stages = []
    tracemalloc.start()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
            for level in levels:
                limiter = asyncio.Semaphore(level)
                active = peak = 0
                before = calls
                tracemalloc.reset_peak()
                initial = tracemalloc.get_traced_memory()[0]
                start, cpu = time.perf_counter(), time.process_time()

                async def run(i):
                    nonlocal active, peak
                    async with limiter:
                        active += 1
                        peak = max(peak, active)
                        key = f"load-{level}-{i}"
                        payload = dict(threadId=key, runId=key, state={}, tools=[], context=[],
                                       messages=[dict(id=key,role="user",content="核对 P1001 寄到中国")],
                                       forwardedProps={"buyerId": "synthetic"})
                        t = time.perf_counter()
                        async with asyncio.timeout(20):
                            res = await client.post("/commerce/ag-ui/run", json=payload)
                            elapsed = round(1000*(time.perf_counter()-t),2)
                            events = [json.loads(s[6:]) for s in res.text.splitlines() if s.startswith("data: ")]
                            status = events[-1]["type"]
                            matched = any(p["product_id"]=="P1001" for e in events
                                          for p in e.get("snapshot",{}).get("products",[]))
                            ok = status == "RUN_FINISHED" and matched
                            expected = (status=="RUN_ERROR" and events[-1].get("code")=="MODEL_RESPONSE_INCOMPLETE"
                                        if i%8==7 else ok)
                            if i%4==0:
                                replay = await client.get(f"/commerce/ag-ui/runs/{key}/events",
                                                          params={"buyer_id":"synthetic","after":1})
                                expected &= replay.status_code==200 and "RUN_FINISHED" in replay.text and "RUN_STARTED" not in replay.text
                        active -= 1
                        return dict(id=i,ms=elapsed,ok=ok,expected=expected,terminal=status)

                rows = await asyncio.gather(*(run(i) for i in range(count)))
                current, maximum = tracemalloc.get_traced_memory()
                lat = [r["ms"] for r in rows]
                success = [r["ms"] for r in rows if r["ok"]]
                item = dict(concurrency=level,peak=peak,requests=count,success=len(success),
                            unexpected=sum(not r["expected"] for r in rows),calls=calls-before,
                            all_p95=percentile(lat),success_p95=percentile(success),
                            median=statistics.median(lat),seconds=round(time.perf_counter()-start,3),
                            cpu_seconds=round(time.process_time()-cpu,3),heap_peak_bytes=maximum,
                            heap_delta_bytes=current-initial,active_after=len(runtime.running),
                            journal_bytes=sum(p.stat().st_size for p in directory.glob("ag_ui_runs.db*")))
                print(item, flush=True)
                stages.append(dict(item,rows=rows))
    finally:
        tracemalloc.stop()
        await runtime.shutdown()
    return dict(source=app_source_fingerprint(),workload=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                stages=stages,external_model=False,cost_usd=None)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args()
    os.environ.update(PYTHON_DOTENV_DISABLED="1",LLM_BASE_URL="http://offline.invalid",LLM_API_KEY="offline-placeholder")
    with tempfile.TemporaryDirectory() as directory:
        os.environ["DATA_DIR"]=directory
        result=asyncio.run(exercise(directory))
    with args.output.open("x",encoding="utf8") as f:
        json.dump(result,f,indent=2)
    if any(s["unexpected"] or s["active_after"] or s["calls"]!=s["requests"] for s in result["stages"]):
        raise SystemExit(1)


if __name__=="__main__":
    main()
