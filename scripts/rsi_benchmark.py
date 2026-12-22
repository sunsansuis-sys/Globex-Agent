"""RSI 历史任务与陌生任务对照。只执行本地商品检索，不请求模型或写入策略。"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app.application import rsi_benchmark as bench
from app.domain.learning import canonical, digest
from app.domain.rsi_benchmark import require
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json


def fingerprint():
    files = {name: bench.sha(bench.read(bench.ROOT/name)) for name in
             ("scripts/rsi_benchmark.py","scripts/rsi_experiment.py","scripts/skill_optimizer.py")}
    return dict(source=source_manifest(), scripts=files)


def plan(groups, params, history, source):
    return dict(protocol=bench.PROTOCOL, groups={k:[dict(id=c["id"], family=c["family"],
                kind=c["kind"], sha256=digest(c)) for c in cases] for k,cases in groups.items()},
                params=params, history=digest(history), source=digest(source))


def score(groups, products, matrix, history, frozen):
    result = bench.analyze(groups, products, matrix, old_dev=history["selected_dev"])
    failures = {k:r["failures"] for k,r in result.items()}
    report = dict(id=digest(frozen), local=result, archive=history, published=False,
                  learning_allowed=False, external_requests=0, benefit_confirmed=False)
    return report, failures


def verify(folder):
    folder = Path(folder).absolute()
    require(folder.resolve() == folder and not (folder/"failure.json").exists(), "失败或链接归档")
    meta = bench.load(folder/"benchmark.json")
    source = fingerprint()
    require(meta["version"] == "rsi-benchmark-v1" and digest(bench.load(folder/"source.json")) == digest(source),
            "评测版本不一致")
    groups, products, params, history = bench.inputs()
    frozen = plan(groups, params, history, source)
    matrix = bench.load(folder/"matrix.json")
    require(digest(bench.load(folder/"plan.json")) == digest(frozen) == meta["plan"]
            and meta["matrix"] == digest(matrix), "冻结计划或测量结果被更改")
    report, failures = score(groups, products, matrix, history, frozen)
    require(digest(bench.load(folder/"summary.json")) == digest(report) == meta["report"]
            and digest(bench.load(folder/"failures.json")) == digest(failures), "报告与逐例证据不符")
    return report


async def run(output):
    folder = assert_output_path(output)
    folder.mkdir(parents=True, exist_ok=False)
    stage = "freeze"
    try:
        source = fingerprint()
        groups, products, params, history = bench.inputs()
        frozen = plan(groups, params, history, source)
        write_json(folder/"source.json", source)
        write_json(folder/"plan.json", frozen)
        stage = "measure"
        matrix = await bench.measure(groups, products, params)
        write_json(folder/"matrix.json", matrix)
        stage = "score"
        report, failures = score(groups, products, matrix, history, frozen)
        write_json(folder/"failures.json", failures)
        write_json(folder/"summary.json", report)
        write_json(folder/"benchmark.json", dict(version="rsi-benchmark-v1", plan=digest(frozen),
                                                 matrix=digest(matrix), report=digest(report)))
        stage = "verify"
        return verify(folder)
    except BaseException as exc:
        write_json(folder/"failure.json", dict(stage=stage, error=type(exc).__name__, published=False))
        raise


def project(report):
    local = {}
    for split, row in report["local"].items():
        local[split] = {k:row[k] for k in ("count","families","positive_families","family_delta_pp",
                                           "interval_pp","protected","retained","lost","wins","losses","metrics")}
    kinds = report["local"]["unseen"]["kinds"]
    return dict(id=report["id"], local=local, skill=report["archive"]["skill"],
                kinds={k:dict(count=r["count"], change=r["family_delta_pp"],
                              losses=r["losses"], wins=r["wins"]) for k,r in kinds.items()},
                published=False, benefit_confirmed=False)


def latest(root):
    root = Path(root).resolve()
    try:
        paths = [p for p in root.glob("*/*/benchmark.json") if p.resolve() == p and p.is_file()]
        if not paths:
            return None
        folder = max(paths, key=lambda p:p.stat().st_mtime_ns).parent
        study = project(verify(folder))
        if (folder/"retention.json").exists() or (folder/"retention-plan.json").exists():
            from scripts.rsi_retention import public, verify_study
            study["retention"] = public(verify_study(folder, study["id"]))
        return study
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, OverflowError, RuntimeError):
        return {"invalid": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_mutually_exclusive_group(required=True)
    cmd.add_argument("--output", type=Path, help="新建独立目录运行离线评测")
    cmd.add_argument("--verify", type=Path, help="只读核对历史来源、分区和逐例得分")
    args = parser.parse_args()
    result = verify(args.verify) if args.verify else asyncio.run(run(args.output))
    print(canonical(project(result)))
