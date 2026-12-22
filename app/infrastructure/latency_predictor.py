"""进程内短窗预测。仅保留匿名分桶、耗时和采样时间。"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from threading import Lock
import time


def model_bucket(endpoint, request, kind):
    # 只散列路由身份，不对买家原文做指纹。大小分桶区分短问答与长上下文。
    identity = sha256(f"{endpoint}\0{request.get('model')}\0{kind}".encode()).digest()
    body = [request.get(k) for k in ("messages", "tools", "response_format")]
    size = len(json.dumps(body, ensure_ascii=False, default=lambda _: None).encode("utf8", "replace"))
    cap = request.get("max_completion_tokens") or request.get("max_tokens")
    return (identity, bool(request.get("stream")), size // 8192 if size < 32768 else 4,
            min(4, (cap - 1) // 512) if type(cap) is int and cap > 0 else -1)


@dataclass(frozen=True)
class Forecast:
    samples: int
    p95_ms: int | None
    ewma_ms: int | None
    lower_ms: int


class LatencyPredictor:
    """每桶最近 64 个成功样本。主动超时为右删失，仅短期提高下界。"""
    def __init__(self, *, clock=time.monotonic, capacity=512, window=64, ttl=300):
        if min(capacity, window, ttl) <= 0:
            raise ValueError("预测容量、窗口与有效期必须为正")
        self.clock, self.capacity, self.window, self.ttl = clock, capacity, window, ttl
        self._buckets = OrderedDict()
        self._lock = Lock()

    def record(self, key, ms, *, censored=False):
        if type(ms) is not int or ms < 0:
            raise ValueError("耗时须为非负整数毫秒")
        with self._lock:
            now = self.clock()
            samples, bound = self._buckets.pop(key, (None, None))
            if samples is None:
                samples = deque(maxlen=self.window)
            if censored:
                if not bound or now - bound[0] >= 30 or ms >= bound[1]:
                    bound = (now, ms)
            else:
                samples.append((now, ms))
            self._buckets[key] = (samples, bound)
            if len(self._buckets) > self.capacity:
                self._buckets.popitem(last=False)

    def predict(self, key):
        with self._lock:
            now = self.clock()
            samples, bound = self._buckets.get(key, ((), None))
            values = [ms for t, ms in samples if 0 <= now - t < self.ttl]
            lower = bound[1] if bound and 0 <= now - bound[0] < min(30, self.ttl) else 0
        if not values:
            return Forecast(0, None, None, lower)
        ewma = values[0]
        for value in values[1:]:
            ewma = 0.7 * ewma + 0.3 * value
        p95 = sorted(values)[math.ceil(len(values) * .95) - 1]
        return Forecast(len(values), p95, math.ceil(ewma), lower)


process_predictor = LatencyPredictor()
