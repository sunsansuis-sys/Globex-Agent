"""受控回放事件循环长尾。仅使用模拟等待、临时文件与内存商品。"""
import argparse
import asyncio
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from app.infrastructure import operational_metrics as metrics
from app.infrastructure.latency_budget import LatencyPolicy
from app.infrastructure.persistence.json_file_stores import JsonFilePreferenceStore
from scripts.eval.critical_path import repository, run_turn
from scripts.eval.harness.contracts import assert_output_path, digest, source_manifest, write_json
from scripts.eval.parallel_load import LIMITS, ReadProbe


class SlowFile(JsonFilePreferenceStore):
    def _read_preferences(self, buyer):
        time.sleep(.035)
        return super()._read_preferences(buyer)


async def wave(mode, count, repos, reader=None):
    registry = metrics.MetricsRegistry()
    probe = ReadProbe()
    policy = LatencyPolicy("enforce", total_ms=20000, loop_mode=mode, parallel_enabled=True,
                           adaptive_parallel=True, parallel_limits=replace(LIMITS, profile="balanced"))
    with patch.object(metrics, "registry", registry):
        async with asyncio.TaskGroup() as group:
            jobs = [group.create_task(run_turn(True, policy=policy, shared_registry=registry, repo=repos[i],
                     number=i, delay=.018, read_probe=probe, preference_reader=reader)) for i in range(count)]
    rows = [task.result() for task in jobs]
    state = registry.parallel_governor.snapshot()
    if (probe.current or state["active"] or state["turns"] or any(state["waiting"].values())
            or probe.peak > count + LIMITS.max_groups):
        raise ValueError("未释放负载或峰值越界")
    return dict(mode=mode, peak=probe.peak, rows=rows)


def summarize(waves):
    out = {}
    for mode in ("observe", "enforce"):
        group = [w for w in waves if w["mode"] == mode]
        rows = [r["latency"] for w in group for r in w["rows"]]
        registry = metrics.MetricsRegistry()
        registry.samples.extend({"status":"success", "latency":r} for r in rows)
        report = registry.latency_report()
        out[mode] = dict(p95_ms=report["success"]["p95_ms"], peak=max(w["peak"] for w in group),
                         loop=report["loop_health"])
    return out


def verify(a, b):
    if len(a) != len(b) or not a:
        raise ValueError("缺少配对回合")
    for left, right in zip(a, b):
        if left["result"] != right["result"] or Counter(left["events"]) != Counter(right["events"]):
            raise ValueError("业务结果或操作次数不等价")
        for row in (left, right):
            r = row["latency"]
            if (r["exhausted"] or r["rejected"] or r["failovers"] or r["critical_path"]["incomplete"]
                    or not all(j["ok"] for j in r["critical_path"]["joins"])
                    or r["loop_health"]["dropped"]):
                raise ValueError("回合异常或时间线不完整")


def render(folder, result):
    cards = []
    for name, label in (("async", "异步等待对照"), ("file", "同步文件读取注入")):
        lines = []
        for mode, title in (("observe", "仅观测"), ("enforce", "隔离读取与排序")):
            row = result[name][mode]
            health = row["loop"]
            stats = health["all"]
            lines.append(f"""<tr><th>{title}</th><td>{stats['count']}</td><td>{row['p95_ms']}</td>
              <td>{stats['lag_p95_ms'] if stats['lag_p95_ms'] is not None else '—'}</td>
              <td>{stats['stalled']}</td><td>{health['gc_overlap']}</td>
              <td>{health['queue_p95_ms'] if health['queue_p95_ms'] is not None else '—'}</td><td>{row['peak']}</td></tr>""")
        cards.append(f"""<article><h2>{label}</h2><table><tr><th>模式</th><th>回合</th><th>总体 P95</th>
            <th>循环延迟 P95</th><th>受影响回合</th><th>伴随完整 GC</th><th>隔离排队 P95</th><th>读取峰值</th></tr>
            {''.join(lines)}</table></article>""")
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
      <title>高负载长尾 · 离线回放</title><style>body{{font:15px/1.75 system-ui;color:#162c43;background:#f1f5fa;margin:4vw}}
      main{{max-width:1100px;margin:auto}}article{{padding:22px;background:white;border-radius:14px;overflow:auto;margin:20px 0}}
      table{{min-width:800px;width:100%;border-collapse:collapse}}td,th{{padding:9px;border-bottom:1px solid #edf1f5;text-align:right}}
      th:first-child{{text-align:left}}a,b{{color:#047366}}footer{{overflow-wrap:anywhere}}</style>
      <main><b>GLOBEX　/　RSI　·　高负载长尾诊断</b><h1>事件循环与只读工作隔离</h1>
      <p>每波 12 个并发请求，各 6 对波次，时间为毫秒。固定商品与模型回复。两组都使用同一并行策略。
      文件组在临时偏好文件读取内主动加入 35 ms 同步等待。只在同一组内比较模式。</p>
      {''.join(cards)}<p>每回合取最大的定时器延迟和最长的线程排队，再求 P95。延迟达到 20 ms 记为受影响回合。
      同一次延迟可能影响多个回合。完整 GC 按与延迟区间的交集统计，不能据此确定根因。未访问真实网关，真实收益未知。</p>
      <a href="waves.jsonl">逐回合账本</a>　<a href="summary.json">分组指标</a>　<a href="source.json">源码清单</a>
      <footer>SHA-256　{result['source']}</footer></main></html>"""
    (folder/"report.html").write_text(page, encoding="utf8")


async def run(folder):
    folder = assert_output_path(folder)
    folder.mkdir(parents=True)
    source = source_manifest()
    write_json(folder/"source.json", source)
    result = dict(source=source["sha256"], execution="offline", benefit_confirmed=False, pairs=0)
    repos = [repository() for _ in range(12)]
    with tempfile.TemporaryDirectory() as temp, (folder/"waves.jsonl").open("x", encoding="utf8") as log:
        store = SlowFile(Path(temp))
        for i in range(12):
            store._write(f"synthetic-owner-{i}", [])
        for name, reader in (("async", None), ("file", store.list_by_buyer)):
            waves = []
            for i in range(6):
                for mode in (("observe","enforce") if i%2 == 0 else ("enforce","observe")):
                    item = await wave(mode, 12, repos, reader)
                    waves.append(item)
                    log.write(json.dumps(dict(scenario=name, repetition=i, **item), allow_nan=False)+"\n")
                    log.flush()
                verify(waves[-2]["rows"], waves[-1]["rows"])
                result["pairs"] += 12
            result[name] = summarize(waves)
    if source_manifest() != source:
        raise ValueError("回放期间源码发生变化")
    result["waves_sha256"] = digest((folder/"waves.jsonl").read_bytes())
    write_json(folder/"summary.json", result)
    render(folder, result)
    print(result["pairs"], "pairs verified", result["waves_sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
