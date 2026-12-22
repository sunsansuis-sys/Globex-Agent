"""RSI 离线耐久演练。仅在开发环境运行，输入、策略和模型评测均为隔离合成样本。"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from app.application import rsi_experiment as experiment
from app.application.rsi_scheduler import Scheduler
from app.domain.learning import canonical
from app.infrastructure.memory_pressure import process_rss
from app.infrastructure.rsi_schedule_store import CYCLE_WINDOW
from scripts.eval.harness.contracts import assert_output_path, digest, source_manifest, write_json
from scripts import meta_optimizer, skill_optimizer


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def handles():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        lib = ctypes.WinDLL("kernel32")
        lib.GetCurrentProcess.restype = wintypes.HANDLE
        lib.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        value = wintypes.DWORD()
        if lib.GetProcessHandleCount(lib.GetCurrentProcess(), ctypes.byref(value)):
            return value.value
    elif Path("/proc/self/fd").is_dir():
        return len(os.listdir("/proc/self/fd"))
    return None


def disk(folder):
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())


def sample(worker, cycle):
    return dict(cycle=cycle, rss=process_rss(), handles=handles(), tasks=len(asyncio.all_tasks()),
                cache=len(worker._cache), ledger=worker.store.path.stat().st_size, archives=disk(worker.reports))


async def crash_case(folder, complete):
    """子进程在领取后或写完报告后退出，验证操作系统释放 SQLite 锁。"""
    from tests.test_critic import fixture
    inbox = folder/"inbox"
    inbox.mkdir(parents=True)
    fixture(inbox)
    tmp = folder/"tmp"
    tmp.mkdir()
    env = dict(os.environ, TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp), LLM_API_KEY="")
    child = """
import asyncio, os, sys
from pathlib import Path
from app.application.rsi_scheduler import Scheduler
from scripts import meta_optimizer
generate = meta_optimizer.generate
async def crash(*args, **kwargs):
    if sys.argv[2] == "1":
        await generate(*args, **kwargs)
    os._exit(47)
meta_optimizer.generate = crash
root=Path(sys.argv[1])
asyncio.run(Scheduler(root/"inbox",root/"reports",root/"local").tick())
"""
    proc = subprocess.run([sys.executable, "-c", child, str(folder), str(int(complete))],
                          env=env, timeout=180, capture_output=True, check=False)
    check(proc.returncode == 47, "子进程未在指定位置退出")
    service = Scheduler(inbox, folder/"reports", folder/"local", group="restarted")
    result = await service.tick()
    row, = result["results"]
    check(result["status"] == "recovered" and row["status"] == ("completed" if complete else "failed"),
          "中断恢复状态不符")
    check((await service.tick())["status"] == "idle", "发生自动重复执行")
    check(service.store.status()["jobs"][0]["attempt"] == 1, "意外重复领取")
    if not complete:
        service.store.retry(row["job"])
        check((await service.tick())["decision"] == "draft", "显式重试失败")
    return dict(sealed=complete, exit=proc.returncode, reconciled=row["status"],
                attempts=service.store.status()["jobs"][0]["attempt"])


async def evolution(folder):
    """真实执行反馈、冻结、重放和质量判断，仅替换模型矩阵。"""
    import pytest
    from tests.test_meta_optimizer import sequence
    from tests.test_rsi_experiment import fake, inputs
    from tests.test_rsi_scheduler import edit
    from tests.test_critic import fixture

    folder.mkdir()
    with pytest.MonkeyPatch.context() as mp:
        series, traces = inputs.__wrapped__(folder, mp)
        inbox = folder/"inbox"
        inbox.mkdir()
        # 使用原始预算失败轨迹，第二个必要检索失败轨迹留给累积实验。
        traces[0] = traces[0].rename(inbox/"first")
        service = Scheduler(inbox, folder/"runs", folder/"local", evaluate="dev", max_rounds=5, daily_limit=1)
        calls = sequence(mp, "loss", "win", "loss", "loss", "loss", "changed")
        decisions = []
        for i in (1, 2):
            # 从同一合成夹具构造独立来源，不改变后续评测矩阵。
            sample_dir = folder/("sample"+str(i))
            sample_dir.mkdir()
            fixture(sample_dir)
            edit(sample_dir/"source/manifest.json", repetition_batch=i)
            (sample_dir/"source").rename(inbox/("sample"+str(i)))
        for day, expected in enumerate(("review_candidate", "repeat", "environment_changed"), 1):
            mp.setattr("app.infrastructure.rsi_schedule_store.today", lambda d=day: f"2030-01-{d:02d}")
            before = len(calls)
            result = await service.tick()
            check(result.get("decision")==expected and len(calls)==before+2, "跨轮终止信号不符")
            check(calls[before]["baseline"]==calls[-1]["baseline"], "跨轮基线漂移")
            check(service.store.status()["modelJobsToday"] == 1, "每日额度计量异常")
            check((await service.tick())["status"] == ("daily_limit" if day<3 else "idle"), "跨日排队异常")
            decisions.append(result["decision"])
        logs = [json.loads(path.read_bytes()) for path in service.output.glob("*/summary.json")]
        check(len(logs)==3 and not any(log["published"] for log in logs), "任务归档异常")
        await experiment.prepare(series, traces)
        paired = fake(mp, "loss", "win")
        partial = await experiment.measure(series, "smoke", remaining=True, stop_on_regression=True)
        check(len(paired)==1 and partial["status"]=="partial", "退化未停止后续代次")
        restart = await experiment.measure(series, "smoke", remaining=True, stop_on_regression=True)
        check(restart==partial and len(paired)==1, "同参数重启绕过退化保护")
        final = await experiment.measure(series, "smoke")
        check(await experiment.verify(series)==final and len(paired)==2, "续测未从下一代开始")
        risk = experiment.stability(final["points"])
        check(risk["regressions"]==[1] and not final["published"], "退化历史丢失")
        return dict(simulated_days=3, decisions=decisions, evaluations=len(calls),
                    rounds={log["decision"]:[r["decision"] for r in log["rounds"]] for log in logs},
                    stop_after=len(partial["points"]), restart_measured=len(restart["points"]),
                    resumed=len(final["points"]), risk=risk)


async def poll(folder, out, cycles):
    from tests.test_critic import fixture
    from tests.test_rsi_scheduler import edit
    inbox = folder/"inbox"
    inbox.mkdir(parents=True)
    fixture(inbox)
    malformed = inbox/"corrupt"
    malformed.mkdir()
    (malformed/"manifest.json").write_bytes(b"{")
    worker = Scheduler(inbox, folder/"reports", folder/"local")
    samples, timings, states = [], [], Counter()
    # 每轮都执行真实扫描与账本事务，去掉驻留间隔。后半程固定输入观察资源是否继续增长。
    started = time.monotonic()
    cpu = time.process_time()
    batches = 0
    with (out/"cycles.jsonl").open("x",encoding="utf8") as log:
        for i in range(cycles):
            if i and i < cycles//2 and i % max(4,cycles//24)==0:
                batches += 1
                edit(inbox/"source/manifest.json", revision=batches)
            if i and i == cycles//2:
                worker = Scheduler(inbox, folder/"reports", folder/"local")
            start = time.monotonic()
            result = await worker.tick()
            elapsed = round(1000*(time.monotonic()-start),3)
            state = result["status"]
            states[state] += 1
            scan = worker.store.status()["scan"]
            check(scan["invalid"]==1 and state in {"completed","idle"}, "异常输入影响正常调度")
            check(state!="completed" or result["decision"]=="draft", "离线生成越界")
            row = dict(cycle=i+1, status=state, elapsed_ms=elapsed, reused=scan["reused"],
                       invalid=scan["invalid"], job=result.get("job"))
            if i==0 or (i+1)%8==0 or i+1 in (cycles//2,cycles):
                row["resources"] = sample(worker,i+1)
                samples.append(row["resources"])
            print(canonical(row),file=log,flush=True)
            timings.append(elapsed)
    view=worker.store.status()
    check(states["completed"]==batches+1==view["counts"]["completed"], "出现重复或漏处理")
    check(view["modelJobsToday"]==0 and not (folder/"local/capabilities.db").exists(),"意外外部动作")
    check(view["health"]["samples"]==min(cycles,CYCLE_WINDOW), "滚动窗口异常")
    from contextlib import closing
    with closing(sqlite3.connect(worker.store.path)) as db:
        check(db.execute("PRAGMA integrity_check").fetchone()[0]=="ok", "账本完整性异常")
        check(db.execute("SELECT count(*) FROM cycles").fetchone()[0] == min(cycles,CYCLE_WINDOW), "监控表未裁剪")
    steady = [s for s in samples if s["cycle"]>=cycles//2]
    check(len({s["archives"] for s in steady})==1 and len({s["tasks"] for s in steady})==1, "稳态任务或归档增长")
    def stats(key):
        values=[s[key] for s in steady if s[key] is not None]
        if not values:
            return None
        return dict(first=values[0], last=values[-1], peak=max(values), delta=values[-1]-values[0])
    return dict(cycles=cycles, seconds=round(time.monotonic()-started,3), cpu_seconds=round(time.process_time()-cpu,3),
                states=dict(states), p95_ms=sorted(timings)[math.ceil(.95*cycles)-1], health=view["health"],
                steady={k:stats(k) for k in ("rss","handles","tasks","archives","ledger")}, samples=samples)


async def run(output, cycles):
    check(64 <= cycles <= 4096, "周期数应在 64 到 4096 之间")
    out=assert_output_path(output)
    out.mkdir(parents=True, exist_ok=False)
    source=source_manifest()
    script=digest(Path(__file__).read_bytes())
    write_json(out/"fingerprint.json",dict(source=source, script=script))
    def forbidden(*args,**kwargs):
        raise AssertionError("禁止真实评测")
    stage="poll"
    try:
        with TemporaryDirectory(prefix="rsi-check-") as tmp, patch.object(skill_optimizer,"evaluate",forbidden):
            root=Path(tmp).resolve()
            metrics=await poll(root/"poll",out,cycles)
            write_json(out/"poll.json",metrics)
            stage="crash"
            crashes=[await crash_case(root/("crash"+str(int(ok))),ok) for ok in (True,False)]
            write_json(out/"crash.json",crashes)
            stage="evolution"
            history=await evolution(root/"feedback")
            write_json(out/"evolution.json",history)
        check(source==source_manifest() and script==digest(Path(__file__).read_bytes()),"源码变化")
        result=dict(synthetic=True, real_model=False, published=False, benefit_confirmed=False,
                    source=source["sha256"], cycles=cycles, states=metrics["states"], steady=metrics["steady"],
                    crashes=crashes, history=history)
        write_json(out/"summary.json",result)
        print(canonical(result))
    except BaseException as exc:
        write_json(out/"failure.json",dict(stage=stage,error=type(exc).__name__,published=False))
        raise


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--cycles",type=int,default=192)
    options=parser.parse_args()
    asyncio.run(run(options.output,options.cycles))
