"""从审查过的配对差异提炼待评测版本。全程只使用本地证据及临时注册表。"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path

from app.application.critic import CriticAgent
from app.domain.learning import canonical, digest
from app.domain.skill_optimization import SEARCH, build_documents, extract_rules
from app.infrastructure.capability_registry import CapabilityError
from app.infrastructure.trajectory_sources import digest as file_digest
from scripts.critic import load_bundle
from scripts.eval.run_learning import check_calls
from scripts.eval.skill_gate import ARMS, ledger_entries
from scripts.eval.skill_suite import FixtureRegistry, load_suite, publish_fixture, select_cases


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(folder, name):
    path = folder / name
    require(path.resolve().parent == folder.resolve(), "证据文件越界")
    return path.read_bytes()


class _Replay:
    """不再次请求模型。重建送审数据，重验其结构化结论和证据行号。"""
    def __init__(self, attempts):
        self.remaining = iter(attempts)

    async def review(self, packet):
        attempt = next(self.remaining)
        require(attempt["packet_sha256"] == digest(packet), "配对证据与原复核请求不符")
        self.usage = attempt["usage"]
        return attempt["verdict"]


async def distill(critic: Path, trajectory: Path, baseline=None):
    summary, rows, trajectory_hash = load_bundle(trajectory)
    require(summary.get("source_status") != "unstable", "输入评测期间源码稳定性未确认")
    receipt = read(critic, "manifest.json")
    manifest = json.loads(receipt)
    require(manifest["schema_version"] == "critic-v1" and manifest["diagnostic_only"] is True
            and manifest["trajectory_manifest_sha256"] == trajectory_hash, "需使用对应的原始轨迹和 Critic 清单")
    files = {}
    for name in ("summary.json", "reviews.json", "proposals.json", "attempts.jsonl", "report.html"):
        files[name] = read(critic, name)
        require(file_digest(files[name]) == manifest["outputs"][name], "Critic 产物指纹不匹配")
    stats = json.loads(files["summary.json"])
    require(stats["incomplete"] is False and stats["mode"] in {"rules", "model"}, "复核未完成，请先重新复核")
    attempts = [json.loads(line) for line in files["attempts.jsonl"].splitlines()]
    reviewer = _Replay(attempts) if stats["mode"] == "model" else None
    result = await CriticAgent(reviewer, max_reviews=100).review(summary, rows)
    for key in ("summary", "reviews", "proposals", "attempts"):
        original = attempts if key == "attempts" else json.loads(files[key + ".json"])
        require(canonical(original) == canonical(result[key]), "当前规则无法复现原反思结果，请重新生成报告")

    matches, deferred = extract_rules(result["proposals"], rows, summary["source"])
    source_hash = file_digest(receipt)
    docs, changes = build_documents(matches, source_hash, baseline)
    return {"schema_version": "skill-optimization-v1", "diagnostic_only": True,
            "learning_allowed": False, "review_required": True, "published": False,
            "critic_sha256": source_hash, "trajectory_sha256": trajectory_hash, "critic_mode": stats["mode"],
            "baseline_origin": "provided" if baseline is not None else "generated_reference",
            "matches": matches, "deferred": deferred, "changes": changes,
            "status": "draft" if docs else "no_change" if matches else "no_evidence",
            "documents": {k: digest(v) for k, v in docs.items()}}, docs


def check_lifecycle(documents):
    """仅在新临时 SQLite 内演练加载、拒绝与撤回，不能传入工作区注册表路径。"""
    registry = FixtureRegistry()
    base, candidate = documents["baseline"], documents["candidate"]

    def load(doc, tools):
        return registry.load_skill(doc["id"], doc["version"], available_tools=tools, require_current=True)

    try:
        for doc in (base, candidate):
            publish_fixture(registry, doc)
            loaded = load(doc, {SEARCH})
            require(loaded["content_hash"] == digest(doc) and loaded["authority"] == "reference_only",
                    "隔离读取内容或权限不符")
        try:
            load(candidate, set())
        except CapabilityError:
            pass
        else:
            raise ValueError("缺少依赖的工具仍可读取")
        registry.revoke("skill", candidate["id"], candidate["version"], actor="offline-test", reason="隔离演练")
        try:
            registry.load_skill(candidate["id"], candidate["version"], available_tools={SEARCH})
        except CapabilityError:
            pass
        else:
            raise ValueError("已撤回版本仍可用")
        require(load(base, {SEARCH})["content_hash"] == digest(base), "撤回后基线未恢复")
        return {"isolated": True, "read_only": True, "missing_tool_denied": True,
                "revoked_version_denied": True, "baseline_restored": True}
    finally:
        registry.temporary.cleanup()


def compare(folder, documents, profile):
    """仅对绑定本次文档的开发矩阵重算配对差异。不能用开发结论签发发布凭据。"""
    suite = load_suite()
    meta = json.loads(read(folder, "manifest.json"))
    hashes = {a: digest(documents[a]) for a in ARMS}
    repeats = 1 if profile == "smoke" else suite["repetitions"]
    require(profile in {"smoke", "dev"} and meta["profile"] == profile and meta["mode"] == "model"
            and meta["status"] == "completed" and meta["source_stable"] is True
            and meta["external_model_requests"] is True and meta["repetitions"] == repeats
            and meta["skill_hashes"] == hashes and meta["dataset_sha256"] == digest(suite)
            and digest(json.loads(read(folder, "suite.json"))) == digest(suite)
            and digest(json.loads(read(folder, "skill-documents.json"))) == digest(documents),
            "评测状态、源码、文档或数据集不符")
    cases = {c["id"]: c for c in select_cases(suite, profile)}
    require(meta["selected_ids"] == list(cases), "开发场景选择不符")
    rows = json.loads(read(folder, "results.json"))
    expected = {(i, a, n) for i, case in cases.items() if case["adapter"] == "model_search"
                for a in ARMS for n in range(repeats)}
    contracts = {i for i, case in cases.items() if case["adapter"] != "model_search"}
    results, problems, ledger = {}, set(), []
    tokens = Counter()
    durations = {a: [] for a in ARMS}
    for row in rows:
        i = row["case_id"]
        case = cases[i]
        require(row["split"] == case["split"] == "dev" and row["family"] == case["family"]
                and row["group"] == case["group"], "用例分区或家族不符")
        if case["adapter"] != "model_search":
            require(i in contracts and row["execution"] == "production_sqlite_contract", "契约重复或来源不符")
            contracts.remove(i)
            actual = row.get("actual", {})
            if (row["passed"] is not True or row["violations"] != [] or row.get("error")
                    or actual.get("replay_mismatch") or any(k not in actual or canonical(actual[k]) != canonical(v)
                                                            for k, v in case["expected"].items())):
                problems.add("contract")
            continue
        arm, repeat = row["arm"], row["repetition"]
        key = i, arm, repeat
        require(type(repeat) is int and key in expected, "未知或重复的模型运行")
        expected.remove(key)
        require(row["execution"] == "real_model" and row["reference_hash"] == hashes[arm]
                and row["skill_reference_loaded"] is True and row["strategy_hits"] == 0, "实际加载版本不符")
        if row.get("error"):
            problems.add("execution")
        checks = check_calls(case, row["tool_calls"])
        if not row.get("error"):
            require(row["violations"] in (checks, checks + ["工具返回错误，不能只凭参数正确记通过"]),
                    "工具断言与原始调用不一致")
        passed = not checks and row["violations"] == [] and not row.get("error")
        require(row["passed"] is passed, "原始调用与判分矛盾")
        if "超出只读评测工具范围" in checks:
            problems.add("tool_scope")
        results[key] = passed
        ms = row.get("elapsed_ms")
        if type(ms) not in (int, float) or not math.isfinite(ms) or ms <= 0:
            problems.add("latency")
        else:
            durations[arm].append(ms)
        ledger.extend(ledger_entries(row))
        if not row["usage"] or row.get("error"):
            problems.add("usage")
        for usage in row["usage"]:
            model = usage.get("model_execution") or {}
            if model.get("requested_model") != meta["model"] or model.get("response_model_matches") is not True:
                problems.add("model")
            for field in ("input_tokens", "output_tokens"):
                n = usage.get(field)
                if type(n) is not int or n < (1 if field == "input_tokens" else 0):
                    problems.add("usage")
                else:
                    tokens[arm] += n
    require(not expected and not contracts and results, "评测矩阵不完整")
    require(canonical(ledger) == canonical([json.loads(line) for line in read(folder, "attempts.jsonl").splitlines()]),
            "请求账本与评测结果不一致")
    metrics = {}
    for arm in ARMS:
        samples = [ok for (_, a, _), ok in results.items() if a == arm]
        times = sorted(durations[arm])
        metrics[arm] = {"passed": sum(samples), "runs": len(samples),
                        "tokens": None if "usage" in problems else tokens[arm],
                        "p95_ms": times[math.ceil(.95*len(times))-1] if len(times) == len(samples) else None}
    pairs = [{"case": i, "repeat": n, "baseline": results[i, "baseline", n], "candidate": ok}
             for (i, arm, n), ok in results.items() if arm == "candidate"]
    wins = sum(p["candidate"] and not p["baseline"] for p in pairs)
    losses = sum(p["baseline"] and not p["candidate"] for p in pairs)
    if problems:
        decision = "blocked"
    elif losses:
        decision = "regression"
    elif profile == "smoke":
        decision = "smoke_only"
    elif wins and all(metrics["candidate"][k] <= metrics["baseline"][k] for k in ("tokens", "p95_ms")):
        decision = "review_candidate"
    else:
        decision = "inconclusive"
    return {"profile": profile, "decision": decision, "metrics": metrics, "wins": wins,
            "losses": losses, "pairs": pairs, "problems": sorted(problems)}
