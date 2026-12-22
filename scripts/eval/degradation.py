"""运行或复核配对降级实验。仅评估给定的三路记录，不重放在线业务。"""
import argparse
import json
from pathlib import Path

from pydantic import ValidationError

from app.application.harness.degradation_archive import project, run, verify
from app.application.harness.degradation_learning import Study, digest
from scripts.eval.harness.contracts import source_manifest


def example():
    """三种合成情形分别演示正向信号、验证退化和用量未知，不是生产效果。"""
    rows = []
    for kind in ("catalog", "comparison", "cross_border"):
        for split in ("train", "holdout"):
            for i in range(6):
                family = f"{kind}-{split}-{i}"
                for j, (work, verified) in enumerate([(1800, 3), (1950, 1), (0, 2)]):
                    case = f"{family}-{j}"
                    def result(quality, tokens, elapsed, status="success"):
                        return dict(snapshot=digest(case), status=status, complete=status == "success",
                                    safe=True, factual=True, quality=quality, elapsed_ms=elapsed + i * 10,
                                    tokens=tokens, cost_microusd=tokens, calls=2 if tokens == 600 else 1)
                    compact = result(80 if verified == 1 else 95, 400, 5300)
                    if kind == "comparison" and split == "holdout" and i == j == 0:
                        compact.update(quality=60, complete=False)
                    if kind == "cross_border" and split == "holdout" and i == j == 0:
                        compact.update(tokens=None, cost_microusd=None)
                    rows.append(dict(case_id=case, family=family, repetition=0, split=split, kind=kind,
                        context=dict(work_ms=work, answer_ms=1600, retrieval_ms=None, verified=verified, requested=3),
                        normal=result(95, 600, 6500), compact=compact, partial=result(60, 200, 4800, "degraded")))
    return Study(version="degradation-pairs-v1", execution="synthetic", rows=rows,
                 model_sha256=digest("scripted"), gateway_sha256=digest("offline"),
                 dataset_sha256=digest([r["case_id"] for r in rows]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo").add_argument("--output", type=Path, required=True)
    learn = sub.add_parser("learn")
    learn.add_argument("--input", type=Path, required=True)
    learn.add_argument("--output", type=Path, required=True)
    sub.add_parser("verify").add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            report = verify(args.folder)
            meta = json.loads((args.folder/"degradation.json").read_text(encoding="utf8"))
            if meta["source"] != source_manifest()["sha256"]:
                raise ValueError("当前源码与归档版本不同")
        else:
            if args.command == "demo":
                study = example()
            else:
                if args.input.stat().st_size > 12_000_000:
                    raise ValueError("矩阵文件过大")
                study = Study.model_validate_json(args.input.read_bytes())
            report = run(study, args.output, source_manifest()["sha256"])
        print(json.dumps(project(report), ensure_ascii=False, indent=2))
        print("仅供影子对照，未发布。")
    except ValidationError as error:
        parser.error(f"配对数据校验失败，错误数 {error.error_count()}，请检查字段、快照与分组")
    except (OSError, ValueError, KeyError) as error:
        parser.error(f"不能完成降级实验，请检查归档、源码或独立输出目录（{type(error).__name__}）")


if __name__ == "__main__":
    main()
