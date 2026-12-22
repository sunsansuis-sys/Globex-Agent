"""策略再学习与回滚的隔离演练，仅使用合成场景及独立调度器。"""
import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from app.application.harness.policy_drift import DriftPolicy, PolicyDrift
from app.application.harness.policy_retraining import Retraining, prepare
from app.application.harness.resource_learning import Study, digest, train
from app.infrastructure.memory_pressure import MIB, MemoryScheduler
from app.infrastructure.operational_metrics import MetricsRegistry
from scripts.eval.harness.contracts import assert_output_path, source_manifest, write_json
from scripts.eval.resource_learning import LATENCY, RESOURCE, demo, replay


async def run(output, fault=False):
    out = assert_output_path(output)
    out.mkdir(parents=True)
    source = source_manifest()
    write_json(out/"source.json", source)
    with (out/"decisions.jsonl").open("x", encoding="utf8") as log:
        study = await demo(log)
    if fault:
        data = study.model_dump()
        target = next(b for b in data["batches"] if b["split"] == "holdout")
        target["arms"]["joint"]["turns"][0]["quality"] = 90
        study = Study.model_validate(data)
    raw = study.model_dump_json().encode()
    pin = sha256(raw).hexdigest()
    (out/(pin+".json")).write_bytes(raw)
    frozen = train(study)
    write_json(out/"frozen.json", frozen)
    expected = {k:getattr(study,k) for k in ("model_sha256","gateway_sha256","policy_sha256")}
    metrics = MetricsRegistry()
    drift = PolicyDrift(DriftPolicy(True, 16), LATENCY.parallel_limits)
    changes = []
    lifecycle = SimpleNamespace(policy=RESOURCE, _busy={}, apply_limits=changes.append)
    memory = MemoryScheduler(lifecycle, metrics, LATENCY)

    def fit():
        result = prepare(out, (pin,), "", expected, execution="synthetic")
        assert result["frozen_sha256"] == digest(frozen)
        write_json(out/"candidate.json", result)
        return result

    cycle = memory.retraining = Retraining(drift, None, fit)
    views = []

    def capture(label):
        memory.sample(50*MIB)
        state = memory.snapshot()
        report = state["retraining"]
        report.pop("ticket", None)
        assert changes[-1] == memory._limits(0) and not metrics.parallel_governor._memory_caps
        views.append(dict(label=label, policy_drift=drift.snapshot(), memory=state))
        return report["phase"]

    def window(ms, label):
        for _ in range(16):
            row = dict(status="success", elapsed_ms=ms, usage_complete=True, input_tokens=130, output_tokens=40,
                       latency=dict(allocation=dict(kind="lookup"), parallel_control=dict(profile="current",
                           decisions=[dict(turns=1, waiting=0, observe=False, reason="admitted")])))
            drift.record(row)
            print(json.dumps(row), file=turns)
        return capture(label)

    with (out/"turns.jsonl").open("x", encoding="utf8") as turns, (out/"replay.jsonl").open("x", encoding="utf8") as log:
        assert window(100, "建立基线") == "armed"
        assert window(160, "首次超限") == "armed"
        assert window(160, "自动训练") == "training"
        await asyncio.gather(cycle._job, return_exceptions=True)
        if fault:
            assert capture("质量拦截") == "blocked"
            assert cycle.snapshot()["reasons"] == ["quality_loss"] and memory.learning is None
        else:
            assert capture("等待恢复") == "waiting"
            assert window(100, "恢复观察") == "waiting"
            assert window(100, "影子建议") == "shadow"
            choice = memory.learning["groups"]["normal_low"]["recommendation"]
            await replay("normal_low", choice, 12, log, memory.learning)
            assert window(160, "再次超限") == "shadow"
            assert window(160, "自动回滚") == "rolled_back"
            assert memory.learning is None and "advice" not in memory.snapshot()["history"][-1]
            await replay("normal_low", "current", 12, log)
    write_json(out/"projections.json", views)
    summary = dict(views[-1]["memory"]["retraining"], source=source["sha256"], simulated=True,
                   frozen_sha256=digest(frozen), study_sha256=pin, execution_limits_unchanged=True)
    await cycle.stop()
    if source_manifest() != source:
        raise ValueError("源码已变化")
    write_json(out/"summary.json", summary)
    print(summary["phase"], summary["reasons"], summary["runs"], summary["rollbacks"])
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--fault", action="store_true", help="仅在留出集注入单场景质量下降")
    args = parser.parse_args()
    asyncio.run(run(args.output, args.fault))
