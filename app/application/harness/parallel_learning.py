"""并行策略的负载分层观测与受约束的离线选择。学习输出不修改运行配置。"""
from collections import defaultdict
from dataclasses import dataclass
from math import ceil
from statistics import mean

PROFILES = ("current", "compact", "rebound", "balanced")
PHASES = ("warm", "busy", "pressure", "cooldown", "recovery", "steady")
MIN_EPISODES = 5


def p95(values):
    return sorted(values)[ceil(.95 * len(values))-1] if values else None


def joint_score(latency_ratio, load_ratio):
    """相对基线的成本，越低越好。峰值与成功率另设硬约束。"""
    return .75 * latency_ratio + .25 * load_ratio


def rolling_report(rows, profile):
    """用同一负载下实际出现过的起始额度作观察性比较，禁止把快失败当成提速。"""
    buckets = defaultdict(list)
    ignored = 0
    for status, row in rows:
        control = row.get("parallel_control")
        if not control or control.get("profile") != profile or not control["decisions"]:
            continue
        ds = control["decisions"]
        # 临时内存上限会改变准入分布，不能当作原策略的独立训练样本。
        if row["mode"] != "enforce" or any(d["observe"] or "memory_cap" in d for d in ds):
            ignored += 1
            continue
        first = ds[0]
        # 仅比较同一路径和相同起始在途数。观察到的并行占用是本进程组数，不能解释成下游读取峰值。
        ok = (status == "success" and not row["exhausted"] and not row["rejected"] and not row["failovers"]
              and len(ds) == len(row["critical_path"]["joins"])
              and not control["dropped"] and not row["critical_path"]["incomplete"]
              and all(j["ok"] for j in row["critical_path"]["joins"])
              and not row.get("degradation", {}).get("applied"))
        peak = max(d["active"] + int(d["reason"] == "admitted") for d in ds)
        buckets[first["turns"], tuple(d["group"] for d in ds), first["limit"]].append(
            (row["elapsed_ms"], peak, ok, any(d["reason"] == "cooldown" for d in ds)))
    groups = defaultdict(list)
    for (turns, path, limit), batch in buckets.items():
        clean = [ms for ms, _, ok, _ in batch if ok]
        groups[turns, path].append({"limit": limit, "count": len(batch), "unsafe": len(batch)-len(clean),
                                   "p95_ms": p95(clean), "peak": max(b[1] for b in batch),
                                   "cooldown": sum(b[3] for b in batch)})
    result = []
    for (turns, path), values in groups.items():
        values.sort(key=lambda v: (-v["count"], v["limit"]))
        base = values[0]
        suggestion = None
        if base["count"] >= 20 and not base["unsafe"] and base["p95_ms"]:
            best = .97
            for v in values[1:]:
                if (v["count"] < 20 or v["unsafe"] or not v["p95_ms"] or v["peak"] > base["peak"]
                        or v["p95_ms"] > base["p95_ms"] * 1.05):
                    continue
                score = joint_score(v["p95_ms"]/base["p95_ms"], (1+v["peak"])/(1+base["peak"]))
                if score < best:
                    best, suggestion = score, v["limit"]
        result.append({"turns": turns, "path": list(path), "observations": values,
                       "replay_limit": suggestion, "count": sum(v["count"] for v in values)})
    result.sort(key=lambda g: (-g["count"], g["turns"], g["path"]))
    return {"groups": result[:10], "omitted": max(0, len(result)-10), "ignored": ignored,
            "benefit_confirmed": False}


@dataclass(frozen=True)
class Wave:
    phase: str
    durations: tuple[int, ...]
    peak: int
    verified: bool


@dataclass(frozen=True)
class Episode:
    split: str
    key: str
    arms: dict[str, tuple[Wave, ...]]


def _check(episodes, names, split):
    if (len(episodes) < MIN_EPISODES or len({e.key for e in episodes}) != len(episodes)
            or any(e.split != split or not e.key or set(e.arms) != set(names) for e in episodes)):
        raise ValueError("批次不足、重复、分区或策略不匹配")
    for e in episodes:
        for waves in e.arms.values():
            if tuple(w.phase for w in waves) != PHASES:
                raise ValueError("负载阶段不完整")
            for w, base in zip(waves, e.arms["current"]):
                if (not w.durations or any(type(v) is not int or v <= 0 for v in w.durations)
                        or len(w.durations) != len(base.durations) or type(w.peak) is not int
                        or not 1 <= w.peak <= 2*len(w.durations) or type(w.verified) is not bool):
                    raise ValueError("配对规模、耗时或负载无效")


def _metrics(episodes, name):
    waves = [w for e in episodes for w in e.arms[name]]
    stages = {}
    for phase in PHASES:
        samples = [w for w in waves if w.phase == phase]
        values = [v for w in samples for v in w.durations]
        stages[phase] = {"count": len(values), "p95_ms": p95(values), "peak": max(w.peak for w in samples)}
    return {"p95_ms": p95([v for w in waves for v in w.durations]),
            "mean_peak": mean(w.peak for w in waves), "peak": max(w.peak for w in waves),
            "verified": all(w.verified for w in waves), "stages": stages}


def _score(base, candidate):
    ratio = mean(candidate["stages"][p]["p95_ms"]/base["stages"][p]["p95_ms"] for p in PHASES)
    return joint_score(ratio, candidate["mean_peak"]/base["mean_peak"])


def evaluate(episodes, profile):
    base, alt = (_metrics(episodes, name) for name in ("current", profile))
    score = _score(base, alt)
    wins = sum(_score(_metrics([e], "current"), _metrics([e], profile)) < 1 for e in episodes)
    blocked = []
    if not base["verified"] or not alt["verified"]:
        blocked.append("integrity")
    if any(max(w.peak for w in e.arms[profile]) > max(w.peak for w in e.arms["current"])
           or e.arms[profile][PHASES.index("pressure")].peak > e.arms["current"][PHASES.index("pressure")].peak
           for e in episodes):
        blocked.append("peak")
    if alt["p95_ms"] > base["p95_ms"] * 1.05:
        blocked.append("tail")
    if alt["stages"]["pressure"]["p95_ms"] > base["stages"]["pressure"]["p95_ms"] * 1.10:
        blocked.append("pressure")
    if score > .97 or wins * 2 <= len(episodes):
        blocked.append("unstable")
    return {"profile": profile, "base": base, "candidate": alt, "score": score,
            "wins": wins, "episodes": len(episodes), "blocked": blocked}


def train(episodes):
    _check(episodes, PROFILES, "train")
    trials = [evaluate(episodes, name) for name in PROFILES[1:]]
    valid = [trial for trial in trials if not trial["blocked"]]
    choice = min(valid, key=lambda t: t["score"])["profile"] if valid else "current"
    return {"choice": choice, "trials": trials, "keys": sorted(e.key for e in episodes)}


def validate(frozen, episodes):
    choice = frozen["choice"]
    if choice not in PROFILES[1:] or set(frozen["keys"]).intersection(e.key for e in episodes):
        raise ValueError("未知策略或留出批次泄漏")
    _check(episodes, ("current", choice), "holdout")
    trial = evaluate(episodes, choice)
    return {"holdout": trial, "recommendation": choice if not trial["blocked"] else "current",
            "benefit_confirmed": False, "published": False}
