"""独立 RSI 进程。默认单次离线扫描，持续运行、模型评测都需明确指定。"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from app.application.rsi_scheduler import Scheduler
from app.infrastructure.rsi_schedule_store import ScheduleStore
from app.infrastructure.settings import PROJECT_ROOT, load_settings


def emit(result):
    print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="RSI 自动演进调度，默认不调用模型，不自动发布")
    parser.add_argument("--data-dir", type=Path, help="默认使用后端 DATA_DIR")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("once", "watch"):
        cmd = sub.add_parser(name, help="扫描一次" if name == "once" else "循环扫描")
        cmd.add_argument("--inbox", type=Path, default=PROJECT_ROOT/"eval/rsi-inbox")
        cmd.add_argument("--evaluate", choices=("smoke", "dev"), help="显式允许真实模型配对评测")
        cmd.add_argument("--with-model", action="store_true", help="显式允许 Critic 使用模型")
        cmd.add_argument("--max-rounds", type=int, default=1)
        cmd.add_argument("--max-reviews", type=int, default=4)
        cmd.add_argument("--daily-limit", type=int, default=1, help="上海自然日可启动的模型任务数")
        cmd.add_argument("--baseline-skill", type=Path)
        if name == "watch":
            cmd.add_argument("--interval", type=int, default=900, help="每轮处理结束后等待秒数")
    for name in ("status", "pause", "resume"):
        sub.add_parser(name)
    sub.add_parser("retry", help="仅重新排队失败的任务，下一次相同配置扫描时执行").add_argument("job")
    args = parser.parse_args(argv)
    try:
        data = args.data_dir or load_settings(require_llm_key=False).data_dir
        store = ScheduleStore(data)
        if args.action in {"once", "watch"}:
            if args.inbox == PROJECT_ROOT/"eval/rsi-inbox":
                args.inbox.mkdir(exist_ok=True)
            worker = Scheduler(args.inbox, PROJECT_ROOT/"eval/verification", data,
                               evaluate=args.evaluate, with_model=args.with_model,
                               max_rounds=args.max_rounds, max_reviews=args.max_reviews,
                               daily_limit=args.daily_limit, baseline_skill=args.baseline_skill)
            if args.action == "watch":
                asyncio.run(worker.watch(args.interval, emit))
            else:
                result = asyncio.run(worker.tick())
                emit(result)
                return int(result["status"] in {"failed", "blocked"} or any(
                    r["status"] in {"failed", "blocked"} for r in result.get("results", [])))
        else:
            if args.action == "retry":
                store.retry(args.job)
            elif args.action in {"pause", "resume"}:
                store.pause(args.action == "pause")
            emit(store.status() or {"status": "uninitialized"})
        return 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
        emit({"status": "error", "type": type(exc).__name__, "hint": "请检查目录、参数、任务状态和账本权限"})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
