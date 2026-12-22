"""进程内 GC 观测。仅在有开启探针的回合期间监听，不更改回收设置。"""
from collections import deque
import gc
from threading import RLock
import time
from typing import NamedTuple

from app.application.harness.trace_storage import PackedRows


class Collection(NamedTuple):
    generation: int
    start: int
    end: int
    collected: int
    uncollectable: int


class GCPressure:
    """同一指标注册表的并发回合共享一个回调。事件与受影响回合分别计数。"""
    # Windows 上 monotonic_ns 的单位是纳秒，但旧版 Python 的实际精度可能只有毫秒级。
    def __init__(self, clock=time.perf_counter_ns):
        self._clock = clock
        self._lock = RLock()
        self._active = self._total = 0
        self._start = None
        self._events = deque(maxlen=512)
        self._seen = False

    def _collect(self, phase, info):
        generation = info["generation"]
        if generation not in (0, 1, 2):
            return
        now = self._clock()
        with self._lock:
            if not self._active:
                return
            if phase == "start":
                self._start = generation, now
            elif phase == "stop" and self._start:
                gen, start = self._start
                self._start = None
                if gen == generation and start <= now:
                    self._events.append(Collection(gen, start, now, info["collected"], info["uncollectable"]))
                    self._total += 1

    def enter(self):
        with self._lock:
            if not self._active:
                gc.callbacks.append(self._collect)
            self._active += 1
            self._seen = True
            return self._total, self._clock()

    def leave(self):
        with self._lock:
            self._active -= 1
            if not self._active:
                if self._collect in gc.callbacks:
                    gc.callbacks.remove(self._collect)
                self._start = None

    def cursor(self):
        with self._lock:
            return self._total

    def peak_since(self, cursor):
        """只消费采样间隔内新发生的进程事件，避免并发回合重复计数。"""
        with self._lock:
            total = self._total
            count = min(len(self._events), max(0, total - cursor))
            if not count:
                return total, None
            events = [self._events[-1-i] for i in range(count)]
        peak = max(((e.end - e.start) // 1000 for e in events), default=None)
        return total, peak

    def turn(self, cursor):
        index, start = cursor
        with self._lock:
            end = self._clock()
            count = self._total - index
            # 从末尾只读取当前回合的事件，通常没有 GC。
            events = [self._events[-i-1] for i in range(min(count,len(self._events)))]
        pauses = [max(0,min(e.end,end)-max(e.start,start)) for e in events]
        return {"events": count, "dropped": count-len(events), "full": sum(e.generation==2 for e in events),
                "pause_us": sum(pauses)//1000, "max_us": max(pauses, default=0)//1000}

    def report(self, rows, percentile):
        with self._lock:
            if not self._seen:
                return None
            events = self._events.copy()
            total = self._total
        groups = []
        for gen in range(3):
            batch = [e for e in events if e.generation == gen]
            pauses = [(e.end-e.start)//1000 for e in batch]
            groups.append({"generation": gen, "count": len(batch), "pause_us": sum(pauses),
                           "max_us": max(pauses, default=None), "p95_us": percentile(pauses),
                           "collected": sum(e.collected for e in batch),
                           "uncollectable": sum(e.uncollectable for e in batch)})
        turns = [(s,r,r["gc_pressure"]) for s,r in rows if "gc_pressure" in r]
        def cohort(affected):
            values = [r["elapsed_ms"] for s,r,g in turns if s=="success" and not g["dropped"]
                      and bool(g["full"]) == affected]
            return {"count": len(values), "p95_ms": percentile(values)}
        return {"events_total": total, "window": len(events), "evicted": total-len(events),
                "generations": groups, "thresholds": list(gc.get_threshold()), "enabled": gc.isenabled(),
                "turns": len(turns), "incomplete": sum(bool(g["dropped"]) for _,_,g in turns),
                "with_full": cohort(True), "without_full": cohort(False),
                "compact_turns": sum(isinstance(r.get("timeline"), PackedRows) for _,r,_ in turns)}
