"""按显式分叉与汇合还原业务回合等待链。无依赖证据的重叠区间保持未知。"""
from collections import Counter, defaultdict
from app.application.harness.trace_storage import expand_path

# 标签不接收自由文本。与预算侧的阶段、细节白名单一起使用。
PAIRS = {"preferences": ("preferences_read", "revision_read"),
         "catalog": ("catalog_read", "embedding"),
         "hybrid": ("lexical", "vector")}
DETAILS = {item for pair in PAIRS.values() for item in pair}


def critical_path(spans, elapsed, joins, dropped=0):
    """每个显式汇合选最后结束的分支。嵌套工作只计叶子时间，平局保留一条代表路径。"""
    events = defaultdict(list)
    events[0]
    events[elapsed]
    excluded, groups = set(), []
    partial = bool(dropped)
    for name, mode, indices in joins:
        if None in indices or any(spans[i].end is None for i in indices):
            partial = True
            continue
        left, right = (spans[i] for i in indices)
        joined = max(left.end, right.end)
        overlap = max(0, min(left.end, right.end) - max(left.start, right.start))
        branches = []
        ok = all(s.outcome == "ok" for s in (left, right))
        partial |= any(s.outcome in ("cancelled", "timeout") for s in (left, right))
        for s in (left, right):
            branches.append({"stage": s.detail, "span": s.index, "start_ms": s.start, "end_ms": s.end,
                             "outcome": s.outcome, "slack_ms": joined-s.end if mode != "serial" else None})
        if mode != "serial":
            # 两个读任务同批启动，耗时包含排队。只有共同等待完成时才有可解释的余量。
            winner = max((left, right), key=lambda s: s.end)
            excluded.add(right.index if winner is left else left.index)
        groups.append({"name": name, "mode": mode, "branches": branches, "ok": ok,
                       "overlap_ms": overlap, "end_ms": joined,
                       "last": None if mode == "serial" else winner.detail,
                       "tied": mode != "serial" and left.end == right.end})

    for i, span in enumerate(spans):
        if span.end is None:
            partial = True
        if span.parent in excluded:
            excluded.add(i)
        if i in excluded:
            continue
        end = min(elapsed, span.end if span.end is not None else elapsed)
        if end <= span.start:
            continue
        events[span.start].append((i, True))
        events[end].append((i, False))
        if span.streamed and span.first is not None and span.start < span.first < end:
            events[span.first]

    active, segments, totals = set(), [], Counter()
    prev = 0
    for now, changes in sorted(events.items()):
        if now > prev:
            leaves = active - {spans[i].parent for i in active}
            i = next(iter(leaves)) if len(leaves) == 1 else None
            if i is None:
                label = "unresolved" if leaves else "other"
            else:
                s = spans[i]
                label = s.detail if s.detail in DETAILS else s.stage
                if s.streamed:
                    label = "model_wait" if s.first is None else "ttft" if prev < s.first else "generation"
            totals[label] += now-prev
            if segments and segments[-1]["span"] == i and segments[-1]["stage"] == label:
                segments[-1]["end_ms"] = now
            else:
                segments.append({"span": i, "stage": label, "start_ms": prev, "end_ms": now})
        for idx, start in changes:
            if start:
                active.add(idx)
            else:
                active.discard(idx)
        prev = now
    known = {s: v for s, v in totals.items() if s not in ("other", "unresolved")}
    partial |= bool(totals["unresolved"])
    return {"stage_ms": dict(totals), "segments": segments, "joins": groups,
            "covered_ms": sum(known.values()), "incomplete": partial,
            "bottleneck": max(known, key=known.get, default=None) if not partial else None}


def summarize_paths(rows, distribution, limit):
    paths = [(status, row, row["critical_path"]) for status, row in rows if "critical_path" in row]
    groups = defaultdict(list)
    success = defaultdict(list)
    for status, row, path in paths:
        if status == "success":
            success["parallel" if row["parallel_applied"] else "baseline"].append(row["elapsed_ms"])
        for join in path["joins"]:
            groups[join["name"],join["mode"]].append(join)
    slowest = sorted(paths, key=lambda item: -item[1]["elapsed_ms"])[:limit]
    return {"count": len(paths), "incomplete": sum(p["incomplete"] for _, _, p in paths),
            "bottlenecks": dict(Counter(p["bottleneck"] for _, _, p in paths if p["bottleneck"])),
            "success": {k: {"count": len(v), **distribution(v)} for k, v in success.items()},
            "groups": [{"name": name, "mode": mode, "count": len(g),
                        "failures": sum(not j["ok"] for j in g),
                        "overlap": distribution([j["overlap_ms"] for j in g if j["ok"]])}
                       for (name, mode), g in sorted(groups.items())],
            "traces": [{"status": status, "elapsed_ms": r["elapsed_ms"], "parallel_applied": r["parallel_applied"],
                        **({"parallel_control":r["parallel_control"]} if "parallel_control" in r else {}),
                        **({"loop_health":r["loop_health"]} if "loop_health" in r else {}),
                        **({"gc_pressure":r["gc_pressure"]} if "gc_pressure" in r else {}),
                        **expand_path(p)} for status, r, p in slowest]}
