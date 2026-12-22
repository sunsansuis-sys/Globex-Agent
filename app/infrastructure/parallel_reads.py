"""固定的双路读取。保留原检索并发，新增并发需要预算控制器和业务准入同时通过。"""
import asyncio
import logging

from app.application.harness.critical_path import PAIRS
from app.infrastructure.latency_budget import LatencyBudgetExpired, current_budget, parent_span


def enabled():
    b = current_budget()
    return bool(b and b.policy.mode == "enforce" and b.policy.parallel_enabled
                and b.parallel_eligible and not b.parallel_busy)


def _decide(b, name, observe):
    cap = b.exposure.cap if b.exposure is not None and not observe else None
    permit, decision = b.governor.acquire(name, b.available_ms(), b.policy.parallel_limits,
                                          observe=observe, request_cap=cap)
    if decision["reason"] == "canary_cap":
        b.canary_limited = True
    if len(b.parallel_decisions) < 64:
        b.parallel_decisions.append(decision)
    else:
        b.parallel_dropped += 1
    return permit


def observe_catalog():
    """观察模式不提前调用向量服务，只在原决策位置记录建议。"""
    b = current_budget()
    if (b and b.governor and b.parallel_eligible and b.policy.mode == "observe"
            and b.finished is None):
        _decide(b, "catalog", True)


async def read_pair(name, first, second, *, serial_only=False):
    if name not in PAIRS:
        raise ValueError("未注册的读取组合")
    b = current_budget()
    native = name == "hybrid"
    if not b:
        if native:
            return await asyncio.gather(first(), second())
        return await first(), await second()
    controlled = not serial_only and enabled()
    managed = bool(b.governor and b.parallel_eligible and not serial_only)
    if managed and b.policy.mode == "observe" and b.finished is None:
        _decide(b, name, True)
    mode = "existing" if native else "parallel" if controlled else "serial"
    if managed and b.parallel_busy:
        mode = "serial"
    labels = PAIRS[name]
    stage = "preparation" if name == "preferences" else "search"
    indices = [None, None]
    failed = False

    async def read(index, work, submitted=None):
        nonlocal failed
        if submitted is not None:
            b.loop_turn.dispatch = max(b.loop_turn.dispatch or 0, b.elapsed_ms()-submitted)
        span = b.start(stage, labels[index]) if b else None
        if span:
            indices[index] = span.index
        try:
            if controlled:
                b.admit()
            with parent_span(span):
                result = await work()
        except BaseException as exc:
            if b:
                outcome = ("cancelled" if isinstance(exc, asyncio.CancelledError) else
                           "timeout" if isinstance(exc, (TimeoutError, LatencyBudgetExpired)) else "error")
                b.stop(span, outcome)
            # 向量侧故障只保留词法结果，不能吞掉回合截止或调用方取消。
            if name == "catalog" and index == 1 and isinstance(exc, Exception) and not isinstance(exc, LatencyBudgetExpired):
                failed = True
                logging.getLogger(__name__).warning("查询向量不可用，保留词法检索：%s", type(exc).__name__)
                return None
            raise
        if native and index == 1 and result is None:
            failed = True
            b.stop(span, "error")
        else:
            b.stop(span)
        return result

    async def both():
        submitted = b.elapsed_ms() if b.loop_turn else None
        tasks = [asyncio.create_task(read(0, first, submitted)), asyncio.create_task(read(1, second, submitted))]
        try:
            return tuple(await asyncio.gather(*tasks))
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run():
        if mode == "serial":
            return await read(0, first), await read(1, second)
        return await both()

    permit = None
    outcome = "error"
    if controlled:
        b.admit()
        if managed:
            permit = _decide(b, name, False)
            if permit is None:
                mode = "serial"
        b.parallel_busy = True
        if mode == "parallel":
            b.parallel_applied = True
    try:
        if not controlled:
            return await run()
        timer = asyncio.timeout(b.available_ms() / 1000)
        try:
            async with timer:
                result = await run()
        except TimeoutError:
            if not timer.expired():
                raise
            b.rejected += 1
            raise LatencyBudgetExpired("并行读取已耗尽工作时间，停止等待。") from None
        # 同步计算可能使事件循环来不及触发 timer，拒绝使用迟到结果。
        b.admit()
        outcome = "error" if failed else "ok"
        return result
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except (TimeoutError, LatencyBudgetExpired):
        outcome = "timeout"
        raise
    finally:
        if permit is not None:
            b.governor.release(permit, outcome)
        if controlled:
            b.parallel_busy = False
        if b and b.finished is None and any(i is not None for i in indices):
            b.joins.append((name, mode, indices))
