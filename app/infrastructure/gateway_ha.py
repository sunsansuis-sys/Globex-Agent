"""模型网关的进程内故障治理。健康状态与配额组共享，不保存请求或响应内容。"""
from __future__ import annotations

from collections.abc import AsyncIterable
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
import time
import logging
from urllib.parse import urlsplit

import httpx
import openai

from app.infrastructure.context_usage import record_context_diagnostic
from app.infrastructure.gateway_scheduler import GatewayScheduler
from app.infrastructure.latency_budget import current_budget
from app.infrastructure.model_transport import _certificate_error
from app.infrastructure.model_stream import StreamFinalizer
from app.infrastructure.operational_metrics import observe_gateway


logger = logging.getLogger(__name__)


class GatewayUnavailable(RuntimeError):
    """网关策略已停止本次调用，上层不可重跑整个选购回合。"""


class _AdmissionExpired(GatewayUnavailable):
    """请求排队时熔断，旧通行证作废。"""


_admission = ContextVar("gateway_admission", default=None)


def check_admission():
    ticket = _admission.get()
    if ticket and ticket[0].generation != ticket[1]:
        raise _AdmissionExpired("排队期间网关已熔断")


def validate_backup(primary, backup, primary_key, backup_key):
    if not backup and not backup_key:
        return
    a, b = urlsplit(primary), urlsplit(backup)
    if (not backup_key.strip() or backup_key.strip() == primary_key.strip() or b.scheme != "https" or not b.hostname
            or b.port == 0 or "\\" in backup or any(c.isspace() for c in backup)
            or b.hostname.rstrip(".") == (a.hostname or "").rstrip(".")
            or b.username is not None or b.password is not None or b.query or b.fragment):
        raise ValueError("备用网关需要独立 HTTPS 域名和独立密钥，地址不能含凭据、查询或片段")


@dataclass(frozen=True)
class Failure:
    reason: str
    switch: bool = False
    delay: float = 0


def classify(error, *, allow_inference_retry=False):
    """同模型站点沿用旧策略。独立备站可在尚未交付模型输出时重试一次推理。"""
    if _certificate_error(error):
        return Failure("certificate")
    status = getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    status = status or getattr(response, "status_code", None)
    if status == 429 or status == 503:
        raw = getattr(response, "headers", {}).get("retry-after", "")
        try:
            delay = int(raw)
        except (TypeError, ValueError):
            try:
                delay = parsedate_to_datetime(raw).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                delay = 0
        return Failure("rate_limit" if status == 429 else "unavailable", True, max(0, min(delay, 3600)))
    if status in (500, 502, 504) or (allow_inference_retry and status == 408):
        return Failure("server_error", allow_inference_retry)
    if status in (401, 403):
        return Failure("credentials")
    if status is not None:
        return None
    cause = error
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError)):
            return Failure("connect", True)
        if allow_inference_retry:
            if isinstance(cause, (httpx.ReadTimeout, TimeoutError)) and (
                    isinstance(cause, httpx.ReadTimeout) or isinstance(error, openai.APIConnectionError)):
                return Failure("read_timeout", True)
            if isinstance(cause, (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError,
                                  httpx.WriteTimeout, ConnectionError)):
                return Failure("interrupted", True)
        if isinstance(cause, (httpx.TransportError, TimeoutError, ConnectionError)):
            return Failure("transport")
        # 只信显式原因，避免其它异常处理期间的旧连接错误触发重放。
        cause = cause.__cause__
    if allow_inference_retry and isinstance(error, openai.APIConnectionError):
        return Failure("sdk_timeout" if isinstance(error, openai.APITimeoutError) else "sdk_connection", True)
    if isinstance(error, (openai.APIConnectionError, httpx.TransportError, TimeoutError, ConnectionError)):
        return Failure("transport")
    return None


@dataclass
class Circuit:
    threshold: int
    cooldown: float
    failures: int = 0
    generation: int = 0
    until: float = 0
    probing: bool = False
    openings: int = 0

    def admit(self, now):
        if self.probing or now < self.until:
            return None
        self.probing = bool(self.until)
        return self.generation, self.probing

    def finish(self, ticket, now, failure=None, *, neutral=False):
        generation, probe = ticket
        if generation != self.generation:
            return "stale"
        self.probing = False
        if neutral:
            return "neutral"
        if not failure:
            self.failures = self.openings = 0
            self.until = 0
            return "recovered" if probe else "success"
        self.failures += 1
        if (not probe and self.failures < self.threshold and not failure.delay
                and failure.reason not in {"credentials", "rate_limit"}):
            return "failure"
        self.generation += 1
        self.openings += 1
        self.until = now + max(failure.delay, self.cooldown * 2 ** min(self.openings - 1, 4))
        return "opened"


@dataclass
class GatewayGroup:
    threshold: int
    cooldown: float
    secondary_throttle: object = None
    clock: object = field(default=time.monotonic, repr=False)
    scheduler: GatewayScheduler | None = None
    single_pass: bool = False

    def __post_init__(self):
        if self.threshold < 1 or not 1 <= self.cooldown <= 3600:
            raise ValueError("网关熔断次数要求正整数，冷却期为 1～3600 秒")
        self.circuits = {"primary": Circuit(self.threshold, self.cooldown)}
        if self.secondary_throttle is not None:
            self.circuits["backup"] = Circuit(self.threshold, self.cooldown)

    def notify(self, name, event, reason=None):
        circuit = self.circuits[name]
        observe_gateway(name, event)
        record_context_diagnostic({"type": "gateway_health", "gateway": name, "event": event,
            "reason": reason, "consecutive_failures": circuit.failures,
            "remaining_ms": max(0, round((circuit.until - self.clock()) * 1000))})

    def complete(self, name, ticket, error=None, *, neutral=False, started=None, delivered=False):
        failure = classify(error, allow_inference_retry=self.single_pass) if error else None
        event = self.circuits[name].finish(ticket, self.clock(), failure,
                                             neutral=neutral or (error is not None and failure is None))
        if started is not None:
            self.scheduler.finish(name, started, self.clock(), event)
        elif self.scheduler and event in {"failure", "opened"}:
            # 其它业务也能发现站点故障，但其耗时不参与只读任务比较。
            self.scheduler.sites[name].record(self.clock(), False, 0)
        self.notify(name, event, failure.reason if failure else None)
        if self.single_pass and (error or name == "backup" or event == "recovered"):
            # 只记录固定站点、错误种类与状态码。绝不输出 SDK 异常正文、凭据或消息。
            status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
            logger.log(logging.WARNING if error else logging.INFO,
                       "gateway_result role=%s event=%s reason=%s http=%s exception=%s delivered=%s",
                       name, event, failure.reason if failure else "-", status if type(status) is int else "-",
                       type(error).__name__ if error else "-", delivered)
        return failure

    async def run(self, model, invoke, create_backup, *, workload=None):
        """一条逻辑请求每个网关至多选一次。半开时只允许一个真实请求试探。"""
        dynamic = self.scheduler is not None and workload is not None and "backup" in self.circuits
        order = self.scheduler.order(self.circuits, workload, self.clock()) if dynamic else tuple(self.circuits)
        retrying = False
        for index, name in enumerate(order):
            circuit = self.circuits[name]
            ticket = circuit.admit(self.clock())
            if ticket is None:
                self.notify(name, "skipped")
                continue
            if ticket[1]:
                self.notify(name, "probe")
            client = None
            handed_off = False
            token = _admission.set((circuit, ticket[0]))
            started = self.scheduler.begin(name, self.clock()) if dynamic else None
            try:
                budget = current_budget()
                if retrying and budget is not None:
                    budget.admit(phase="recovery")
                    budget.failovers += 1
                if name == "backup":
                    if self.single_pass:
                        logger.info("gateway_switch target=openai trigger=%s", "failure" if retrying else "cooldown")
                    client = create_backup(model, self.secondary_throttle)
                    self.notify(name, "selected")
                result = await invoke(client or model)
                if isinstance(result, AsyncIterable):
                    # HTTP 200 后等待首片也可能断流。仅预取一个 SDK 分片，尚未向 Agent 交付任何工具调用。
                    first = None
                    if self.single_pass:
                        result = aiter(result)
                        try:
                            first = await anext(result, None)
                        except BaseException:
                            if hasattr(result, "aclose"):
                                await result.aclose()
                            raise
                    stream = self.watch_stream(result, name, ticket, client, started, first)
                    await anext(stream)
                    handed_off = True
                    return stream
                metadata = getattr(result, "metadata", None) or {}
                self.complete(name, ticket, neutral=bool(metadata.get("budget_fallback")), started=started)
                return result
            except BaseException as error:
                failure = self.complete(name, ticket, error, started=started)
                safe = isinstance(error, _AdmissionExpired) or (failure and failure.switch)
                if not safe or index + 1 == len(order):
                    # 已由网关层决定是否允许切换，阻止编排器再重跑整个回合。
                    if self.single_pass and failure and isinstance(error, Exception):
                        message = ("OpenAI 备用网关未能完成请求，请稍后重试。" if name == "backup"
                                   else "主网关请求失败，本次未切换备用网关。")
                        raise GatewayUnavailable(message) from error
                    raise
                retrying = True
            finally:
                _admission.reset(token)
                if client is not None and not handed_off:
                    await client.client.close()
        raise GatewayUnavailable("模型网关正在冷却或探测，请稍后重试")

    async def watch_stream(self, stream, name, ticket, client, started=None, first=None):
        # 流开始后绝不跨网关重放；读完、报错和调用者取消走不同的健康结算。
        resources = AsyncExitStack()
        if client is not None:
            resources.push_async_callback(client.client.close)
        if hasattr(stream, "aclose"):
            resources.push_async_callback(stream.aclose)
        # 消费前持有者就被取消时，也要归还半开许可并关闭备用客户端。
        completed = False
        error = None
        delivered = False
        def settle(_):
            self.complete(name, ticket, error, neutral=not completed and error is None,
                          started=started, delivered=delivered)
        owner = StreamFinalizer(resources, settle)
        owner.bind_current_task()
        try:
            yield None
            owner.bind_current_task()
            if first is not None:
                delivered = True
                yield first
            async for chunk in stream:
                delivered = True
                yield chunk
            completed = True
        except BaseException as exc:
            error = exc
            if self.single_pass and isinstance(exc, Exception) and classify(exc):
                raise GatewayUnavailable("网关响应流中断，未重新发送") from exc
            raise
        finally:
            await owner.close((type(error), error, error.__traceback__) if error is not None else (None, None, None))
