"""用受控向量验证模型边界，真实本地权重另行离线评测。"""
import asyncio
from unittest.mock import AsyncMock

import numpy as np
import pytest

from app.application.semantic_negotiation import EXAMPLES, SemanticNegotiation
from app.application.shopping_task import prepare_task
from tests.test_shopping_task import AGUIJournal, AGUIRuntime, make_orchestrator, turn


def fake():
    client = AsyncMock()
    index = {text:i for i,group in enumerate(EXAMPLES.values()) for text in group}
    client.embed_batch.side_effect = lambda texts: np.eye(len(EXAMPLES))[[index[t] for t in texts]]
    client.embed.return_value = np.eye(len(EXAMPLES))[0]
    return client


async def test_local_model_abstention_and_failure():
    client = fake()
    model = await SemanticNegotiation.build(client)
    for text in ["买 3 件", "取消订单", "please buy this", "不用换品牌", "第一款", "a"*181]:
        assert await model.suggest(text) is None
    client.embed.assert_not_called()
    n = len(EXAMPLES)
    neutral = np.eye(n)[list(EXAMPLES).index("other")]
    for vector in [[0]*n, [float("nan")]*n, [1,2], [1,1]+[0]*(n-2), [1]*n, neutral]:
        client.embed.return_value = vector
        assert await model.suggest("test") is None
    client.embed.side_effect = RuntimeError("offline")
    assert await model.suggest("test") is None
    client.embed_batch.side_effect = None
    client.embed_batch.return_value = [[0,1]]
    with pytest.raises(ValueError):
        await SemanticNegotiation.build(client)


async def test_single_flight_cancellation():
    started, release = asyncio.Event(), asyncio.Event()
    async def worker(text):
        started.set()
        await release.wait()
        return np.eye(len(EXAMPLES))[0]
    client = fake()
    client.embed.side_effect = worker
    model = await SemanticNegotiation.build(client)
    job = asyncio.create_task(model.suggest("one"))
    await started.wait()
    assert await model.suggest("two") is None
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    release.set()
    await asyncio.gather(*model.active)
    assert not model.active and client.embed.await_count == 1


async def test_confirmed_feedback_is_from_last_server_state(tmp_path):
    orch, agent, _ = make_orchestrator()
    agent.query = "背包"
    runtime = AGUIRuntime(AGUIJournal(tmp_path/"session.db"), orch)
    client = fake()
    runtime.semantic_negotiation = await SemanticNegotiation.build(client)
    await runtime.startup()
    try:
        initial = await turn(runtime, "a", "比较背包，单价不超过500元")
        client.embed.assert_not_called()
        state = await turn(runtime, "b", "Could I save some money?")
        task = state["shoppingTask"]
        assert task["modelSuggestion"] == "cheaper" and task["readOnly"] and task["stage"] == "clarify"
        assert task["terms"] == initial["shoppingTask"]["terms"] and not state["products"]
        assert agent.calls == 1
        await turn(runtime, "b", "Could I save some money?")
        assert client.embed.await_count == 1
        assert await runtime.journal.negotiation_context("s1", "other", "z") is None
        pending = await turn(runtime, "c", "采纳选购建议")
        assert pending["shoppingTask"]["pendingFeedback"] == "cheaper"
        final = await turn(runtime, "d", "第一款")
        assert final["products"] and final["shoppingTask"]["terms"]["price_max_major"] == 218.99
        assert all(p["pricing"]["unit_major"] < 219 for p in final["products"])
        await turn(runtime, "e", "Can we lower the cost?")
        dismissed = await turn(runtime, "f", "忽略选购建议")
        assert dismissed["shoppingTask"]["terms"] == final["shoppingTask"]["terms"]
        assert agent.calls == 2
        stale = await turn(runtime, "g", "采纳选购建议")
        assert stale["shoppingTask"]["ignoredSuggestion"] and not stale["products"]
    finally:
        await runtime.shutdown()


def test_conflicting_or_untrusted_suggestions():
    old = dict(prepare_task({}, "比较背包，单价不超过500元"), candidates=["P1001"],stage="review")
    previous = {"shoppingTask":old}
    for text, match, code in [("改寄日本",old,"batch"),("继续看看",old,"pay"),
                              ("继续看看",dict(old,stage="empty"),"batch"),("换一批",old,"cheaper")]:
        result = prepare_task(previous,text,suggestion=(match,code,text))
        assert "modelSuggestion" not in result
    for kwargs in ({"automatic":True},{"resume":True}):
        assert "modelSuggestion" not in prepare_task(previous,"继续看看",suggestion=(old,"batch","继续看看"),**kwargs)
