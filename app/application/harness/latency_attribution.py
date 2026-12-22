"""慢回合墙钟归因。阶段用时互斥，原始工作量另计，避免把并行任务相加。"""
from collections import Counter, defaultdict
from dataclasses import dataclass


CAUSES = {
    "session_wait": "SESSION_WAIT", "gateway_queue": "GATEWAY_QUEUE_DELAY",
    "connect": "GATEWAY_CONNECT_DELAY", "model_response": "MODEL_RESPONSE_DELAY",
    "model_wait": "STREAM_WAIT", "ttft": "HIGH_TTFT", "generation": "MODEL_GENERATION_DELAY",
    "search": "SLOW_RETRIEVAL", "tool": "SLOW_TOOL_EXECUTION", "retry": "RETRY_BACKOFF",
    "persistence": "SLOW_PERSISTENCE", "parallel": "OVERLAPPING_WORK",
    "dispatch": "AGENT_COORDINATION",
    "session_load": "SESSION_LOAD", "trade_state": "TRADE_STATE_READ",
    "preparation": "INPUT_PREPARATION", "cache": "CACHE_ACCESS",
    "agent": "AGENT_EXECUTION", "postprocess": "POST_PROCESSING",
    "other": "UNATTRIBUTED",
}


@dataclass(slots=True)
class Span:
    stage: str
    start: int
    detail: str = ""
    end: int | None = None
    outcome: str = "active"
    first: int | None = None
    streamed: bool = False
    last_chunk: int | None = None
    max_gap: int | None = None
    output_tokens: int | None = None
    index: int = 0
    parent: int | None = None


def attribute(spans, elapsed):
    """按整数毫秒扫描端点。连接是模型请求的子区间，并发异类工作归入重叠桶。"""
    points = defaultdict(Counter)
    points[0]
    points[elapsed]
    raw = Counter()
    timeline = []
    ttft, gaps = [], []

    def segment(index, name, start, end):
        if end <= start:
            return
        raw[name] += end - start
        points[start][index, name] += 1
        points[end][index, name] -= 1

    for index, span in enumerate(spans):
        end = min(elapsed, span.end if span.end is not None else elapsed)
        row = {"stage": span.stage, "start_ms": span.start, "end_ms": end, "outcome": span.outcome}
        if span.parent is not None:
            row["parent"] = span.parent
        if span.detail:
            row["detail"] = span.detail
        if span.streamed and span.first is not None:
            first = min(span.first, end)
            segment(index, "ttft", span.start, first)
            segment(index, "generation", first, end)
            ttft.append(first - span.start)
            row["ttft_ms"] = ttft[-1]
            if span.output_tokens is not None and end > span.start and span.outcome == "ok":
                row["output_tokens_per_second"] = round(span.output_tokens * 1000 / (end-span.start), 2)
        else:
            segment(index, "model_wait" if span.streamed else span.stage, span.start, end)
        if span.max_gap is not None:
            gaps.append(span.max_gap)
            row["max_stream_gap_ms"] = span.max_gap
        timeline.append(row)

    exclusive = Counter()
    active = Counter()
    previous = 0
    overlap = 0
    for now, delta in sorted(points.items()):
        if now > previous:
            # 当前活跃的叶子阶段才参与分摊，避免把派发与子 Agent、建连与模型等待当成并行。
            parents = {spans[i].parent for i, _ in active}
            leaves = [stage for i, stage in active if i not in parents]
            names = set(leaves)
            if len(leaves) > 1:
                overlap += now - previous
            label = "parallel" if len(names) > 1 else next(iter(names), "other")
            exclusive[label] += now - previous
        active.update(delta)
        active = +active
        previous = now
    dominant = max(exclusive, key=exclusive.get, default="other")
    return {"stage_ms": dict(exclusive), "work_ms": dict(raw), "parallel_ms": overlap,
            "dominant_stage": dominant, "cause": CAUSES[dominant],
            "ttft_ms": ttft, "max_stream_gap_ms": max(gaps, default=None),
            "timeline": timeline}
