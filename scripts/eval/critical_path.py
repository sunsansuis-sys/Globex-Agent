"""业务回合离线配对诊断。使用真实编排和内存商品，模拟 I/O 和模型等待，不访问外部服务。"""
import argparse
import asyncio
from collections import Counter
from contextlib import nullcontext
from html import escape
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.application.agents.orchestrator import MainAgentOrchestrator, SubmitIntentInput
from app.application.harness.degradation_learning import digest
from app.application.harness.trace_storage import expand
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.ports.retrieval_ports import VectorHit
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.latency_budget import LatencyPolicy, current_budget, timed, timed_tool
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.persistence.seed_products import _product_from_record
from scripts.eval.harness.contracts import ROOT, assert_output_path, source_manifest, write_json


def repository():
    lines = (ROOT/"data/catalog-v1.jsonl").read_text(encoding="utf8").splitlines()
    return InMemoryProductRepository([_product_from_record(r) for r in map(json.loads, lines)
                                      if r["product_id"] in ("P1003", "P1018")])


async def run_turn(parallel, *, query="推荐两款背包", trade=False, semantic=False, delay=0.02, failure=False,
                   policy=None, shared_registry=None, number=0, repo=None, read_probe=None, preference_reader=None,
                   canary=None):
    repo = repo or repository()
    events = []
    trace_id = None
    async def wait(name, factor=1):
        events.append(name)
        with (read_probe() if read_probe and name != "model_stub" else nullcontext()):
            await asyncio.sleep(delay*factor)

    async def load():
        await wait("list")
        return await repo.list_all()

    async def embed(text):
        await wait("embed", 1.25)
        if failure:
            raise ValueError("offline")
        return [1.0]

    async def vector(values, **kw):
        await wait("vector", .5)
        return [VectorHit("P1003", 1.0), VectorHit("P1018", .8)]

    async def preferences(buyer):
        if preference_reader:
            events.append("preferences")
            with (read_probe() if read_probe else nullcontext()):
                return await preference_reader(buyer)
        await wait("preferences")
        return []

    async def read(buyer, session, *, kind, limit):
        if kind == "preferences":
            await wait("revision", .75)
        return []

    async def save(buyer, session, kind, payload):
        events.append("save_" + kind)

    search = CatalogSearchUseCase(SimpleNamespace(list_all=load, find_by_ids=repo.find_by_ids),
        SimpleNamespace(embed=embed), SimpleNamespace(search_filtered=vector), hybrid_enabled=True)
    agent = SimpleNamespace(state=SimpleNamespace(context=[], summary=None))
    # 高频回放避免每轮创建三个带调用历史和引用环的模拟对象。仍核对持久化次数。
    persisted = 0
    async def get_or_create(session_id):
        return agent

    async def persist(session_id):
        nonlocal persisted
        persisted += 1
        return True

    async def trade_state(buyer, session):
        return {"orders":[{}]} if trade else {}

    sessions = SimpleNamespace(get_or_create=get_or_create, persist=persist)
    runner = MainAgentOrchestrator(sessions, TradeEventBus(),
        SimpleNamespace(list_by_buyer=preferences, semantic_memory=semantic),
        evidence_store=SimpleNamespace(search=read, save=save),
        trade_state_provider=trade_state,
        latency_policy=policy or LatencyPolicy("enforce", parallel_enabled=parallel))
    facts = []
    runner.canary = canary

    async def reply(*args):
        nonlocal trace_id
        trace_id = current_budget().trace_id
        with timed_tool("product_search_tool"):
            result = await search.execute(ProductSearchSpec(normalized_query="背包", product_type="背包"))
            facts.extend((h["default_sku_id"], h["price_major"], h["currency"]) for h in result["hits"])
        with timed("model_response"):
            await wait("model_stub")
        return "已核对商品"

    runner._reply_with_retry = reply
    registry = shared_registry or metrics.MetricsRegistry()
    intent = SubmitIntentInput(f"synthetic-session-{number}", f"synthetic-owner-{number}", "zh-CN", "CNY", query)
    # 并发压测只在整批最外层替换一次注册表，各回合按内部追踪号取回各自的账本。
    with (nullcontext() if shared_registry else patch.object(metrics, "registry", registry)):
        output = await runner.handle_intent(intent, use_semantic_cache=False)
    if output.error or not facts or persisted != 1:
        raise ValueError("模拟业务回合失败")
    latency = next(r["latency"] for r in registry.samples if r["latency"]["trace_id"] == trace_id)
    return {"result": digest([facts, output.final_text]), "events": events, "latency": expand(latency)}


def summarize(rows):
    result = {}
    for label in ("baseline", "parallel"):
        values = sorted(r[label]["latency"]["elapsed_ms"] for r in rows)
        result[label] = {"p50_ms": metrics.percentile(values, .5), "p95_ms": metrics.percentile(values, .95)}
    result["equal"] = sum(r["baseline"]["result"] == r["parallel"]["result"] and
                          Counter(r["baseline"]["events"]) == Counter(r["parallel"]["events"]) for r in rows)
    result["pairs"] = len(rows)
    return result


def render(folder, summary, rows, source):
    names = {"baseline": "原执行方式", "parallel": "新增并行读取"}
    scale = max(1, *(summary[name]["p95_ms"] for name in names))
    cards = []
    for label, name in names.items():
        values = summary[label]
        samples = [r[label]["latency"] for r in rows]
        trace = next(t for t in samples if t["elapsed_ms"] == values["p95_ms"])
        path = trace["critical_path"]
        bars = []
        for segment in path["segments"]:
            stage = escape(segment["stage"])
            start, end = segment["start_ms"], segment["end_ms"]
            bars.append(f'<tr><td>{stage}</td><td>{start}–{end} ms</td><td><i style="margin-left:{start/scale:.3%};width:{(end-start)/scale:.3%}"></i></td></tr>')
        cards.append(f"""<article><h2>{name}</h2><strong>P95　{values['p95_ms']} ms</strong>　　
            P50　{values['p50_ms']} ms<h3>位于 P95 的业务回合</h3><table>{''.join(bars)}</table></article>""")
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
    <title>离线关键路径诊断</title><style>body{{font:15px/1.65 system-ui;background:#f1f5fa;color:#182c47;margin:4vw}}
    main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(460px,100%),1fr));gap:18px}}
    article{{background:white;padding:20px;border-radius:18px}}table{{width:100%;font-size:13px}}
    td{{border-bottom:1px solid #eef1f6;padding:5px}}td:last-child{{width:48%;background:#f8fafd}}
    i{{display:block;background:#3659de;border-radius:5px;height:12px}}article+article i{{background:#078671}}
    strong{{font-size:24px}}a,b{{color:#007362}}footer{{overflow-wrap:anywhere}}</style>
    <b>GLOBEX　/　RSI　·　离线诊断</b><h1>业务回合关键路径</h1>
    <p>模拟 I/O 与模型等待 · {summary['pairs']} 组交替配对 · {summary['equal']} 组商品顺序、价格、回答及操作次数一致 · 真实收益未知</p>
    <main>{''.join(cards)}</main><p>两图使用相同时间刻度。只展示汇合时最后完成的分支，不能将重叠时间直接计作收益。
    业务回合从会话排队到持久化结束，不包含浏览器到服务端的网络时间。</p>
    <a href="pairs.jsonl">逐次账本</a>　<a href="summary.json">统计结果</a>　<a href="source.json">源码清单</a>
    <footer>SHA-256　{source}</footer></html>"""
    (folder/"report.html").write_text(page, encoding="utf8")


async def run(folder, count):
    folder = assert_output_path(folder)
    folder.mkdir(parents=True)
    source = source_manifest()
    write_json(folder/"source.json", source)
    rows = []
    with (folder/"pairs.jsonl").open("x", encoding="utf8") as ledger:
        for i in range(count):
            pair = {}
            for flag in (False, True) if i%2 == 0 else (True, False):
                pair["parallel" if flag else "baseline"] = await run_turn(flag, delay=.05 + (i%5)*.005)
            rows.append(pair)
            ledger.write(json.dumps(pair, sort_keys=True)+"\n")
            ledger.flush()
    summary = summarize(rows)
    write_json(folder/"summary.json", summary)
    render(folder, summary, rows, source["sha256"])
    print(json.dumps(summary))
    if summary["equal"] != count or source != source_manifest():
        raise ValueError("业务输出或源码不一致")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pairs", type=int, default=30, choices=range(1, 101))
    args = parser.parse_args()
    asyncio.run(run(args.output, args.pairs))
