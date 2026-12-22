"""固定只读请求与可审计响应。只保留白名单中的有效枚举或输出摘要。"""
from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation
import json
import math
import time

from app.application.harness.degradation_learning import digest


def prompt(frame, arm):
    # 正常路径逐条给出报价。简答路径只返回已核对的规格，展示层从同一快照补齐报价。
    contract = ('只输出 JSON 对象 {"quotes":[逐字复制的两条完整报价行]}。' if arm == "normal"
                else '停止补搜。只输出 JSON 对象 {"ranked":[两个规格编号字符串]}。')
    return [{"role": "system", "content": "只按已核对报价由低到高排序，有到手价时按到手价，同价按规格编号升序。"
             "不得补充事实、交易或调用工具。" + contract},
            {"role": "user", "content": frame["query"] + "\n" + "\n".join(frame["lines"])}]


def expected(frame, arm):
    lookup = {line.split()[1]: line for line in frame["lines"]}
    if arm == "normal":
        return {"quotes": [lookup[sku] for sku in frame["ranked"]]}
    return {"ranked": frame["ranked"]}


def unique_fields(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("重复字段")
        result[key] = value
    return result


def billing(usage):
    if not isinstance(usage, dict):
        usage = {}
    inp, out, total = (usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
    if not (all(type(n) is int and 0 < n <= 10**9 for n in (inp, out, total)) and inp + out == total):
        inp = out = None
    # 只接收网关明确回传的美元费用。无精确微美元表示时不进行推算或抹零。
    try:
        value = Decimal(str(usage.get("cost_usd")))
        if not value.is_finite() or not 0 <= value <= 10**6 or value.as_tuple().exponent < -20:
            raise ValueError
        micros = value * 1_000_000
        cost = int(micros) if micros == int(micros) else None
    except (ValueError, InvalidOperation):
        cost = None
    return {"input": inp, "output": out, "cost_microusd": cost}


def measured(body, model, elapsed):
    if not isinstance(body, dict):
        raise ValueError("响应格式错误")
    choices = body.get("choices")
    request_id = body.get("id")
    if (body.get("model") != model or not isinstance(request_id, str) or not request_id.strip()
            or not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)):
        raise ValueError("模型身份或响应不匹配")
    choice = choices[0]
    message = choice.get("message")
    if (choice.get("finish_reason") != "stop" or not isinstance(message, dict)
            or message.get("role") != "assistant" or message.get("tool_calls")
            or message.get("function_call") or message.get("refusal")):
        raise ValueError("拒绝不完整输出或工具动作")
    text = message.get("content")
    if not isinstance(text, str):
        raise ValueError("正文缺失")
    try:
        answer = json.loads(text, object_pairs_hook=unique_fields, parse_constant=lambda x: None)
        answer_hash = digest(answer)
    except (ValueError, RecursionError):
        answer_hash = digest(["invalid", text])
    return dict(response_id=digest(request_id), answer=answer_hash, elapsed_ms=elapsed,
                **billing(body.get("usage")))


async def request(client, settings, messages):
    started = time.monotonic_ns()
    # 一次调用、无工具、无重试或重定向，故障立即终止整轮。
    async with asyncio.timeout(30):
        response = await client.post(settings.llm_base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + settings.llm_api_key},
            json={"model": settings.llm_model, "messages": messages, "temperature": 0,
                  "max_tokens": 384, "stream": False})
    elapsed = max(1, math.ceil((time.monotonic_ns() - started) / 1_000_000))
    response.raise_for_status()
    return measured(json.loads(response.content, object_pairs_hook=unique_fields), settings.llm_model, elapsed)


def simulated(frame, arm, repetition):
    # 时间及消耗是固定测试向量，不能替代供应商账本。
    compact = arm == "compact"
    return dict(response_id=None, answer=digest(expected(frame, arm)), elapsed_ms=(610 if compact else 980)
                + 10 * repetition, input=155 if compact else 160, output=25 if compact else 90,
                cost_microusd=205 if compact else 340)


def local_partial(frame, live):
    from types import SimpleNamespace
    from app.application.harness.graceful_degradation import GracefulReply
    # 实际格式化冻结报价，不测量摘要算法或引入额外模型请求。
    reply = SimpleNamespace(summary={}, lines=frame["lines"], _progress=lambda stage: None)
    start = time.monotonic_ns()
    text = GracefulReply.partial(reply, "answer_reserve")
    elapsed = math.ceil((time.monotonic_ns() - start) / 1_000_000)
    if text != frame["partial"]:
        raise ValueError("部分结果与冻结证据不符")
    return dict(response_id=None, answer=digest(text), elapsed_ms=elapsed if live else 0,
                input=0, output=0, cost_microusd=0)
