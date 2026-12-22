"""开发用离线收益验证。用已知的检索故障和规则响应替身检查闭环，不能评判真实模型质量。"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from app.application import rsi_experiment as experiment
from app.domain.learning import canonical
from app.domain.skill_optimization import RULES
from app.infrastructure.rsi_store import RSIStore
from scripts import meta_optimizer, skill_optimizer, trajectory
from scripts.eval import skill_gate as gate
from scripts.eval.harness.contracts import assert_output_path, digest, source_manifest, write_json
from scripts.eval.run_learning import check_calls
from scripts.eval.skill_suite import load_suite, select_cases
from tests.test_critic import fixture
from tests.test_meta_optimizer import sequence
from tests.test_rsi_experiment import fake, load, save


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def traces(tmp):
    fixture(tmp)
    source = tmp/"source"
    suite, rows = load(source/"suite.json"), load(source/"results.json")
    folders = []
    for key, value in [("ship_to", "CA"), ("target_currency", "CAD"), ("price_max_major", 12),
                       ("required_material_tags", ["wool"]), ("excluded_material_tags", ["cotton"]),
                       ("product_id", "demo")]:
        suite["cases"][0]["expected"] = {key: value}
        rows[0]["tool_calls"][0]["args"] = {key: value}
        rows[1]["violations"] = [key+" 未保持本轮要求"]
        save(source/"suite.json", suite)
        save(source/"results.json", rows)
        folders.append(tmp/key)
        trajectory.generate(folders[-1], manifest=source/"manifest.json")
    return folders


def inject(mp):
    calls = fake(mp, *(["tie"]*6))
    matrix = skill_optimizer.evaluate
    cases = {c["id"]: c for c in select_cases(load_suite(), "dev")}

    async def evaluate(work, profile):
        await matrix(work, profile)
        folder = work/"evaluation"
        rows = load(folder/"results.json")
        ledger = []
        for row in rows:
            if "arm" not in row:
                continue
            case = cases[row["case_id"]]
            body = calls[-1][row["arm"]]["body"]
            key = {"expression": "ship_to", "revision": "target_currency"}.get(case["group"])
            # 对两臂采用相同的缺参故障，生成完整操作和例外说明才消除。G5 模拟部分遗忘。
            if key:
                fault = len(calls) == 5 and key == "ship_to" and row["repetition"] == 0
                if fault or not all(text in body for text in RULES[key]):
                    row["tool_calls"][0]["args"][key] = "INVALID"
            if len(calls) == 5 and row["arm"] == "candidate":
                row["usage"][0]["input_tokens"] += 3
                row["elapsed_ms"] += 4
            row["violations"] = check_calls(case, row["tool_calls"])
            row["passed"] = not row["violations"]
            ledger.extend(gate.ledger_entries(row))
        save(folder/"results.json", rows)
        (folder/"attempts.jsonl").write_text("".join(canonical(v)+"\n" for v in ledger), encoding="utf8")

    mp.setattr(skill_optimizer, "evaluate", evaluate)
    return calls


async def study(tmp, out, mp):
    mp.setenv("LLM_MODEL", "unit")
    mp.setenv("LLM_BASE_URL", "unit-gateway")
    calls = inject(mp)
    root = tmp/"series/trial"
    plan = await experiment.prepare(root, traces(tmp), "dev")
    write_json(out/"lineage.json", plan["lineage"])
    for limit, reason, count in [({"max_stagnant": 2}, "stagnant", 4), ({"stop_on_regression": True}, "regression", 5)]:
        for _ in range(2):
            view = await experiment.measure(root, "dev", remaining=True, **limit)
            require(view.get("stop_reason") == reason and len(calls) == count, "重启越过停止点")
        write_json(out/(reason+".json"), view["outcomes"])

    final = await experiment.measure(root, "dev")
    result = await experiment.outcomes(root)
    write_json(out/"outcomes.json", result)
    rows = result["rounds"]
    require(len(calls) == 6 and final == await experiment.verify(root), "回放不一致")
    require([r["state"] for r in rows] == ["discovery", "discovery", "stagnant", "stagnant",
                                         "regression", "restored"], "进展归类错误")
    require(rows[2]["repeated"] == rows[1]["wins"] and rows[4]["hidden"] == rows[5]["restored"] > 0
            and rows[4]["losses"] == 0 and result["active"] == result["discovered"], "历史保留错误")
    require(result["tokens"] == final["total_tokens"] and result["calls"] == final["calls"], "资源账不符")
    write_json(out/"series.json", await experiment.catalog(root.parent))
    return result


async def adaptive(tmp, out, mp):
    """不给第二轮指定规则。先诱发新遗漏，再检查反思是否从本轮失败提取正确修复。"""
    calls = sequence(mp, "tie", "tie", "tie")
    matrix = skill_optimizer.evaluate

    async def evaluate(work, profile):
        await matrix(work, profile)
        path = work/"evaluation/results.json"
        rows = load(path)
        for row in rows:
            if "arm" not in row:
                continue
            body = calls[-1][row["arm"]]["body"]
            # 一个措辞组在预算规则下漏检，另一组缺少强制检索说明时始终漏检。
            missed = ((row["group"] == "expression" and all(v in body for v in RULES["price_max_major"]))
                      or row["group"] == "revision")
            if missed and not all(v in body for v in RULES["missing_search"]):
                row.update(tool_calls=[], passed=False, violations=["未实际执行检索"])
        save(path, rows)

    mp.setattr(skill_optimizer, "evaluate", evaluate)
    root = tmp/"adaptive/trial"
    run = await meta_optimizer.generate(root, trajectory_dir=fixture(tmp), evaluate="dev", max_rounds=3)
    steps = [{k: r.get(k) for k in ("checks", "decision", "outcome")} for r in run["rounds"]]
    write_json(out/"adaptive.json", steps)
    require(run == await meta_optimizer.verify(root) and not run["published"], "反馈重放不一致")
    require([s["checks"] for s in steps] == [["price_max_major"], ["missing_search"]]
            and steps[0]["decision"] == "retry" and run["decision"] == "review_candidate"
            and steps[1]["outcome"]["new"] > 0 and not steps[1]["outcome"]["missing"],
            "未能根据新失败自主调整方向")
    dashboard = await asyncio.to_thread(RSIStore(root.parent, tmp/"data").dashboard)
    require(len(dashboard["runs"]) == 1, "管理页未识别反馈实验")
    write_json(out/"dashboard.json", dashboard)
    return dict(decision=run["decision"], evaluated=len(calls), new=steps[1]["outcome"]["new"])


async def feedback(tmp, out, mp):
    # 两次失败给出同一改进方向，应在第三轮调用评测前识别相同内容。
    calls = sequence(mp, "loss", "loss")
    root = tmp/"meta/trial"
    run = await meta_optimizer.generate(root, trajectory_dir=fixture(tmp), evaluate="dev", max_rounds=5)
    require(run["decision"] == "repeat" and len(calls) == 2 and run == await meta_optimizer.verify(root),
            "重复内容未及时终止")
    write_json(out/"repeat.json", [{k: r.get(k) for k in ("checks", "content_sha256", "decision", "outcome")}
                                  for r in run["rounds"]])
    return dict(decision=run["decision"], rounds=len(run["rounds"]), evaluated=len(calls))


async def run(output):
    out = assert_output_path(output)
    out.mkdir(parents=True, exist_ok=False)
    source = source_manifest()
    script = digest(Path(__file__).read_bytes())
    write_json(out/"fingerprint.json", dict(source=source, script=script))

    def forbidden(*args, **kwargs):
        raise AssertionError("禁止访问真实评测")

    try:
        with TemporaryDirectory(prefix="rsi-outcomes-") as folder, patch.object(skill_optimizer, "evaluate", forbidden):
            root = Path(folder).resolve()
            with pytest.MonkeyPatch.context() as mp:
                result = await study(root, out, mp)
            sub = root/"adaptive"
            sub.mkdir()
            with pytest.MonkeyPatch.context() as mp:
                adapted = await adaptive(sub, out, mp)
            sub = root/"feedback"
            sub.mkdir()
            with pytest.MonkeyPatch.context() as mp:
                repeat = await feedback(sub, out, mp)
        require(source == source_manifest() and script == digest(Path(__file__).read_bytes()), "源码变化")
        summary = dict(synthetic=True, real_model=False, source=source["sha256"], repeat=repeat, adaptive=adapted,
                       **{k: v for k, v in result.items() if k != "rounds"})
        write_json(out/"summary.json", summary)
        print(canonical(summary))
    except BaseException as exc:
        write_json(out/"failure.json", dict(synthetic=True, error=type(exc).__name__, published=False))
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
