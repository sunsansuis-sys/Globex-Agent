"""回合共享的事件循环探针和只读工作隔离。只保存时间和固定标签。"""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextvars import Context
import gc
import time

INTERVAL_MS = 20
WARN_MS = 20
SLOTS = 4
MIN_RANK_SIZE = 32
READS = ("preference_file", "bm25", "keyword")
_loops = {}


class _Sampler:
    """每个运行中的循环只保留一个定时器。回调不继承买家或会话上下文。"""
    def __init__(self, loop):
        self.loop = loop
        self.pending = self.users = self.ticks = 0
        # 20 ms 一次，保留约 82 秒。按回合反向读取，短请求不扫描更早的历史。
        self.history = deque(maxlen=4096)
        self.handle = None
        self.slots = asyncio.BoundedSemaphore(SLOTS)
        self.gc_start = None
        self.collections = deque(maxlen=64)

    def on_gc(self, phase, info):
        # 只记录进程的完整回收区间。不修改回收阈值，不触发主动回收。
        if info["generation"] == 2:
            if phase == "start":
                self.gc_start = time.monotonic()
            elif self.gc_start is not None:
                self.collections.append((self.gc_start, time.monotonic()))
                self.gc_start = None

    def arm(self):
        self.due = time.monotonic() + INTERVAL_MS / 1000
        self.handle = self.loop.call_later(INTERVAL_MS/1000, self.tick, context=Context())

    def tick(self):
        now = time.monotonic()
        self.ticks += 1
        self.history.append((self.ticks, self.due, now))
        self.arm()

    def cleanup(self):
        if not self.users and self.handle:
            self.handle.cancel()
            self.handle = None
            if self.on_gc in gc.callbacks:
                gc.callbacks.remove(self.on_gc)
            self.gc_start = None
        if not self.users and not self.pending:
            _loops.pop(self.loop, None)

    def release(self, future):
        # 上层已取消时，底层只读任务可能仍在运行。实际结束前不得重复使用额度。
        self.pending -= 1
        self.slots.release()
        self.cleanup()
        if not future.cancelled():
            future.exception()


def attach(budget):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    sampler = _loops.get(loop)
    if sampler is None:
        sampler = _loops[loop] = _Sampler(loop)
    if not sampler.users:
        sampler.arm()
        gc.callbacks.append(sampler.on_gc)
    sampler.users += 1
    return LoopTurn(sampler, budget)


def correlate(intervals, start, elapsed, segments):
    """重叠只表示受影响的等待阶段，不把探针延迟再加到端到端耗时中。"""
    stages = Counter()
    peak = total = count = 0
    for due, observed in intervals:
        left = max(0, round((due-start)*1000))
        right = min(elapsed, round((observed-start)*1000))
        lag = max(0, right-left)
        peak = max(peak, lag)
        if lag < WARN_MS:
            continue
        total += lag
        count += 1
        for s in segments:
            overlap = min(s["end_ms"], right) - max(s["start_ms"], left)
            if overlap > 0:
                stages[s["stage"]] += overlap
    return peak, total, count, dict(stages)


class LoopTurn:
    def __init__(self, sampler, budget):
        self.sampler = sampler
        self.start = time.monotonic()
        self.offset = budget.elapsed_ms()
        self.tick = sampler.ticks
        self.entry = sampler.users
        self.enforce = budget.policy.mode == budget.policy.loop_mode == "enforce"
        self.dispatch = None
        self.worker_wait = self.worker_ms = self.offloaded = 0
        self.queued = 0
        self.inline = {}
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            self.sampler.users -= 1
            self.sampler.cleanup()

    def report(self, elapsed, segments):
        s = self.sampler
        intervals = []
        for i, a, b in reversed(s.history):
            if i <= self.tick:
                break
            intervals.append((a, b))
        dropped = s.ticks-self.tick-len(intervals)
        # 同步工作结束时回合可能比延迟的定时器先结算，补记已经到期的部分。
        now = time.monotonic()
        if now >= s.due:
            intervals.append((s.due, now))
        peak, total, count, stages = correlate(intervals, self.start-self.offset/1000, elapsed, segments)
        collections = [(max(a,self.start),min(b,now)) for a,b in s.collections.copy()
                       if b > self.start and a < now]
        overlap = sum(max(0, min(b,observed)-max(a,due))
                      for due,observed in intervals if round((observed-max(due,self.start))*1000) >= WARN_MS
                      for a,b in collections)
        gc_ms = min(total, round(overlap*1000))
        signals = [name for name, ms in self.inline.items() if ms >= WARN_MS]
        if count:
            signals.append("loop_lag")
            if gc_ms:
                signals.append("gc_overlap")
        if self.worker_wait >= WARN_MS:
            signals.append("worker_queue")
        if (self.dispatch or 0) >= WARN_MS:
            signals.append("task_delay")
        if not intervals:
            signals.append("unsampled")
        if dropped:
            signals.append("incomplete")
        return {"mode": "enforce" if self.enforce else "observe", "concurrent": self.entry,
                "samples": len(intervals), "dropped": dropped, "lag_max_ms": peak if intervals else None,
                "lag_ms": total, "stalls": count, "affected_ms": stages,
                "gc_full": len(collections), "gc_overlap_ms": gc_ms, "signals": signals, "queued": self.queued,
                "dispatch_max_ms": self.dispatch, "inline_max_ms": dict(self.inline),
                "offloaded": self.offloaded, "queue_max_ms": self.worker_wait, "work_max_ms": self.worker_ms}


async def read_only(name, fn, *, size=None):
    """仅允许无副作用的文件读取和纯排序进入线程池，排队和执行共用工作截止。"""
    from app.infrastructure.latency_budget import current_budget, LatencyBudgetExpired
    if name not in READS:
        raise ValueError("未知的同步读取")
    b = current_budget()
    monitor = b.loop_turn if b else None
    if not monitor:
        return fn()
    started = time.monotonic()
    if not monitor.enforce or (name != "preference_file" and size is not None and size < MIN_RANK_SIZE):
        try:
            return fn()
        finally:
            ms = round((time.monotonic()-started)*1000)
            monitor.inline[name] = max(ms, monitor.inline.get(name, 0))

    b.admit()
    monitor.queued += 1
    sampler = monitor.sampler
    timeout = asyncio.timeout(b.available_ms()/1000)
    times = []
    def work():
        times.append(time.monotonic())
        try:
            if b.finished is not None or not b.available_ms():
                return expired
            return fn()
        finally:
            times.append(time.monotonic())
    expired = object()
    try:
        async with timeout:
            await sampler.slots.acquire()
            try:
                b.admit()
                future = sampler.loop.run_in_executor(None, work)
            except BaseException:
                sampler.slots.release()
                raise
            monitor.offloaded += 1
            sampler.pending += 1
            future.add_done_callback(sampler.release, context=Context())
            result = await asyncio.shield(future)
        if result is expired:
            b.rejected += 1
            raise LatencyBudgetExpired("队列等待耗尽工作时间")
        b.admit()
        return result
    except TimeoutError:
        if not timeout.expired():
            raise
        b.rejected += 1
        raise LatencyBudgetExpired("只读工作已耗尽剩余时间") from None
    finally:
        end = time.monotonic()
        begin = times[0] if times else end
        monitor.worker_wait = max(monitor.worker_wait, round((begin-started)*1000))
        monitor.worker_ms = max(monitor.worker_ms, round(((times[1] if len(times)>1 else end)-begin)*1000))


def summarize(rows, percentile):
    turns = [(status, r, r["loop_health"]) for status, r in rows if "loop_health" in r]
    if not turns:
        return None
    def group(batch):
        return {"count": len(batch), "success": sum(status=="success" for status,_,_ in batch),
                "p95_ms": percentile([r["elapsed_ms"] for status,r,_ in batch if status=="success"]),
                "lag_p95_ms": percentile([h["lag_max_ms"] for _,_,h in batch if h["samples"]]),
                "stalled": sum(h["stalls"]>0 for _,_,h in batch)}
    observed = [h for _,_,h in turns]
    affected = Counter()
    for h in observed:
        affected.update(h["affected_ms"])
    return {"interval_ms": INTERVAL_MS, "warn_ms": WARN_MS, "slots": SLOTS,
            "all": group(turns), "busy": group([t for t in turns if t[2]["concurrent"] >= 4]),
            "unsampled": sum(not h["samples"] for h in observed),
            "dropped": sum(h["dropped"] for h in observed), "affected_ms": dict(affected),
            "dispatch_p95_ms": percentile([h["dispatch_max_ms"] for h in observed if h["dispatch_max_ms"] is not None]),
            "queue_p95_ms": percentile([h["queue_max_ms"] for h in observed if h["queued"]]),
            "signals": dict(Counter(label for h in observed for label in h["signals"])),
            "offloaded": sum(h["offloaded"] for h in observed),
            "gc_overlap": sum(h["gc_overlap_ms"]>0 for h in observed)}
