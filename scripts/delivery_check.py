"""离线核验部署准备情况。只读当前进程显式环境，不加载 .env，不启动或发布服务。"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from urllib.parse import urlsplit
import yaml
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.runtime_version import app_source_fingerprint

ROOT=Path(__file__).resolve().parents[1]
# 仅用于固定本地工作负载的回归诊断，不能用作生产 SLO。
P95_MS={1:800,4:2100,8:2600}


def deployment(env):
    compose=yaml.safe_load((ROOT/"docker/docker-compose.yaml").read_bytes())["services"]
    services=[compose["app"],compose["worker"]]
    identity=env.get("IDENTITY_HMAC_SECRET","")
    data=Path(env["DATA_DIR"]) if env.get("DATA_DIR") else None
    gateway=urlsplit(env.get("LLM_BASE_URL",""))
    try:
        IdentityPolicy.parse_revocations(env.get("IDENTITY_REVOKED_THROUGH",""))
        revocations_valid = True
    except ValueError:
        revocations_valid = False
    try:
        redis = urlsplit(env.get("REDIS_URL",""))
        redis_valid = redis.scheme in ("redis","rediss") and bool(redis.hostname) and redis.port != 0
    except ValueError:
        redis_valid = False
    return {
        "catalog_packaged": (ROOT/"data/catalog-v3.jsonl").is_file() and
                            "COPY data/catalog-v3.jsonl ./catalog/" in (ROOT/"Dockerfile").read_text(encoding="utf8"),
        "readiness_probe": "/readyz" in str(compose["app"].get("healthcheck",{})) and
                           "127.0.0.1:8000/readyz" in (ROOT/"start-all.ps1").read_text(encoding="utf-8-sig"),
        "shared_volume": all("app-data:/app/data" in s["volumes"] and s["environment"]["DATA_DIR"]=="/app/data"
                             for s in services),
        "local_store_ports": all(str(port).startswith("127.0.0.1:") for name in ("redis","qdrant")
                                 for port in compose[name].get("ports",[])),
        "revocations_valid": revocations_valid,
        "owner_binding": env.get("SESSION_OWNER_BINDING","1")=="1" and env.get("IDENTITY_MODE")=="hmac",
        "identity_configured": len(identity.strip().encode())>=32,
        "metrics_reader": bool(env.get("METRICS_READER_BUYERS","").strip(" ,")),
        "data_directory": bool(data and data.is_absolute() and data.is_dir() and os.access(data,os.R_OK|os.W_OK)),
        "queue_configured": env.get("QUEUE_ENABLED","1")=="0" or (
            env.get("QUEUE_ENABLED","1")=="1" and redis_valid),
        "model_configured": bool(gateway.scheme=="https" and gateway.hostname and
                                  not gateway.hostname.endswith(".invalid") and env.get("LLM_API_KEY","").strip()),
    }


def load_check(data):
    workload=hashlib.sha256((ROOT/"scripts/delivery_drill.py").read_bytes()).hexdigest()
    if (data.get("source")!=app_source_fingerprint() or data.get("workload")!=workload
            or data.get("external_model") is not False or data.get("cost_usd") is not None):
        return False
    stages=data["stages"]
    if [s["concurrency"] for s in stages]!=list(P95_MS):
        return False
    for s in stages:
        rows=s["rows"]
        if (s["unexpected"] or s["active_after"] or s["requests"]!=16 or s["calls"]!=16
                or s["peak"]!=s["concurrency"] or s["success"]!=14
                or not 0<s["heap_peak_bytes"]<=8*1024*1024 or [r["id"] for r in rows]!=list(range(16))):
            return False
        for r in rows:
            ok=r["id"]%8!=7
            if (r["expected"] is not True or r["ok"] is not ok or not math.isfinite(r["ms"]) or r["ms"]<=0
                    or r["terminal"]!=("RUN_FINISHED" if ok else "RUN_ERROR")):
                return False
        # 每档 16 次，最近秩 P95 即最大值。
        if (max(r["ms"] for r in rows)!=s["all_p95"] or
                max(r["ms"] for r in rows if r["ok"])!=s["success_p95"] or
                s["all_p95"]>P95_MS[s["concurrency"]]):
            return False
    return True


def buyer_check(report):
    """只认同版、完整且含原始卡片判定的任务集。任何误荐或遗漏均须人工复核。"""
    from scripts.eval.buyer_acceptance import CASES
    suite = hashlib.sha256((ROOT/"scripts/eval/buyer_acceptance.py").read_bytes()).hexdigest()
    if report.get("suite") != suite or report.get("source") != app_source_fingerprint():
        return False
    if not report.get("model"):
        return False
    for mode in ("default", "semantic"):
        rows = report.get(mode, {}).get("rows", [])
        if len(rows) != len(CASES):
            return False
        for row, (key, _, expected, _) in zip(rows, CASES, strict=True):
            if (row["case"] != key or row["expected"] != expected or row["passed"] is not True
                    or row["wrong"] is not False or row["missed"] is not False
                    or row["budget_violation"] is not False or bool(row["ids"]) != bool(expected)
                    or row["kinds"] != [expected]*len(row["ids"])):
                return False
    return True


def repeated_load(paths):
    if len(paths) != 3:
        return False
    raw = [p.read_bytes() for p in paths]
    return len(set(raw)) == 3 and all(load_check(json.loads(data)) for data in raw)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=["preflight","load","release","pilot"])
    parser.add_argument("--load",type=Path)
    parser.add_argument("--harness",type=Path)
    parser.add_argument("--repeat", type=Path, nargs=2, help="另两次同版独立负载报告")
    parser.add_argument("--buyers", type=Path, help="双路径任务评测")
    args=parser.parse_args()
    checks={}
    try:
        if args.mode!="load":
            checks.update(deployment(os.environ))
        if args.mode!="preflight":
            checks["fixed_load"]=bool(args.load and load_check(json.loads(args.load.read_bytes())))
        if args.mode=="pilot":
            checks["read_only"] = os.getenv("GLOBEX_PILOT_READ_ONLY") == "1"
            checks["workers_off"] = os.getenv("QUEUE_ENABLED") == "0" and os.getenv("AUTOMATION_WORKER_MODE") == "off"
            checks["three_load_runs"] = bool(args.load and args.repeat and repeated_load([args.load, *args.repeat]))
            checks["buyer_tasks"] = bool(args.buyers and buyer_check(json.loads(args.buyers.read_bytes())))
        if args.mode in {"release","pilot"}:
            from scripts.eval.harness.__main__ import verify_run
            checks["release_harness"]=bool(args.harness and verify_run(args.harness,"release")["passed"])
    except (OSError,ValueError,KeyError,TypeError,AttributeError,yaml.YAMLError):
        checks["valid_inputs"]=False
    passed=bool(checks) and all(checks.values())
    print(json.dumps(dict(mode=args.mode,checks=checks,passed=passed,source=app_source_fingerprint(),
                          manual_checks=["restore_and_rollback","live_redis","external_retrieval","cost_and_slo",
                                         "credential_rotation","change_approval"],published=False),indent=2))
    return 0 if passed else 2


if __name__=="__main__":
    raise SystemExit(main())
