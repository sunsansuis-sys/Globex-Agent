"""资源策略灰度的分桶、发布前证据核对和阶段门禁。不会自行发布。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import math
import re

from app.application.harness.parallel_learning import p95
from app.application.harness.resource_learning import CONTEXTS, binding, digest, load_shadow

STEPS = (500, 1000, 2500, 5000)
MIN_BUYERS = 20
MAX_TURNS = 4000
MAX_AGE = 86400


@dataclass(frozen=True)
class CanaryPolicy:
    experiment: str = ""
    context: str = "normal_busy"
    release: str = ""

    def __post_init__(self):
        if self.context not in CONTEXTS:
            raise ValueError("灰度实验分组无效")
        if self.experiment or self.release:
            if (not re.fullmatch("[a-z0-9][a-z0-9_-]{2,47}", self.experiment)
                    or not re.fullmatch("[a-f0-9]{64}", self.release)):
                raise ValueError("灰度实验需要实验标识和发布证据指纹")


def cohort(salt, experiment, buyer):
    """同一实验跨进程、跨会话使用相同买家桶，独立于阶段版本。"""
    key = hmac.new(salt, (experiment+"\0"+buyer).encode(), sha256).hexdigest()
    return key, int(key[:16], 16) % 10000


def release_fingerprint(directory):
    return digest({name: sha256((directory/name).read_bytes()).hexdigest()
                   for name in ("manifest.json", "results.json", "attempts.jsonl")})


def verify_release(directory, settings):
    """重算当前服务的 Harness 留出门禁。资源候选另由独立配对账本核验。"""
    from scripts.eval.harness.contracts import load_suite, source_manifest
    from scripts.eval.harness.metrics import summarize

    suite = load_suite()
    manifest = json.loads((directory/"manifest.json").read_bytes())
    profile = suite["profiles"]["release"]
    names = manifest["strategies"]
    if (manifest["profile"] != "release" or manifest["status"] != "completed"
            or manifest["source_stable"] is not True or manifest["contracts"]["passed"] is not True
            or not manifest["contracts"].get("passed_count")
            or manifest["source"] != source_manifest()
            or manifest["model"] != settings.llm_model
            or manifest["gateway_sha256"] != binding(settings)["gateway_sha256"]
            or manifest["dataset_sha256"] != suite["_dataset_sha256"]
            or manifest["suite_sha256"] != suite["_suite_sha256"]
            or manifest["cases"] != profile["cases"] or manifest["repetitions"] != profile["repetitions"]
            or any(manifest[k] != suite[k] for k in ("gates","pricing","runtime"))
            or len(names) != 2 or names[0] != "current" or names[1] == "current"
            or manifest["policy_overrides"] != {n:suite["strategies"][n]["overrides"] for n in names}
            or any(getattr(settings,k) != v for k,v in manifest["policy_overrides"][names[1]].items())):
        raise ValueError("发布证据与当前源码、模型、策略或留出集不符")
    rows = json.loads((directory/"results.json").read_bytes())
    if any(r.get("error") or r.get("passed") is not True or not r.get("usage")
           or not r.get("checks") or not all(r["checks"].values()) for r in rows):
        raise ValueError("存在未成功或未结算的模型场景")
    ledger = defaultdict(list)
    with (directory/"attempts.jsonl").open(encoding="utf8") as stream:
        for line in stream:
            row = json.loads(line)
            ledger[row["case_id"],row["strategy"],row["repetition"]].append(row["sample"])
    if not ledger or any(ledger.pop((r["case_id"],r["strategy"],r["repetition"]), []) != r["usage"]
                         for r in rows) or ledger:
        raise ValueError("模型请求账本不完整")
    report = summarize(manifest, rows)
    if (not report["matrix_complete"] or report["failure_count"]
            or report["gates"][names[1]]["status"] != "BENEFIT_VERIFIED"):
        raise ValueError("真实留出收益门禁未通过")


def approved_contract(settings):
    policy = settings.policy_canary
    if (settings.identity_mode != "hmac" or not settings.output_guard_enabled
            or settings.resource_policy.mode != "enforce" or settings.resource_policy.memory.mode != "enforce"
            or settings.latency_policy.mode != "enforce" or not settings.latency_policy.parallel_enabled
            or not settings.latency_policy.adaptive_parallel):
        raise ValueError("需要签名身份、输出审核和已启用的资源及并行控制器")
    study = load_shadow(settings)
    if (study.get("execution") != "controlled_replay"
            or study["groups"][policy.context]["recommendation"] != "parallel"):
        raise ValueError("仅允许独立受控回放通过的并行额度候选")
    folder = settings.data_dir.resolve() / "policy_releases" / policy.release
    if (folder.resolve() != folder or any((folder/n).resolve() != folder/n
            for n in ("manifest.json","results.json","attempts.jsonl"))
            or release_fingerprint(folder) != policy.release):
        raise ValueError("发布证据指纹无效")
    verify_release(folder, settings)
    if release_fingerprint(folder) != policy.release:
        raise ValueError("复核期间证据发生变化")
    return digest(dict(version=1, study=study["study_sha256"], release=policy.release,
                       context=policy.context, binding=binding(settings)))


def describe(rows):
    # 独立买家用于分流偏差和样本量检查，线上运行指标按回合统计。
    users = {r["subject"] for r in rows}
    pending = sum(r["status"] is None for r in rows)
    done = [r for r in rows if r["status"] is not None]
    completed = [r for r in done if r["status"] != "cancelled"]
    success = [r for r in completed if r["status"] == "success"]
    n = len(completed)
    return dict(buyers=len(users), turns=len(rows), pending=pending, completed=n,
                valid_buyers=len({r["subject"] for r in completed}),
                cancelled=len(done)-n, success=len(success),
                error_rate=sum(r["status"]=="error" for r in completed)/n if n else None,
                degraded_rate=sum(r["status"]=="degraded" for r in completed)/n if n else None,
                p95_ms=p95([r["elapsed"] for r in success]) if len(success)>=8 else None,
                mean_tokens=(sum(r["tokens"] for r in completed)/n
                             if n and all(r["tokens"] is not None for r in completed) else None),
                limited=sum(r["limited"] for r in completed))


def compare(rows, bps):
    a, b = (describe([r for r in rows if r["arm"] == arm]) for arm in ("A","B"))
    n = a["buyers"] + b["buyers"]
    fraction = bps/10000
    actual = b["buyers"]/n if n else None
    blocked, trips = [], []
    if not bps or min(a["valid_buyers"], b["valid_buyers"]) < MIN_BUYERS:
        blocked.append("insufficient")
    if a["pending"] or b["pending"]:
        blocked.append("pending")
    if bps and n*fraction >= 10 and abs(b["buyers"]-n*fraction) > 3.5*math.sqrt(n*fraction*(1-fraction)):
        trips.append("imbalance")
    if any(m["p95_ms"] is None or m["mean_tokens"] is None for m in (a,b)):
        blocked.append("unknown")
    if min(a["completed"], b["completed"]) >= MIN_BUYERS:
        for k, tolerance in (("error_rate",.05), ("degraded_rate",.10)):
            if b[k] >= a[k]+tolerance:
                trips.append(k)
        for k, ratio, delta in (("p95_ms",.20,20),("mean_tokens",.10,16)):
            if None not in (a[k],b[k]) and b[k] >= a[k]+max(a[k]*ratio,delta):
                trips.append(k)
        if b["cancelled"]/b["turns"] >= a["cancelled"]/a["turns"]+.10:
            trips.append("cancelled")
    if not b["limited"]:
        blocked.append("no_effect")
    return dict(A=a,B=b,actual=actual,blocked=blocked,trips=trips,benefit_confirmed=False)
