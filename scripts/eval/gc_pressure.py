"""离线分配剖析。压测和堆跟踪分开执行，不触碰生产设置。"""
import argparse
import asyncio
from html import escape
import gc
import json
from pathlib import Path
import sys
import time
from scripts.eval.critical_path import run_turn
import tracemalloc
from unittest.mock import patch

from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyPolicy, LatencyBudget
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json, digest
from scripts.eval.loop_tail import wave, repository


def hotspot(stat):
    frame = stat.traceback[0]
    path = Path(frame.filename)
    # 仅输出工程相对位置或依赖文件名，不导出调用栈、文件内容和用户路径。
    try:
        label = path.resolve().relative_to(Path.cwd()).as_posix()
        if not label.startswith(("app/", "scripts/")):
            label = path.name
    except (ValueError, OSError):
        label = path.name
    return {"file": label, "line": frame.lineno, "bytes": stat.size, "blocks": stat.count}


async def measure(work):
    if tracemalloc.is_tracing():
        raise RuntimeError("请使用未开启堆跟踪的独立评测进程")
    tracemalloc.start(1)
    try:
        held = await work()
        current, peak = tracemalloc.get_traced_memory()
        snapshot = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    return held, {"live_bytes": current, "peak_bytes": peak,
                  "top": [hotspot(s) for s in snapshot.statistics("lineno")[:15]]}


def trace_window(policy):
    registry = metrics.MetricsRegistry()
    with patch.object(metrics, "registry", registry):
        for _ in range(96):
            now = 0
            budget = LatencyBudget(policy, clock=lambda: now/1000)
            obs = metrics.begin_request()
            for i in range(64):
                span = budget.start("preparation" if i%2 else "search")
                now += 1
                budget.stop(span)
            metrics.finish_request(obs, latency=budget)
    return registry


async def projection(repos, compact):
    """单独采集 RSI 投影，不把观测样本混入计时和分配测量。"""
    registry = metrics.MetricsRegistry()
    policy = LatencyPolicy("observe", loop_mode="observe", gc_enabled=True, compact_timeline=compact)
    with patch.object(metrics, "registry", registry):
        for _ in range(4):
            async with asyncio.TaskGroup() as group:
                for i, repo in enumerate(repos):
                    group.create_task(run_turn(False, policy=policy, shared_registry=registry,
                                               repo=repo, number=i, delay=.018))
    report = registry.latency_report(10, include_slowest=False)
    return {k:report[k] for k in ("scope","success","all","slow_count","critical_path","loop_health","gc_pressure")}


def render(folder, result):
    cards = []
    for key, title in (("window","指标窗口 · 96 回合，每回合 64 个阶段"),("replay","模拟回放 · 12 个并发回合")):
        group = result[key]
        lines = "".join(f"""<tr><td>{escape(v['file'])} · {v['line']}</td><td>{v['bytes']:,}</td>
                           <td>{v['blocks']:,}</td></tr>""" for v in group["top"][:10])
        cards.append(f"""<article><h2>{title}</h2><b>峰值 {group['peak_bytes']:,} B</b>　
          采样时存活 {group['live_bytes']:,} B<table><tr><th>分配位置</th><th>存活字节</th><th>内存块</th></tr>{lines}</table></article>""")
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
      <title>GC 压力与分配热点</title><style>body{{font:15px/1.75 system-ui;color:#162c43;background:#f1f5fa;margin:4vw}}
      main{{max-width:920px;margin:auto}}article{{padding:22px;background:white;border-radius:14px;overflow:auto;margin:20px 0}}
      table{{width:100%;border-collapse:collapse}}td,th{{padding:8px;border-bottom:1px solid #edf1f5;text-align:right}}
      td:first-child,th:first-child{{text-align:left}}a,b{{color:#047366}}footer{{overflow-wrap:anywhere}}</style>
      <main><b>GLOBEX　/　RSI　·　离线诊断</b><h1>GC 压力与分配热点</h1>
      <p>窗口压缩{'开启' if result['compact'] else '关闭'}。计时独立于 Python 堆跟踪，模拟回放 {result['count']} 回合，
      P95 为 {result['p95_ms']} ms，各代回收 {result['collections']} 次。</p>
      <p>回放计时统一使用普通窗口。压缩选项作用于指标窗口测量和额外的 RSI 样本。
      独立测量 5 次窗口构建，每批 96 回合，中位用时 {sorted(result['window_us'])[2]/1000:.2f} ms。
      堆数据只统计跟踪期间分配的 Python 内存，
      热点为快照时仍存活的内存块，不能推断累计分配、进程常驻内存或生产收益。</p>
      {''.join(cards)}<a href="turns.jsonl">逐回合账本</a>　<a href="summary.json">统计</a>　
      <a href="projection.json">RSI 样本</a>　<a href="source.json">源码清单</a>
      <footer>SHA-256　{result['source']}</footer></main></html>"""
    (folder/"report.html").write_text(page, encoding="utf8")


async def run(folder, compact=False):
    folder = assert_output_path(folder)
    folder.mkdir(parents=True)
    source = source_manifest()
    write_json(folder/"source.json", source)
    repos = [repository() for _ in range(12)]
    flags = {"compact_timeline": True} if compact else {}
    policy = LatencyPolicy("observe", slow_ms=1, **flags)
    await wave("observe",12,repos)
    counts = gc.get_stats()
    times, overlap = [], 0
    raw = folder/"turns.jsonl"
    with raw.open("x", encoding="utf8") as log:
        for i in range(12):
            item = await wave("observe",12,repos)
            for row in item["rows"]:
                r = row["latency"]
                if r["rejected"] or r["exhausted"] or r["critical_path"]["incomplete"] or not row["result"]:
                    raise ValueError("回放异常")
                times.append(r["elapsed_ms"])
                overlap += int(r["loop_health"]["gc_overlap_ms"]>0)
            log.write(json.dumps(item, allow_nan=False)+"\n")
    collections = [a["collections"]-b["collections"] for a,b in zip(gc.get_stats(),counts)]
    async def window():
        return trace_window(policy)
    registry, traces = await measure(window)
    rows = registry.latency_report(96)["slowest"]
    assert len(rows)==96
    for r in rows:
        del r["trace_id"]
    signature = digest(json.dumps(rows,sort_keys=True).encode())
    retained, replay = await measure(lambda: wave("observe",12,repos))
    assert len(retained["rows"]) == 12
    result = dict(source=source["sha256"], python=sys.version.split()[0], thresholds=gc.get_threshold(),
                  compact=compact, replay=replay, window=traces, timeline_sha256=signature,
                  count=len(times), p95_ms=metrics.percentile(times), gc_overlap_turns=overlap,
                  collections=collections, ledger_sha256=digest(raw.read_bytes()), benefit_confirmed=False)
    write_json(folder/"projection.json", await projection(repos, compact))
    result["window_us"] = []
    for _ in range(5):
        start = time.perf_counter_ns()
        sample = trace_window(policy)
        result["window_us"].append((time.perf_counter_ns()-start)//1000)
        del sample
    if source != source_manifest():
        raise ValueError("运行中代码变更")
    write_json(folder/"summary.json",result)
    render(folder, result)
    print(result["source"],len(times),result["p95_ms"],collections,overlap)
    for item in (traces,replay):
        print(item["live_bytes"],item["peak_bytes"],item["top"][:3])


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--compact",action="store_true")
    args=parser.parse_args()
    asyncio.run(run(args.output,args.compact))
