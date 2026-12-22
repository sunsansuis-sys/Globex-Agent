"""同负载轮换对照，冻结训练选择再独立回放。只使用内存种子与模拟 I/O。"""
import argparse
import asyncio
from collections import Counter
from dataclasses import asdict, replace
import json
from pathlib import Path

from app.application.harness.parallel_learning import Episode, PHASES, PROFILES, Wave, train, validate
from app.infrastructure.operational_metrics import MetricsRegistry
from scripts.eval.harness.contracts import assert_output_path, digest, source_manifest, write_json
from scripts.eval.parallel_load import batch, LIMITS, ReadProbe, repository

# 留出使用不同的延迟及压力组合，每个批次都从独立冷启动开始。
PLANS = {"train": [(16, 8), (20, 9), (24, 10), (28, 9), (19, 10), (23, 8), (27, 11), (31, 9)],
         "holdout": [(18, 12), (22, 10), (26, 9), (30, 12), (21, 9), (25, 11), (29, 8), (32, 10)]}
LABELS = dict(zip(PHASES, ("预热", "繁忙", "高负载", "冷却", "恢复", "恢复后")))
NAMES = dict(current="现有控制器", compact="繁忙限额", rebound="快速恢复", balanced="限额与快速恢复")


def verified(row, reference, name):
    r = row["latency"]
    control = r["parallel_control"]
    ds, joins = control["decisions"], r["critical_path"]["joins"]
    return (row["result"] == reference["result"] and Counter(row["events"]) == Counter(reference["events"])
            and not r["exhausted"] and not r["rejected"] and not r["failovers"]
            and not r["critical_path"]["incomplete"] and not control["dropped"] and control["profile"] == name
            and len(ds) == len(joins) == 3 and all(
                j["ok"] and d["group"] == j["name"] and not d["observe"] and
                (j["mode"] != "serial" and d["active"] < d["limit"] <= LIMITS.max_groups
                 if d["reason"] == "admitted" else j["mode"] == "serial" and not j["overlap_ms"])
                for d, j in zip(ds, joins)))


async def collect(split, names, log):
    episodes = []
    repos = [repository() for _ in range(max(n for _, n in PLANS[split]))]
    for i, (ms, pressure) in enumerate(PLANS[split]):
        key = f"io{ms}-turns{pressure}"
        order = names[i % len(names):] + names[:i % len(names)]
        data = {}
        for name in order:
            local = MetricsRegistry()
            limits = replace(LIMITS, profile=name)
            data[name] = []
            for phase, n in zip(PHASES, (2, 6, pressure, 2, 2, 3)):
                if phase == "cooldown":
                    await asyncio.sleep(.40)
                probe = ReadProbe()
                rows = await batch(local, True, n, repos, ms/1000, probe, limits=limits)
                state = local.parallel_governor.snapshot()
                item = dict(split=split, key=key, profile=name, phase=phase, count=n, delay_ms=ms,
                            peak=probe.peak, rows=rows, load=state)
                log.write(json.dumps(item, allow_nan=False)+"\n")
                log.flush()
                if (probe.current or probe.peak > n+limits.max_groups or state["active"] or state["turns"]
                        or any(state["waiting"].values()) or state["peak"] > limits.max_groups
                        or sum(state["outcomes"].values()) != state["decisions"].get("admitted", 0)):
                    raise ValueError("并行额度、等待或读取探针未正确结算")
                data[name].append(item)
        arms = {}
        for name, items in data.items():
            waves = []
            for item, ref in zip(items, data["current"]):
                ok = (len(item["rows"]) == len(ref["rows"]) == item["count"] and
                      all(verified(a, b, name) for a, b in zip(item["rows"], ref["rows"])))
                if item["phase"] == "pressure":
                    ok = ok and item["load"]["decisions"].get("turn_pressure", 0) > 0
                waves.append(Wave(item["phase"], tuple(r["latency"]["elapsed_ms"] for r in item["rows"]),
                                  item["peak"], ok))
            arms[name] = tuple(waves)
        episodes.append(Episode(split, key, arms))
        print(split, key, order, flush=True)
    return episodes


def render(folder, summary, frozen):
    reasons = {"integrity":"完整性", "peak":"峰值", "tail":"总体 P95", "pressure":"压力 P95", "unstable":"改善不足或不稳定"}
    blocks = []
    for title, trials in [("训练集 · 同负载轮换执行", frozen["trials"]),
                          ("独立留出 · 仅复核冻结候选", [summary["holdout"]] if summary["holdout"] else [])]:
        blocks.append(f"<h2>{title}</h2>")
        if not trials:
            blocks.append("<p>训练未选出候选，未消耗留出集。</p>")
        for t in trials:
            base, alt = t["base"], t["candidate"]
            verdict = "、".join(reasons[b] for b in t["blocked"]) or "满足离线筛选条件"
            rows = "".join(f"""<tr><td>{LABELS[p]}</td><td>{a['count']}</td><td>{a['p95_ms']} → {b['p95_ms']}</td>
                <td>{a['peak']} → {b['peak']}</td></tr>""" for p in PHASES
                for a,b in [(base["stages"][p],alt["stages"][p])])
            blocks.append(f"""<article><h3>{NAMES[t['profile']]}　·　{verdict}</h3>
            <b>联合成本 {t['score']:.3f}</b>　胜出 {t['wins']} / {t['episodes']} 批　
            总体 P95 {base['p95_ms']} → {alt['p95_ms']} ms　波次平均峰值 {base['mean_peak']:.2f} → {alt['mean_peak']:.2f}
            <table><tr><th>阶段</th><th>每侧回合</th><th>P95（ms）</th><th>同时读取峰值</th></tr>{rows}</table></article>""")
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
    <title>并行策略学习 · 离线实验</title><style>body{{font:15px/1.75 system-ui;color:#162c43;background:#f1f5fa;margin:4vw}}
    main{{max-width:960px;margin:auto}}article{{padding:22px;background:white;border-radius:14px;overflow:auto;margin-bottom:16px}}
    table{{width:100%;margin-top:12px;border-collapse:collapse}}td,th{{padding:8px;border-bottom:1px solid #edf1f5;text-align:right}}
    td:first-child,th:first-child{{text-align:left}}h3{{margin-top:0}}a,b{{color:#047366}}footer{{overflow-wrap:anywhere}}</style>
    <main><b>GLOBEX　/　RSI　·　离线策略学习</b><h1>建议保留或复核　{NAMES[summary['recommendation']]}</h1>
    <p>现有控制器 → 候选。模拟 I/O 和固定回复，未发布，真实收益未知。联合成本以 1 为基准，越低越好。</p>
    <p>六阶段 P95 相对值等权平均占 75%，波次平均读取峰值比占 25%。要求成本下降至少 3%，多数批次胜出，
    每批最大及高负载阶段读取峰值不增加，总体 / 压力 P95 增幅分别不超过 5% / 10%，所有配对通过完整性检查。</p>
    {''.join(blocks)}<a href="frozen.json">训练冻结记录</a>　<a href="summary.json">复核结果</a>　
    <a href="waves.jsonl">原始账本</a>　<a href="source.json">源码清单</a><footer>SHA-256　{summary['source']}</footer></main></html>"""
    (folder/"report.html").write_text(page, encoding="utf8")


async def run(folder):
    folder = assert_output_path(folder)
    folder.mkdir(parents=True)
    source = source_manifest()
    write_json(folder/"source.json", source)
    with (folder/"waves.jsonl").open("x", encoding="utf8") as log:
        training = await collect("train", PROFILES, log)
        frozen = train(training)
        frozen.update(source=source["sha256"], limits=asdict(LIMITS), plans=PLANS,
                      train_sha256=digest((folder/"waves.jsonl").read_bytes()))
        write_json(folder/"frozen.json", frozen)
        seal = digest((folder/"frozen.json").read_bytes())
        choice = frozen["choice"]
        if choice == "current":
            summary = dict(holdout=None, recommendation="current", benefit_confirmed=False, published=False)
        else:
            holdout = await collect("holdout", ("current", choice), log)
            summary = validate(frozen, holdout)
    if source != source_manifest() or seal != digest((folder/"frozen.json").read_bytes()):
        raise ValueError("代码或冻结选择已变化，放弃本轮")
    summary.update(source=source["sha256"], frozen_sha256=seal, execution="offline",
                   waves_sha256=digest((folder/"waves.jsonl").read_bytes()))
    write_json(folder/"summary.json", summary)
    render(folder, summary, frozen)
    print(json.dumps({"trained": choice, "recommendation": summary["recommendation"], "published": False}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
