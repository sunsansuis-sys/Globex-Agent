"""RSI 长期实验命令。prepare 和 verify 不调用模型，measure 才发起配对评测。"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app.application import rsi_experiment as experiment
from app.domain.learning import canonical
from app.domain.rsi_benefit import LABELS
from scripts.eval.harness.contracts import assert_output_path


async def execute(args):
    if args.action == "prepare":
        return await experiment.prepare(args.output, args.trajectory, args.profile, args.baseline_skill)
    if args.action == "measure":
        return await experiment.measure(args.folder, args.profile, remaining=args.remaining,
                                        stop_on_regression=args.stop_on_regression,
                                        max_stagnant=args.max_stagnant)
    if args.action == "outcomes":
        return await experiment.outcomes(args.folder)
    if args.action == "recover":
        return await experiment.recover(args.folder)
    if args.action == "audit":
        target = assert_output_path(args.output)
        result = await experiment.audit(args.folder, args.release)
        target.mkdir(parents=True, exist_ok=False)
        (target/"audit.json").write_bytes(canonical(result).encode())
        return result
    return await experiment.verify(args.folder)


def main(argv=None):
    parser = argparse.ArgumentParser(description="先冻结谱系，再逐代对比 G0，默认无发布权限")
    commands = parser.add_subparsers(dest="action", required=True)
    prepare = commands.add_parser("prepare", help="使用有序开发轨迹生成所有离线候选")
    prepare.add_argument("--trajectory", type=Path, action="append", required=True)
    prepare.add_argument("--output", type=Path, required=True)
    prepare.add_argument("--profile", choices=["smoke","dev"], default="smoke")
    prepare.add_argument("--baseline-skill", type=Path)
    measure = commands.add_parser("measure", help="请求模型，默认仅测下一代")
    measure.add_argument("--profile", required=True, choices=["smoke","dev"])
    measure.add_argument("--remaining", action="store_true", help="依次评测全部剩余代次")
    measure.add_argument("--max-stagnant", type=int, help="连续无新增、恢复或效率进展达到指定代数后停批")
    outcomes = commands.add_parser("outcomes", help="只读重放逐代收益、历史覆盖和成本，不请求模型")
    measure.add_argument("--stop-on-regression", action="store_true", help="最近测量出现退化或遗忘时停止，重启后仍有效")
    verify = commands.add_parser("verify", help="离线复核全部谱系、配对和快照")
    recover = commands.add_parser("recover", help="离线校验并提交已写完但未完成改名的末代快照")
    audit = commands.add_parser("audit", help="只核验 G0 与最后一代的已签名独立报告")
    audit.add_argument("--release", required=True, type=Path)
    audit.add_argument("--output", required=True, type=Path)
    for cmd in (measure, verify, recover, audit, outcomes):
        cmd.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(execute(args))
        if args.action in ("audit","outcomes"):
            print(canonical(result))
        else:
            print(canonical({"id": result["id"], "status": result["status"], "label": LABELS[result["status"]],
                             "stop_reason": result.get("stop_reason"),
                             "stopped_on_regression": result.get("stop_reason") == "regression",
                             "stability": result.get("stability") or experiment.stability(result["points"]),
                             "measured": len(result["points"]), "planned": len(result["lineage"]),
                             "total_tokens": result["total_tokens"], "calls": result["calls"]}))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # 不把网关响应正文、任意路径或密钥转入日志。
        print(canonical({"status": "blocked", "stage": args.action, "error": type(exc).__name__,
                         "hint": "检查输入轨迹、冻结计划、环境和原始报告。保留失败目录，不覆盖重试。"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
