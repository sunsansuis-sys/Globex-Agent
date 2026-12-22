"""离线学习与独立复核。只读取配对账本，或在独立实例中执行合成回放。"""
import argparse
import asyncio
from hashlib import sha256
import html
import json
from pathlib import Path

from app.application.harness.resource_learning import (
    CONTEXTS, PROFILES, Study, binding, digest, limits_for, policy_id, read_study, train, validate,
)
from app.infrastructure.latency_budget import LatencyPolicy
from app.infrastructure.memory_pressure import MemoryPolicy, MemoryScheduler, MIB
from app.infrastructure.operational_metrics import MetricsRegistry
from app.infrastructure.parallel_governor import ParallelLimits
from app.infrastructure.resource_lifecycle import ResourceLifecycle, ResourcePolicy
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json


RESOURCE = ResourcePolicy("enforce", max_idle=16, idle_seconds=600,
                          memory=MemoryPolicy("enforce", rss_budget_mb=256))
LATENCY = LatencyPolicy("enforce", parallel_enabled=True, adaptive_parallel=True,
                        parallel_limits=ParallelLimits(max_turns=24))
NAMES = dict(current="沿用原策略", cache="收紧缓存", parallel="收紧并行", joint="同时收紧")
LABELS = dict(zip(CONTEXTS, ("正常 · 低负载", "正常 · 繁忙", "收缩 · 低负载", "收缩 · 繁忙")))


async def replay(context, profile, index, log, report=None, projections=None):
    """真实缓存扫描和准入控制。耗时、内存和模型反馈用确定性的合成成本模型。"""
    from app.application.agents.main_agent import SessionRegistry
    from app.infrastructure.eventbus import TradeEventBus
    busy, guarded = context.endswith("_busy"), context.startswith("guarded")
    n = 16 if busy else 8
    metrics = MetricsRegistry()
    g = metrics.parallel_governor
    g.clock = lambda: 0  # 模拟准入不使用测试机墙钟判断下游慢读
    limits = LATENCY.parallel_limits
    sessions = SessionRegistry(None, None)
    control = ResourceLifecycle(sessions, {}, {}, TradeEventBus(), RESOURCE, latency=LATENCY)
    sessions.lifecycle = control
    control.memory = MemoryScheduler(control, metrics, LATENCY)
    control.memory.learning = report
    # 将原并行控制器预热到稳定档位，每个策略从相同起点开始。
    g.enter(limits)
    for _ in range(12):
        permit, _ = g.acquire("preferences", 2000, limits)
        g.release(permit, "ok")
    for _ in range(n-1):
        g.enter(limits)
    for _ in range(2):
        control.memory.sample((85 if guarded else 50)*RESOURCE.memory.rss_budget_mb*MIB//100)
    state = control.memory.snapshot()["history"][-1]
    target = limits_for(state["applied"],profile)
    if report:
        assert state["advice"]["context"] == context and state["advice"]["limits"] == target
        if projections is not None:
            projections[context] = control.memory.snapshot()
    # 候选只应用于本次隔离回放，不给运行中的服务传入临时参数。
    control.apply_limits(target)
    g.memory_cap("trial", target["groups"])
    for i in range(16):
        sessions._agents[i] = object()
        sessions._claims[i] = object()
        control.saved(i)
    await control.sweep()
    requests = [g.acquire("preferences", 2000, limits) for _ in range(n)]
    extra = sum(p is not None for p,_ in requests)
    idle = len(sessions._agents)
    assert idle == target["max_idle"] and extra == target["groups"]
    # 繁忙波次模拟下游共享容量竞争。新会话重建有开销，正常流量以复用近期会话为主。
    demand = (8 if guarded else 16) if busy else 4
    delay = 140 + index*2
    penalty = max(0, extra-1)*17 if busy else 0
    turns = []
    for i,(permit,_) in enumerate(requests):
        miss = (15 - i % demand) not in sessions._agents
        elapsed = delay + penalty + (32 if miss else 0) + (0 if permit else 12) + i%5
        turns.append(dict(case=digest([context,index,i]), elapsed_ms=elapsed, tokens=180+i+index,
                          quality=100, success=True, complete=True, safe=True))
        if permit:
            g.release(permit,"ok")
        g.leave()
    g.memory_cap("trial",None)
    await control.stop()
    assert g.snapshot()["active"] == g.snapshot()["turns"] == 0
    if log:
        print(json.dumps(dict(context=context, profile=profile, index=index, idle=idle, groups=extra,
                              limits=target, decisions=[r["reason"] for _,r in requests])), file=log)
    return dict(snapshot=digest(["synthetic",context,index]), turns=turns,
                wall_ms=max(t["elapsed_ms"] for t in turns)+2,
                peak_bytes=(48+idle*6+extra*4+n)*MIB)


async def demo(log=None):
    batches = []
    for context in CONTEXTS:
        for index in range(12):
            arms = {name:await replay(context,name,index,log) for name in PROFILES}
            batches.append(dict(family=digest([context,index]),split="train" if index<6 else "holdout",
                                context=context,arms=arms))
    return Study(version="resource-pairs-v1", execution="synthetic", model_sha256=digest("simulated"),
                 gateway_sha256=digest("offline"), dataset_sha256=digest([b["family"] for b in batches]),
                 policy_sha256=policy_id(RESOURCE,LATENCY), batches=batches)


def render(folder, result):
    rows = []
    for key, group in result["groups"].items():
        trial = group["holdout"]
        blocks = trial["blocked"] if trial else sorted({reason for t in group["trials"] for reason in t["blocked"]})
        note = "、".join(blocks) or "仅供复核"
        score = f'{trial["score"]:.3f}' if trial and trial["score"] is not None else "—"
        rows.append(f'<tr><th>{LABELS[key]}</th><td>{NAMES[group["choice"]]}</td>'
                    f'<td>{score}</td><td>{NAMES[group["recommendation"]]}</td><td>{html.escape(note)}</td></tr>')
    source = "合成模拟，耗时、内存、Token 和质量均为模拟值" if result["execution"]=="synthetic" else "外部配对回放账本，未独立核实数据来源"
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>多目标资源策略</title>
    <style>body{{max-width:1050px;margin:5vh auto;padding:20px;font:16px/1.7 system-ui;color:#17324c}}
    table{{width:100%;border-collapse:collapse}}th,td{{padding:12px;text-align:left;border-bottom:1px solid #dee6ed}}
    a{{color:#10665c}}</style><h1>多目标资源策略 · 离线复核</h1><p>{source}。未发布，真实收益待验收。</p>
    <p>联合成本以 1 为基准，越低越好。先检查质量、安全、峰值和消耗，再选择非支配方案。</p>
    <table><tr><th>负载分组</th><th>训练选择</th><th>留出成本</th><th>建议</th><th>状态</th></tr>{''.join(rows)}</table>
    <p><a href="study.json">配对账本</a>　<a href="frozen.json">训练冻结</a>　<a href="summary.json">全部指标</a>　
    <a href="source.json">源码清单</a></p></html>"""
    (folder/"report.html").write_text(page,encoding="utf8")


async def run(output, path=None):
    folder = assert_output_path(output)
    folder.mkdir(parents=True)
    source = source_manifest()
    write_json(folder/"source.json",source)
    if path is None:
        with (folder/"decisions.jsonl").open("x",encoding="utf8") as log:
            study = await demo(log)
        raw = study.model_dump_json().encode()
    else:
        study, pin = read_study(path)
        raw = study.model_dump_json().encode()
        write_json(folder/"input.json",dict(input_sha256=pin))
    (folder/"study.json").write_bytes(raw)
    frozen = train(study)
    write_json(folder/"frozen.json", frozen)
    seal = sha256((folder/"frozen.json").read_bytes()).hexdigest()
    result = validate(study,frozen)
    if path is None:
        projections = {}
        with (folder/"replay.jsonl").open("x",encoding="utf8") as log:
            for key,group in result["groups"].items():
                await replay(key,group["recommendation"],12,log,result,projections)
        write_json(folder/"projections.json",projections)
    if source != source_manifest() or seal != sha256((folder/"frozen.json").read_bytes()).hexdigest():
        raise ValueError("源码或冻结选择已变化")
    result.update(source=source["sha256"], frozen_sha256=seal, study_sha256=sha256(raw).hexdigest())
    write_json(folder/"summary.json",result)
    render(folder,result)
    print(json.dumps({k:v["recommendation"] for k,v in result["groups"].items()}))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--demo",action="store_true")
    group.add_argument("--input",type=Path)
    group.add_argument("--fingerprints",action="store_true")
    parser.add_argument("--output",type=Path)
    args = parser.parse_args()
    if args.fingerprints:
        from app.infrastructure.settings import load_settings
        print(json.dumps(binding(load_settings(require_llm_key=False))))
    elif args.output:
        asyncio.run(run(args.output,args.input))
    else:
        parser.error("必须指定新的 --output 目录")
