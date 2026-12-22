"""按请求余量裁剪阶段等待。超时上下文仅包裹实际等待，不能跨越业务 yield。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import math

from app.infrastructure.latency_budget import AdaptiveTimeout, current_budget
from app.infrastructure.latency_predictor import model_bucket

# 冷启动上限、热启动下限（毫秒）。长调用仍服从已有 SDK 和工具硬超时。
_LIMITS = {"gateway_queue": (2000, 250), "completion": (None, 1500),
           "first_output": (5000, 1000), "stream_idle": (3000, 750), "retrieval": (None, 500)}
_SEARCH = frozenset({"product_search_tool", "category_insight_tool", "web_search_tool"})


def enabled():
    budget = current_budget()
    return budget is not None and budget.policy.adaptive_enabled and budget.finished is None


class Stage:
    def __init__(self, stage, bucket, *, phase="answer", hard_ms=None):
        self.budget = budget = current_budget()
        self.phase = phase
        self.key = (stage, bucket)
        self.enforce = budget.policy.mode == "enforce"
        forecast = budget.predictor.predict(self.key)
        cold, floor = _LIMITS[stage]
        available = budget.available_ms(phase)
        warm = forecast.samples >= budget.policy.min_samples
        expected = max(forecast.p95_ms, forecast.ewma_ms) if warm else None
        target = cold or budget.policy.total_ms
        if warm:
            target = max(floor, math.ceil(expected * (100 + budget.policy.margin_percent) / 100))
        # 超时不是成功样本。短期放宽预测，避免突发变慢后再也采不到成功样本。
        target = max(target, math.ceil(forecast.lower_ms * 1.5))
        self.limit = min(available, target)
        self.hard_ms = hard_ms
        if hard_ms is not None:
            self.limit = min(self.limit, hard_ms)
        self.event = dict(stage=stage, samples=forecast.samples, p95_ms=forecast.p95_ms,
                          ewma_ms=forecast.ewma_ms, lower_ms=forecast.lower_ms, predicted_ms=expected,
                          available_ms=available, limit_ms=self.limit, outcome="pending",
                          elapsed_ms=0, would_timeout=False)
        if len(budget.decisions) < 64:
            budget.decisions.append(self.event)
        else:
            budget.dropped_decisions += 1
        self.elapsed = self.peak = 0

    @asynccontextmanager
    async def wait(self):
        budget = self.budget
        start = budget.elapsed_ms()
        left = min(self.limit - self.elapsed, budget.available_ms(self.phase))
        # 熔断准入本身也可能耗时，真正开始等待时再次比较工具硬超时。
        enforce = self.enforce and (self.hard_ms is None or left < self.hard_ms)
        timer = asyncio.timeout(left / 1000 if enforce and left > 0 else None)
        try:
            if self.enforce and (left <= 0 or budget.finished is not None):
                raise AdaptiveTimeout("阶段可用时间已耗尽，已停止等待。")
            async with timer:
                yield
        except StopAsyncIteration:
            raise
        except BaseException as exc:
            if timer.expired() and isinstance(exc, TimeoutError):
                self.event["outcome"] = "timeout"
                if budget.finished is None and self.elapsed + left >= self.limit:
                    budget.predictor.record(self.key, math.floor(self.limit), censored=True)
                raise AdaptiveTimeout("阶段等待已超时，请核对已提交操作的状态。") from None
            self.event["outcome"] = ("timeout" if isinstance(exc, AdaptiveTimeout) else
                                     "cancelled" if isinstance(exc, asyncio.CancelledError) else "error")
            raise
        finally:
            self.elapsed += max(0, budget.elapsed_ms() - start)
            self.peak = max(self.peak, self.elapsed)
            self.event.update(elapsed_ms=self.peak, would_timeout=self.event["would_timeout"]
                              or self.peak >= self.limit or budget.available_ms(self.phase) <= 0
                              or self.event["outcome"] == "timeout")

    def finish(self, valid=True):
        if self.event["outcome"] != "pending" or self.budget.finished is not None:
            return
        self.event["outcome"] = "ok" if valid else "incomplete"
        if valid:
            self.budget.predictor.record(self.key, self.peak)


async def enter_queue(slot, model):
    if not enabled():
        return await slot.__aenter__()
    endpoint = getattr(getattr(model, "client", None), "base_url", "")
    identity = sha256(f"{endpoint}\0{model.model}".encode()).digest()
    stage = Stage("gateway_queue", identity)
    async with stage.wait():
        result = await slot.__aenter__()
    stage.finish()
    return result


def retrieval_stage(name, timeout):
    if name not in _SEARCH or not enabled():
        return None
    stage = Stage("retrieval", name, phase="work", hard_ms=timeout * 1000)
    prediction = stage.event["predicted_ms"]
    insufficient = prediction is not None and prediction > stage.event["available_ms"]
    stage.event["would_reject"] = insufficient
    if insufficient and stage.enforce:
        stage.event["outcome"] = "rejected"
        stage.budget.admit(prediction)
    return stage


class ModelWait:
    """首个正文或工具片段前累计等待，之后只记录每次请求中最长的有效输出间隔。"""
    def __init__(self, endpoint, request, kind):
        self.bucket = model_bucket(endpoint, request, kind)
        self.first = Stage("first_output" if request.get("stream") else "completion", self.bucket)
        self.idle = None
        self.finished = False

    async def next_chunk(self, iterator):
        async with (self.idle or self.first).wait():
            chunk = await anext(iterator)
        if any(c.delta and (c.delta.content or c.delta.tool_calls) for c in chunk.choices):
            if self.idle is None:
                self.idle = Stage("stream_idle", self.bucket)
            else:
                self.idle.elapsed = 0
        if any(c.finish_reason for c in chunk.choices):
            self.finished = True
        return chunk

    def finish(self, valid):
        self.first.finish(valid and self.finished and self.idle is not None)
        if self.idle is not None:
            self.idle.finish(valid and self.finished)
