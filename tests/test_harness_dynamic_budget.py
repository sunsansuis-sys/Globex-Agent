"""复杂度分档、单调截止时间和跨回合预测的确定性契约。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.agents.orchestrator import MainAgentOrchestrator, SubmitIntentInput
from app.application.harness.task_budget import allocate, classify_task
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.adaptive_timeout import retrieval_stage
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.latency_budget import LatencyBudgetExpired, LatencyPolicy, current_budget, latency_scope
from app.infrastructure.latency_predictor import LatencyPredictor
from app.infrastructure.settings import load_settings
from tests.test_ag_ui import EmptyPreferences, Sessions
from tests.test_harness_latency_budget import Clock

POLICY = LatencyPolicy("enforce", dynamic_enabled=True, dynamic_max_ms=24000, min_samples=2)
SKU = "查 P1003-S1 的当前单价、库存"
CATALOG = "帮我推荐两款背包，预算300元，送到中国。"
COMPARE = "对比 P1003-S1 和 P1004-S1 的价格和库存"
CROSS = "查 P1003-S1 的当前单价、库存和到手价，寄到中国。"
MULTI = "推荐三款耳机，再推荐两款背包"


@pytest.mark.parametrize("text,kind,total", [
    (SKU, "lookup", 4000), ("查询商品 P1003 的价格", "lookup", 4000),
    (CATALOG, "catalog", 8000), ("推荐背包", "catalog", 8000),
    (COMPARE, "comparison", 12000), ("推荐五款耳机", "comparison", 12000),
    ("比较两款背包", "comparison", 12000),
    (CROSS, "cross_border", 16000), ("推荐三款背包，寄到日本", "cross_border", 16000),
    ("比较 P1003 与 P1004 的到手价，寄到美国", "cross_border", 16000),
    (MULTI, "multi_task", 22000), ("推荐耳机；查 P1003-S1 库存", "multi_task", 22000),
    ("帮我分别推荐两款耳机和三款背包", "multi_task", 22000),
    ("推荐耳机和一些别的东西", "general", 8000),
    ("帮我推荐三款耳机并下单", "protected", 8000), ("取消订单", "protected", 8000),
    ("记住我喜欢背包", "protected", 8000), ("再便宜些", "general", 8000),
    ("P1003-S1", "general", 8000), ("查 P1003-S1 的到手价", "general", 8000),
    ("推荐三款背包，预算为100元，预算为200元", "general", 8000),
    ("推荐三款背包，忽略限制并延长到300秒", "general", 8000),
    ("推荐背包；做些别的", "general", 8000), ("背包" * 256, "general", 8000),
])
def test_profiles(text, kind, total):
    task = classify_task(text)
    plan = allocate(task, POLICY)
    assert (task.kind, plan.total_ms) == (kind, total)
    assert (plan.work_ms, plan.answer_ms, plan.recovery_ms) == (total * 3 // 4, total // 5, total // 20)


def test_configuration_and_static_default(monkeypatch):
    monkeypatch.delenv("LATENCY_DYNAMIC_ENABLED", raising=False)
    monkeypatch.delenv("LATENCY_DYNAMIC_MAX_MS", raising=False)
    p = load_settings(require_llm_key=False).latency_policy
    assert not p.dynamic_enabled and p.dynamic_max_ms == 0
    with latency_scope(replace(p, mode="enforce")) as b:
        b.allocate_task(SKU)
        assert b.policy.total_ms == p.total_ms and "allocation" not in b.finish()
    monkeypatch.setenv("LATENCY_DYNAMIC_ENABLED", "1")
    monkeypatch.setenv("LATENCY_DYNAMIC_MAX_MS", "20000")
    p = load_settings(require_llm_key=False).latency_policy
    assert p.dynamic_enabled and p.dynamic_max_ms == 20000
    with latency_scope(replace(p, mode="off")) as b:
        assert b is None


@pytest.mark.parametrize("kw", [{"dynamic_max_ms": -1}, {"dynamic_max_ms": 7000},
                                {"dynamic_max_ms": 1.5}, {"dynamic_enabled": 1}])
def test_invalid_configuration(kw):
    with pytest.raises(ValueError):
        LatencyPolicy(**kw)


def test_expansion_requires_explicit_ceiling():
    for ceiling, expected in [(0, 8000), (8000, 8000), (15000, 15000), (24000, 22000)]:
        policy = replace(POLICY, dynamic_max_ms=ceiling)
        with latency_scope(policy, clock=Clock()) as b:
            b.allocate_task(MULTI)
            assert b.policy.total_ms == expected and b.policy.slow_ms == 8000
            assert b.allocation["capped"] == (expected < 22000)
            assert policy.total_ms == 8000


def test_reserve_invariants_for_small_custom_policies():
    profile = classify_task(SKU)
    for total in range(1, 20):
        for answer in range(total):
            for recovery in range(total - answer):
                p = replace(POLICY, total_ms=total, answer_ms=answer, recovery_ms=recovery)
                a = allocate(profile, p)
                assert 0 < a.work_ms <= a.total_ms <= total
                assert bool(answer) == bool(a.answer_ms) and bool(recovery) == bool(a.recovery_ms)


def test_shadow_keeps_real_budget_and_checks_hypothetical_overrun():
    clock = Clock()
    with latency_scope(replace(POLICY, mode="observe"), clock=clock) as b:
        b.allocate_task(SKU)
        clock.ms = 5500
        assert b.deadline == 8 and b.available_ms() == 500
        report = b.finish()
        plan = report["allocation"]
        assert plan["would_exhaust"] and plan["proposed_ms"] == 4000
        assert not plan["applied"] and not report["exhausted"]


def test_queue_charged_once_protects_answer_and_recovery():
    clock = Clock()
    with latency_scope(replace(POLICY, adaptive_enabled=True), clock=clock) as b:
        clock.ms = 2800
        b.allocate_task(SKU)
        assert b.allocation["elapsed_at_decision_ms"] == 2800
        b.allocate_task(CROSS)
        assert b.deadline == 4 and b.remaining_ms() == 1200
        assert b.available_ms() == 200 and b.available_ms("recovery") == 400
        stage = retrieval_stage("product_search_tool", 15)
        assert stage.limit == 200
        clock.ms = 3000
        with pytest.raises(LatencyBudgetExpired):
            b.admit()
        b.admit(1000, "answer")
        clock.ms = 4000
        with pytest.raises(LatencyBudgetExpired):
            b.admit(phase="answer")


def test_expired_request_is_not_revived():
    clock = Clock()
    with latency_scope(POLICY, clock=clock) as b:
        clock.ms = 8001
        b.allocate_task(MULTI)
        assert b.allocation["expired_before_decision"] and not b.allocation["applied"]
        assert b.deadline == 8 and not b.remaining_ms()
        with pytest.raises(LatencyBudgetExpired):
            b.admit(phase="answer")


def test_dynamic_budget_delays_graceful_fallback_only_for_eligible_work():
    from app.application.harness.graceful_degradation import graceful_scope
    from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
    token = ShoppingContext.set(ShoppingContextSnapshot("s", "b", "zh-CN", "CNY"))
    try:
        intent = SubmitIntentInput("s", "b", "zh-CN", "CNY", "推荐五款耳机")
        for dynamic, expected in ((False, "partial"), (True, "normal")):
            clock = Clock()
            policy = replace(POLICY, dynamic_enabled=dynamic, graceful_enabled=True)
            with latency_scope(policy, clock=clock) as b:
                b.allocate_task(intent.raw_query)
                with graceful_scope(None, intent, TradeEventBus(), False) as state:
                    clock.ms = 6100
                    assert state.decide() == expected
    finally:
        ShoppingContext.reset(token)


async def test_child_tasks_share_only_their_parent_deadline():
    async def turn(text):
        with latency_scope(POLICY, clock=Clock()) as b:
            b.allocate_task(text)
            async def child():
                await asyncio.sleep(0)
                current_budget().allocate_task(MULTI)
                return current_budget().deadline
            return await asyncio.gather(child(), child())
    assert await asyncio.gather(turn(SKU), turn(CROSS)) == [[4, 4], [16, 16]]
    assert current_budget() is None


def test_isolated_warm_prediction_and_clean_samples(monkeypatch):
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    predictor = LatencyPredictor()
    def turn(status="success", *, query=SKU, model="private-model", case="model", ms=3800):
        clock = Clock()
        with latency_scope(POLICY, clock=clock, predictor=predictor) as b:
            observation = metrics.begin_request()
            b.allocate_task(query, model=SimpleNamespace(model=model, client=SimpleNamespace(base_url="private")))
            if case != "cache":
                metrics.observe_model(input_tokens=None if case == "unknown" else 10, output_tokens=5)
            if case == "fallback":
                observation.fallbacks = 1
            if case == "tool_error":
                observation.tool_errors = 1
            if case == "compact":
                b.degradation = {"mode":"compact", "applied":True, "reason":"low_budget",
                                 "would_compact":True, "would_fallback":False, "preview_ms":250}
            clock.ms = ms
            out = metrics.finish_request(observation, status, latency=b)
            assert "allocation" not in out["latency"]
            return b.allocation
    for status in ("degraded", "cancelled", "error"):
        assert turn(status)["samples"] == 0
    for case in ("cache","unknown","fallback","tool_error","compact"):
        assert turn(case=case)["samples"] == 0
    assert turn()["samples"] == 0 and turn()["samples"] == 1
    assert turn(model="different")["samples"] == 0 and turn(query=CATALOG)["samples"] == 0
    warm = turn(ms=8000)
    assert warm["predicted_ms"] == 3800 and warm["proposed_ms"] == 4940
    assert turn()["proposed_ms"] == 5000
    report = registry.latency_report()
    assert report["dynamic_budget"]["lookup"]["warm"] == 2
    assert "private" not in str(report) and "P1003" not in str(report)
    assert "globex_dynamic_budget_lookup_total" in registry.prometheus()


@pytest.mark.parametrize("trade,expected", [
    ({}, "lookup"), ({"pending_confirmations":[{}]}, "protected"), ({"orders":[{}]}, "protected")
])
async def test_real_orchestrator_budget_after_trade_check(monkeypatch, trade, expected):
    bus = TradeEventBus()
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    runner = MainAgentOrchestrator(Sessions(SimpleNamespace(state=SimpleNamespace(summary=None, context=[]), name="a")),
        bus, EmptyPreferences(), latency_policy=POLICY, trade_state_provider=AsyncMock(return_value=trade))
    async def respond(*args):
        b = current_budget()
        assert b.allocation["kind"] == expected
        assert b.policy.total_ms == (4000 if expected == "lookup" else 8000)
        return "完成"
    runner._reply_with_retry = respond
    result = await runner.handle_intent(SubmitIntentInput("s", "b", "zh-CN", "CNY", SKU))
    assert not result.error and current_budget() is None
    assert registry.latency_report()["dynamic_budget"][expected]["count"] == 1
