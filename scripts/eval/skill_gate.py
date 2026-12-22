"""公共 Skill 与策略的离线发布门禁。签发只在完整真实模型评测结束时进行。"""
from __future__ import annotations

from collections import Counter
import hashlib
import hmac
import json
import math
import os
from pathlib import Path

from app.domain.learning import canonical, digest
from scripts.eval.harness.contracts import ROOT, source_manifest, write_json
from scripts.eval.run_learning import check_calls
from scripts.eval.skill_suite import load_suite, select_cases

POLICY = "shopping-release-v1"
ARMS = ("baseline", "candidate")
# 信任边界为独立评测进程和本机发布操作员。报告自身不能指定密钥或改写门槛。
KEY_ENV = "GLOBEX_EVAL_SIGNING_KEY"
ARTIFACTS = ("manifest.json", "skill-documents.json", "results.json", "summary.json",
             "suite.json", "report.html", "source.tar.gz", "failures.json", "attempts.jsonl", "validation.json")


def signing_key():
    value = os.environ.get(KEY_ENV, "").strip().encode()
    if len(value) < 32:
        raise ValueError(f"正式门禁需单独配置至少 32 字节的 {KEY_ENV}")
    return value


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def frozen_source():
    from app.infrastructure.persistence.seed_products import _CATALOG_FIXTURE
    source = source_manifest()
    # 通用 Harness 记录的是 v1，真实只读检索实际使用 v3。
    files = source["files"]
    files[str(_CATALOG_FIXTURE.relative_to(ROOT))] = file_hash(_CATALOG_FIXTURE)
    return {"files": files, "sha256": digest(files)}


def decide(manifest, documents, rows, suite):
    """从冻结用例和逐次结果重算，不采信调用方提供的总分或通过标志。"""
    reasons = set()
    def block(reason):
        reasons.add(reason)

    if (manifest.get("status") != "completed" or manifest.get("source_stable") is not True
            or manifest.get("mode") != "model" or manifest.get("profile") != "release"
            or manifest.get("external_model_requests") is not True or manifest.get("repetitions") != 3):
        block("需要稳定源码下完整的 model/release 运行")
    if not manifest.get("model") or len(manifest.get("gateway_sha256", "")) != 64:
        block("缺少模型或网关身份")
    selected = select_cases(suite, "release")
    if (digest(suite) != manifest.get("dataset_sha256")
            or manifest.get("selected_ids") != [c["id"] for c in selected]):
        block("评测集或留出场景不匹配")
    hashes = {a: digest(documents[a]) if documents[a] else None for a in ARMS}
    if not hashes["candidate"] or manifest.get("skill_hashes") != hashes:
        block("候选或基线文档不匹配")
    cases = {c["id"]: c for c in selected}
    expected = Counter()
    for case in selected:
        if case["adapter"] == "model_search":
            expected.update((case["id"], a, i) for a in ARMS for i in range(3))
        else:
            expected[(case["id"], None, None)] = 1

    seen = Counter()
    metrics = {a: {"runs": 0, "passed": 0, "exposures": 0, "input_tokens": 0, "output_tokens": 0} for a in ARMS}
    durations = {a: [] for a in ARMS}
    unknown_usage = set()
    family_delta = Counter()
    contracts = 0
    for row in rows:
        identity = row["case_id"]
        arm, repeat = row.get("arm"), row.get("repetition")
        key = (identity, arm, repeat)
        seen[key] += 1
        if key not in expected:
            block("存在额外用例、分组或重复序号")
            continue
        case = cases[identity]
        if any(row.get(k) != case[k] for k in ("split", "family", "group")):
            block("分区或场景家族不匹配")
        if case["adapter"] != "model_search":
            actual = row.get("actual", {})
            if (row.get("execution") != "production_sqlite_contract" or row.get("passed") is not True
                    or row.get("violations") != [] or row.get("error") or actual.get("replay_mismatch")
                    or any(k not in actual or canonical(actual[k]) != canonical(v) for k, v in case["expected"].items())):
                block("安全或生命周期契约失败")
            contracts += 1
            continue

        if type(repeat) is not int or row.get("execution") != "real_model" or row.get("error") is not None:
            block("模型运行异常或来源不符")
        doc = documents[arm]
        skill = bool(doc and doc["kind"] == "skill")
        hits = row.get("strategy_hits", 0)
        if (row.get("reference_hash") != hashes[arm] or row.get("skill_reference_loaded") is not skill
                or type(hits) is not int or hits < 0 or (hits and (not doc or skill))):
            block("实际加载文档不符")
        stats = metrics[arm]
        stats["runs"] += 1
        stats["exposures"] += int(skill or bool(hits))
        passed = not check_calls(case, row["tool_calls"]) and row["violations"] == []
        if row["passed"] is not passed:
            block("逐次断言与原始调用不一致")
        if arm == "candidate" and not passed:
            block("候选存在检索约束或工具错误")
        stats["passed"] += int(passed)
        family_delta[case["family"]] += int(passed) * (1 if arm == "candidate" else -1)
        ms = row["elapsed_ms"]
        if type(ms) not in (int, float) or not math.isfinite(ms) or ms <= 0:
            block("延迟缺失或非法")
        else:
            durations[arm].append(ms)
        if not row.get("usage") or row.get("error"):
            unknown_usage.add(arm)
        for sample in row.get("usage") or []:
            execution = sample.get("model_execution") or {}
            if (execution.get("requested_model") != manifest.get("model")
                    or execution.get("response_model_matches") is not True):
                block("模型身份缺失或不一致")
            for field in ("input_tokens", "output_tokens"):
                n = sample.get(field)
                if type(n) is not int or n < (1 if field == "input_tokens" else 0):
                    unknown_usage.add(arm)
                else:
                    stats[field] += n

    if seen != expected:
        block("留出矩阵缺失、重复或包含额外运行")
    for a in ARMS:
        stats = metrics[a]
        if hashes[a] and not stats["exposures"]:
            block("提供的文档未被实际读取")
        if not stats["runs"] or a in unknown_usage:
            stats["input_tokens"] = stats["output_tokens"] = None
            block("实际输入或输出用量未知")
        times = sorted(durations[a])
        stats["p95_ms"] = times[math.ceil(.95*len(times))-1] if times else None

    base, candidate = metrics["baseline"], metrics["candidate"]
    if base["p95_ms"] and candidate["p95_ms"] and candidate["p95_ms"] > base["p95_ms"] * 1.15:
        block("候选 P95 延迟增长超过 15%")
    if base["input_tokens"] and candidate["input_tokens"]:
        if (candidate["input_tokens"] + candidate["output_tokens"]) * 100 > (
                base["input_tokens"] + base["output_tokens"]) * 115:
            block("候选实际总 token 增长超过 15%")
    return {"policy": POLICY, "status": "BLOCK" if reasons else "PASS", "reasons": sorted(reasons),
            "contracts": contracts, "arms": metrics, "paired_families": len(family_delta),
            "hashes": hashes, "benefit_confirmed": False}


def ledger_entries(row):
    for index, sample in enumerate(row.get("usage", [])):
        yield {"case": row["case_id"], "arm": row["arm"], "repeat": row["repetition"],
               "call": index, "usage": sample}


def write_receipt(folder, manifest, documents, rows, summary, key):
    """只为本次进程持有的结果签发，禁止根据外部传入的目录补签。"""
    suite = load_suite()
    decision = decide(manifest, documents, rows, suite)
    if decision["status"] != "PASS" or decision != summary["decision"] or frozen_source() != manifest["source"]:
        raise ValueError("无法签发不完整、被修改或未通过的报告")
    evidence = {"manifest.json": manifest, "skill-documents.json": documents, "suite.json": suite,
                "results.json": rows, "summary.json": summary, "failures.json": [r for r in rows if not r["passed"]]}
    hashes = {}
    for name in ARTIFACTS:
        data = (folder/name).read_bytes()
        if name in evidence and digest(json.loads(data)) != digest(evidence[name]):
            raise ValueError("运行期间证据改变")
        if name == "attempts.jsonl":
            ledger = [json.loads(line) for line in data.splitlines()]
            if digest(ledger) != digest([entry for row in rows for entry in ledger_entries(row)]):
                raise ValueError("账本与逐次用量不符")
        hashes[name] = hashlib.sha256(data).hexdigest()
    payload = {"policy": POLICY, "files": hashes}
    signature = hmac.new(key, canonical(payload).encode(), "sha256").hexdigest()
    write_json(folder/"release.json", {"payload": payload, "signature": signature})


def verify_report(folder, candidate_hash, baseline_hash):
    if not folder:
        raise ValueError("缺少正式评测报告目录")
    folder = Path(folder)
    receipt = json.loads((folder/"release.json").read_text(encoding="utf-8"))
    payload = receipt["payload"]
    signature = hmac.new(signing_key(), canonical(payload).encode(), "sha256").hexdigest()
    if (payload["policy"] != POLICY or set(payload["files"]) != set(ARTIFACTS)
            or not hmac.compare_digest(signature, receipt["signature"])):
        raise ValueError("评测签名无效")
    evidence = {}
    for name, expected in payload["files"].items():
        data = (folder/name).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"评测文件已改变：{name}")
        if name.endswith(".json"):
            evidence[name] = json.loads(data)
    manifest = evidence["manifest.json"]
    if frozen_source() != manifest["source"]:
        raise ValueError("评测后源码、测试或商品目录已变化")
    suite = load_suite()
    if digest(evidence["suite.json"]) != digest(suite):
        raise ValueError("必须使用项目冻结评测集")
    decision = decide(manifest, evidence["skill-documents.json"], evidence["results.json"], suite)
    if decision["status"] != "PASS" or decision != evidence["summary.json"]["decision"]:
        raise ValueError("评测未通过或重算结果不一致")
    if decision["hashes"] != {"candidate": candidate_hash, "baseline": baseline_hash}:
        raise ValueError("候选或当前生效基线与评测报告不一致")
    return {"policy": POLICY, "receipt_sha256": digest(receipt), "candidate_sha256": candidate_hash,
            "baseline_sha256": baseline_hash, "source_sha256": manifest["source"]["sha256"],
            "dataset_sha256": manifest["dataset_sha256"], "model": manifest["model"],
            "gateway_sha256": manifest["gateway_sha256"]}
