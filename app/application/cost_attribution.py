"""只读消费已复核的 Skill/元优化账本。所有增量均为候选减基线。"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from pathlib import Path

from app.domain.learning import canonical, digest
from app.infrastructure.trajectory_sources import digest as file_hash

ARMS = ("baseline", "candidate")
GROUPS = {"expression": "同义表达", "revision": "多轮修改", "negative": "反例", "conflict": "约束冲突"}
SEARCH_FIELDS = {
    "normalized_query", "category", "ship_to", "top_k", "price_max_major", "target_currency",
    "excluded_material_tags", "required_material_tags", "product_id", "sku_id", "sku_spec",
    "product_type", "max_weight_kg", "preferred_product_type", "prefer_lightweight",
}
FIELDS = ("tokens", "input", "output", "first_input", "later_input", "calls", "tools",
          "searches", "repeated", "revised", "lookups", "model_ms", "residual_ms", "elapsed_ms")


def _require(ok):
    if not ok:
        raise ValueError("归因证据与已核验的配对结果不一致")


def _read(path, expected):
    _require(path.resolve() == path and path.is_file())
    raw = path.read_bytes()
    _require(file_hash(raw) == expected)
    return raw


def _sum(values):
    items = list(values)
    return None if any(v is None for v in items) else round(sum(items), 3)


def _delta(a, b):
    return None if a is None or b is None else round(b-a, 3)


def _duration(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _usage(samples):
    def tokens(field):
        values = [s.get(field) for s in samples]
        if any(type(v) is not int or v < 0 for v in values):
            return None
        return sum(values)

    inputs, outputs = tokens("input_tokens"), tokens("output_tokens")
    return {"calls": len(samples), "input": inputs, "output": outputs,
            "tokens": _sum([inputs, outputs]), "model_ms": _sum(_duration(s.get("elapsed_ms")) for s in samples)}


def _execution(row):
    samples = row["usage"]
    result = _usage(samples)
    _require(samples and result["tokens"] is not None and not row.get("error"))
    elapsed = _duration(row["elapsed_ms"])
    _require(elapsed is not None and elapsed > 0)
    # 仅在单次运行内部比较参数，排序字典键，不丢弃可能影响结果的过滤条件。
    seen, changes, previous = set(), Counter(), None
    searches = lookups = revised = repeated = 0
    for call in row["tool_calls"]:
        if call["tool"] == "lookup_strategy_memory_tool":
            lookups += 1
        if call["tool"] != "product_search_tool":
            continue
        args = call["args"]
        _require(isinstance(args, dict))
        key = digest(args)
        searches += 1
        if key in seen:
            repeated += 1
        elif previous is not None:
            revised += 1
            for k in args.keys() | previous.keys():
                if k not in args or k not in previous or canonical(args[k]) != canonical(previous[k]):
                    changes[k if k in SEARCH_FIELDS else "other"] += 1
        seen.add(key)
        previous = args
    gap = _delta(result["model_ms"], elapsed)
    result.update(first_input=samples[0]["input_tokens"], later_input=result["input"]-samples[0]["input_tokens"],
                  tools=len(row["tool_calls"]), searches=searches, lookups=lookups, repeated=repeated, revised=revised,
                  changes=dict(changes), elapsed_ms=elapsed, residual_ms=gap if gap is not None and gap >= 0 else None)
    return result


def _aggregate(pairs):
    stats = {}
    for arm in ARMS:
        values = [p[arm] for p in pairs]
        stats[arm] = {k: _sum(v[k] for v in values) for k in FIELDS}
        changes = Counter()
        for v in values:
            changes.update(v["changes"])
        stats[arm]["changes"] = dict(sorted(changes.items(), key=lambda item: (-item[1], item[0])))
    delta = {k: _delta(stats["baseline"][k], stats["candidate"][k]) for k in FIELDS}
    delta["extra_request_tokens"] = sum(p["extra_request_tokens"] for p in pairs)
    delta["aligned_tokens"] = delta["tokens"]-delta["extra_request_tokens"]
    return {**stats, "delta": delta, "pairs": len(pairs)}


def _tail(pairs, arm):
    # 先按端到端耗时取分位位置，再读该位置的阶段耗时，禁止相加各阶段 P95。
    ordered = sorted(pairs, key=lambda p: (p[arm]["elapsed_ms"], p["case"], p["repeat"]))
    sample = ordered[math.ceil(.95*len(ordered))-1]
    return {**{k:sample[k] for k in ("case","repeat","group")},
            **{k:sample[arm][k] for k in ("elapsed_ms","model_ms","residual_ms","calls","searches")}}


def analyze(rows, metrics, *, details=False):
    indexed = defaultdict(dict)
    for row in rows:
        if row["execution"] == "production_sqlite_contract":
            continue
        _require(row["execution"] == "real_model" and row["group"] in GROUPS and row["split"] == "dev")
        pair = indexed[row["case_id"], row["repetition"]]
        _require(row["arm"] in ARMS and row["arm"] not in pair)
        pair[row["arm"]] = row
    _require(indexed)
    pairs = []
    for (case, repeat), rows_by_arm in sorted(indexed.items()):
        _require(set(rows_by_arm) == set(ARMS))
        base, candidate = (rows_by_arm[k] for k in ARMS)
        _require(base["group"] == candidate["group"] and base["family"] == candidate["family"])
        n = min(len(base["usage"]), len(candidate["usage"]))
        # 请求序号只用于拆账，不能据此推断两次请求执行了相同语义步骤。
        a, b = _execution(base), _execution(candidate)
        extra = _usage(candidate["usage"][n:])["tokens"] - _usage(base["usage"][n:])["tokens"]
        pairs.append({"case":case, "repeat":repeat, "group":base["group"], "baseline":a, "candidate":b,
                      "delta_tokens":b["tokens"]-a["tokens"], "extra_request_tokens":extra,
                      "delta_ms":_delta(a["elapsed_ms"],b["elapsed_ms"])})
    totals = _aggregate(pairs)
    tails = {arm:_tail(pairs,arm) for arm in ARMS}
    for arm in ARMS:
        _require((totals["pairs"], totals[arm]["tokens"], tails[arm]["elapsed_ms"]) ==
                 (metrics[arm]["runs"], metrics[arm]["tokens"], metrics[arm]["p95_ms"]))
    groups = []
    for group,name in GROUPS.items():
        subset = [p for p in pairs if p["group"] == group]
        if subset:
            largest = max(subset, key=lambda p: p["delta_tokens"])
            groups.append({"group":group, "name":name, **_aggregate(subset), "largest":largest})
    groups.sort(key=lambda g: -g["delta"]["tokens"])
    result = {"totals": totals, "groups": groups, "p95": tails,
              "same_p95_pair": all(tails["baseline"][k] == tails["candidate"][k] for k in ("case","repeat"))}
    if details:
        result["records"] = pairs
    return result


def _agent(stats):
    return {k:stats[k] for k in ("calls","input","output","tokens","model_ms")}


def _comparison(folder, fingerprint, metrics, details):
    rows = json.loads(_read(folder/"results.json", fingerprint))
    cost = analyze(rows, metrics, details=details)
    stats = cost["totals"]
    cost["agents"] = {"learning_search_eval": {k:_sum(stats[a][k] for a in ARMS)
                                               for k in _agent(stats["baseline"])}}
    cost["source_sha256"] = fingerprint
    return cost


def experiment_costs(root, summary, receipts, *, details=False):
    _require(len(receipts) == len(summary["points"]))
    costs = []
    for generation, receipt in zip(summary["points"], receipts):
        n = generation["generation"]
        folder = root/"measurements"/f"g{n:02d}"/"evaluation"
        cost = _comparison(folder, receipt["results.json"], generation["metrics"], details)
        _require(cost["agents"]["learning_search_eval"]["calls"] == generation["calls"])
        cost.update(number=n, candidate=summary["lineage"][n-1]["candidate"], baseline=summary["baseline"])
        costs.append(cost)
    return costs


def round_cost(root, item, files, *, details=False):
    n = item["number"]
    prefix = f"round-{n:02d}"
    assessment = item.get("assessment", {})
    cost = {"number": n, "agents": {}}
    if "metrics" in assessment and assessment["decision"] != "blocked":
        key = prefix+"/skill/evaluation/results.json"
        cost.update(_comparison((root/key).parent, files[key], assessment["metrics"], details))
        cost["candidate"] = item["candidate_sha256"]
    if item.get("critic_mode") == "model":
        key = prefix+"/critic/attempts.jsonl"
        attempts = [json.loads(line) for line in _read(root/key,files[key]).splitlines()]
        samples = [s for a in attempts for s in a.get("usage",[])]
        known = bool(attempts) and all(a.get("usage") for a in attempts)
        usage = _usage(samples) if known else dict.fromkeys(("calls","input","output","tokens","model_ms"))
        cost["agents"]["failure_critic"] = {**usage, "archived": bool(item["archived"])}
    return cost


async def report(folder):
    """CLI 和管理中心共用同一重放校验。未完成和被阻断的测量不能作为节省。"""
    root = Path(folder).resolve(strict=True)
    if (root/"experiment.json").is_file():
        from app.application.rsi_experiment import _replay
        _, summary, receipts, _ = await _replay(root)
        costs = experiment_costs(root, summary, receipts, details=True)
        kind, identity, profile = "experiment", summary["id"], summary["profile"]
    else:
        from scripts.meta_optimizer import verify
        raw = (root/"manifest.json").read_bytes()
        summary = await verify(root)
        identity = file_hash(raw)
        files = json.loads(_read(root/"manifest.json",identity))["files"]
        costs = [round_cost(root,item,files,details=True) for item in summary["rounds"]]
        for cost in costs:
            cost["baseline"] = summary["baseline_sha256"]
        kind, profile = "run", summary["plan"]["evaluate"] or "offline"
    if not any(c["agents"] for c in costs):
        raise ValueError("没有可复核的成本记录")
    return {"schema":"rsi-cost-v1","source":kind,"identity":identity,"profile":profile,"sections":costs}
