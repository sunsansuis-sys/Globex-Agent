"""只读并发负载诊断，使用本地业务编排与固定等待。禁止据此宣布真实收益。"""
import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
import json
from pathlib import Path
from unittest.mock import patch

from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyPolicy
from app.infrastructure.parallel_governor import ParallelLimits
from scripts.eval.critical_path import repository, run_turn
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json

# 固定波次和参数，只对比自适应控制开关。超过并行额度时仍顺序完成必要的只读工作。
WAVES = (("warm", 2), ("capacity", 6), ("pressure", 10), ("cooldown", 2), ("recovery", 2), ("steady", 3))
NAMES = dict(warm="预热", capacity="额度竞争", pressure="高负载", cooldown="冷却", recovery="恢复", steady="恢复后")
LIMITS = ParallelLimits(max_groups=3, max_turns=6, queue_limit=2, min_work_ms=100,
                        target_ms=1000, cooldown_ms=1500)


class ReadProbe:
    """监测已实际进入模拟下游的读操作，与调度器的并行组计数相互独立。"""
    def __init__(self):
        self.current = self.peak = 0

    @contextmanager
    def __call__(self):
        self.current += 1
        self.peak = max(self.peak, self.current)
        try:
            yield
        finally:
            self.current -= 1


async def batch(registry, adaptive, count, repos, delay, probe=None, *, limits=LIMITS):
    policy = LatencyPolicy("enforce", total_ms=20000, parallel_enabled=True,
                           adaptive_parallel=adaptive, parallel_limits=limits)
    with patch.object(metrics, "registry", registry):
        tasks = [asyncio.create_task(run_turn(True, policy=policy, shared_registry=registry,
                    number=i, delay=delay, repo=repos[i], read_probe=probe)) for i in range(count)]
        try:
            return await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def summary(rows):
    elapsed = [r["latency"]["elapsed_ms"] for r in rows]
    decisions = Counter(d["reason"] for r in rows
                        for d in r["latency"].get("parallel_control", {}).get("decisions", []))
    return {"p50_ms": metrics.percentile(elapsed, .5), "p95_ms": metrics.percentile(elapsed),
            "parallel_turns": sum(r["latency"]["parallel_applied"] for r in rows), "reasons": dict(decisions)}


def render(folder, result):
    body = []
    for row in result["waves"]:
        load = row["load"]
        body.append(f"""<tr><td>{NAMES[row['name']]}</td><td>{row['count']}</td>
        <td>{row['fixed']['read_peak']} → {row['adaptive']['read_peak']}</td>
        <td>{row['fixed']['p95_ms']}</td><td>{row['adaptive']['p95_ms']}</td>
        <td>{row['adaptive']['parallel_turns']}</td><td>{load['limit']}</td>
        <td>{load['cooldown_ms']}</td><td>{row['equal']}</td></tr>""")
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
    <title>自适应并行度 · 负载诊断</title><style>body{{font:15px/1.8 system-ui;color:#182f47;background:#f3f6fa;margin:4vw}}
    article{{padding:24px;background:white;border-radius:16px;overflow:auto}}table{{border-collapse:collapse;width:100%}}
    td,th{{text-align:right;padding:10px 12px;white-space:nowrap;border-bottom:1px solid #e7edf5}}td:first-child,th:first-child{{text-align:left}}
    a,b{{color:#007565}}footer{{overflow-wrap:anywhere}}td:nth-child(3){{color:#2354cc;font-weight:bold}}</style>
    <b>GLOBEX / RSI　·　离线多请求诊断</b><h1>自适应并行度与负载治理</h1>
    <p>共 {result['pairs']} 组配对，业务结果与操作次数一致 {result['equal']} 组。
    实际同时占用的并行组峰值 {result['peak']} / {LIMITS.max_groups}，结束时在途 {result['active']} 组。</p>
    <article><table><tr><th>场景</th><th>并发回合</th><th>读取峰值（固定 → 自适应）</th><th>固定 P95 (ms)</th><th>自适应 P95 (ms)</th>
    <th>新增并行回合</th><th>结束时额度</th><th>剩余冷却 (ms)</th><th>结果一致</th></tr>{''.join(body)}</table></article>
    <p>固定模式沿用单回合双路读取，自适应模式增加进程共享上限。必要读取会在受限时顺序执行。
    负载收缩可能增加等待。样本采用模拟 I/O 和固定回复，各波次规模小，不能推断生产延迟收益。</p>
    <a href="waves.jsonl">回合账本</a>　<a href="summary.json">压力信号与准入原因</a>　<a href="source.json">源码清单</a>
    <footer>SHA-256　{result['source']}</footer></html>"""
    (folder/"report.html").write_text(page, encoding="utf8")


async def run(folder):
    folder = assert_output_path(folder)
    folder.mkdir(parents=True)
    source = source_manifest()
    write_json(folder/"source.json", source)
    registries = {name: metrics.MetricsRegistry() for name in ("fixed", "adaptive")}
    repos = [repository() for _ in range(max(n for _,n in WAVES))]
    waves = []
    with (folder/"waves.jsonl").open("x", encoding="utf8") as log:
        for i,(name,n) in enumerate(WAVES):
            if name == "recovery":
                await asyncio.sleep(LIMITS.cooldown_ms/1000+.05)
            groups, measures = {}, {}
            for label in (("fixed","adaptive") if i%2 == 0 else ("adaptive","fixed")):
                probe = ReadProbe()
                groups[label] = await batch(registries[label], label=="adaptive", n, repos, .025, probe)
                if probe.current or (label=="adaptive" and probe.peak > n+LIMITS.max_groups):
                    raise ValueError("读取峰值超限或存在未完成读取")
                measures[label] = {**summary(groups[label]), "read_peak":probe.peak}
                log.write(json.dumps({"wave":name,"mode":label,"rows":groups[label],
                                      "read_peak":probe.peak}, allow_nan=False)+"\n")
                log.flush()
            equal = sum(a["result"]==b["result"] and Counter(a["events"])==Counter(b["events"])
                        for a,b in zip(groups["fixed"],groups["adaptive"]))
            load = registries["adaptive"].parallel_governor.snapshot()
            waves.append(dict(name=name,count=n,equal=equal,load=load,**measures))
    result = dict(source=source["sha256"], limits=asdict(LIMITS), execution="offline", waves=waves,
                  pairs=sum(w["count"] for w in waves), equal=sum(w["equal"] for w in waves),
                  peak=load["peak"],active=load["active"],benefit_confirmed=False)
    write_json(folder/"summary.json", result)
    render(folder, result)
    print(json.dumps({k:v for k,v in result.items() if k!="waves"}))
    if (result["pairs"] != result["equal"] or source != source_manifest() or not 0 < load["peak"] <= LIMITS.max_groups
            or any(w["load"]["active"] or w["load"]["turns"] or any(w["load"]["waiting"].values()) for w in waves)
            or not load["decisions"].get("turn_pressure") or not load["decisions"].get("capacity")
            or not load["adjustments"].get("increase")):
        raise ValueError("必须复核源码、结果、额度及压力响应")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
