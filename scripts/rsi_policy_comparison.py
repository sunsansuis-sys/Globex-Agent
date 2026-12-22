"""复用旧的合成矩阵复核四种回答收尾策略。仅输出离线对照，不修改运行规则。"""
import argparse
import json
from pathlib import Path
from app.application.harness import degradation_archive
from app.application.harness.degradation_learning import Study, compare, digest
from app.application.harness.degradation_policy import CURRENT, KINDS, Rule

ALTERNATIVES = [
    ("完整回答优先", 75, 100, "证据全部核实，且剩余时间较紧时才改成简答。"),
    ("证据优先", 100, 100, "保持原时间阈值，要求先核实全部证据。"),
    ("平衡简答", 125, 50, "至少核实一半证据，适当提前改成简答。"),
    ("提前收尾", 150, 0, "时间稍紧就尝试简答，重点检查是否因此损失回答质量。"),
]


def generate(folder):
    report = degradation_archive.verify(folder)
    study = Study.model_validate(json.loads((folder/"matrix.json").read_bytes()))
    if study.execution != "synthetic" or report["matrix_sha256"] != digest(study.model_dump()):
        raise ValueError("请使用已核实的合成回放矩阵")
    rows = []
    for name, pressure, coverage, note in ALTERNATIVES:
        rule = Rule(pressure, coverage)
        for kind in KINDS:
            records = [r for r in study.rows if r.split == "holdout" and r.kind == kind]
            result = compare(records, CURRENT, rule)
            rows.append(dict(name=name, kind=kind, pressure=pressure, coverage=coverage,
                             note=note, count=result["count"], families=result["families"],
                             saved=result["saved"]["tokens"], latency=result["saved"]["complete_p95_ms"],
                             losses=result["completion_losses"], harm=result["harmed_vs_normal"],
                             blocked=result["blocked"]))
    # 固定预计耗时，直接使用工程内收尾规则，单步试算不计入留出集。
    examples = []
    for work in (0, 750, 1000, 1250, 1500, 1750):
        for verified in (1, 2, 3, 4):
            inputs = dict(work_ms=work, answer_ms=1000, retrieval_ms=800, verified=verified, requested=4)
            choices = {name: Rule(p, c).action(**inputs) for name, p, c, _ in ALTERNATIVES}
            examples.append(dict(**inputs, baseline=CURRENT.action(**inputs), choices=choices))
    return dict(matrix=report["matrix_sha256"], simulated=True, published=False, rows=rows,
                examples=examples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = generate(args.folder)
    with args.output.open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    for row in report["rows"]:
        print(row["name"], row["kind"], row["count"], row["saved"], row["losses"], row["blocked"])
