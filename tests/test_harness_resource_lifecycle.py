"""资源生命周期回归。用手动时钟复现回收中重入、取消和慢消费者。"""
import asyncio
import gc
import json
import secrets
import weakref
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.application.agents.context_service import ContextService
from app.application.agents.main_agent import SessionRegistry
from app.application.agents.orchestrator import MainAgentOrchestrator
from app.domain.session.ports.session_store import SessionNotFound
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.persistence.json_file_stores import JsonFileSessionStore
from app.infrastructure.resource_lifecycle import ResourcePolicy
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from tests.test_session_fencing import LocalFactory, registry_agent


def runtime(mode="enforce", store=None):
    registry = SessionRegistry(LocalFactory(), store)
    policy = ResourcePolicy(mode, max_idle=2, idle_seconds=10, stale_seconds=5)
    runner = MainAgentOrchestrator(registry, TradeEventBus(), None, resource_policy=policy)
    if runner.resources:
        runner.resources.clock = lambda: 0
    return runner


class Agent:
    def __init__(self):
        self.model = NS(client=NS(close=AsyncMock()))


def seed(runner, key):
    agent = Agent()
    runner._sessions._agents[key] = agent
    runner._sessions._claims[key] = object()
    runner.resources.saved(key)
    return agent


def test_policy(monkeypatch):
    monkeypatch.delenv("RESOURCE_LIFECYCLE_MODE", raising=False)
    assert load_settings(require_llm_key=False).resource_policy.mode == "off"
    assert runtime("off").resources is None
    monkeypatch.setenv("RESOURCE_LIFECYCLE_MODE", "observe")
    assert load_settings(require_llm_key=False).resource_policy.mode == "observe"
    for invalid in [dict(mode="auto"), dict(max_idle=True), dict(stale_seconds=0),
                    dict(interval_seconds=-1), dict(idle_seconds=1.5)]:
        with pytest.raises(ValueError):
            ResourcePolicy(**invalid)


async def test_real_store_restore_and_cancelled_save(tmp_path):
    store = JsonFileSessionStore(tmp_path)
    runner = runtime(store=store)
    registry, control = runner._sessions, runner.resources
    try:
        original = await registry_agent(registry)
        original.state.middle_context["visits"] = 1
        control.clock = lambda: 20
        await control.sweep()
        assert registry._agents["session"] is original
        assert control.snapshot()["history"][-1]["long_busy"] == 1
        assert await registry.persist("session")
        control.clock = lambda: 30
        await control.sweep()
        assert not registry._agents and not registry._claims
        restored = await registry_agent(registry)
        assert restored is not original and restored.state.middle_context["visits"] == 1
        assert registry._claims["session"].fence > 1
        store.save_claim = AsyncMock(side_effect=asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await registry.persist("session")
        assert not registry._agents and not control._busy and not control._idle
    finally:
        await store.close()


async def test_observe_retains_cache_and_limits_history():
    runner = runtime("observe")
    for i in range(4):
        seed(runner, str(i))
    for _ in range(70):
        await runner.resources.sweep()
    snapshot = runner.resources.snapshot()
    assert len(snapshot["history"]) == 60
    assert snapshot["history"][-1]["candidates"] == 2
    assert len(runner._sessions._agents) == 4 and snapshot["totals"]["capacity"] == 0


async def test_lock_survives_waiter_handoff_and_lru():
    runner = runtime()
    for key in "abc":
        seed(runner, key)
    lock = runner._session_locks.setdefault("a", asyncio.Lock())
    async with lock:
        waiter = asyncio.create_task(lock.acquire())
        await asyncio.sleep(0)
        await runner.resources.sweep()
        assert set(runner._sessions._agents) == {"a", "c"}
    assert runner._session_locks.setdefault("a", asyncio.Lock()) is lock
    await waiter
    lock.release()
    del lock
    gc.collect()
    assert not runner._session_locks


async def test_new_claim_during_close_and_refreshed_candidate():
    runner = runtime()
    first = seed(runner, "first")
    second = seed(runner, "second")
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow_close():
        started.set()
        await resume.wait()

    first.model.client.close.side_effect = slow_close
    runner.resources.clock = lambda: 10
    sweep = asyncio.create_task(runner.resources.sweep())
    await asyncio.wait_for(started.wait(), 1)
    assert "first" not in runner._sessions._claims
    replacement = seed(runner, "first")
    runner.resources.acquire("second")
    runner.resources.saved("second")
    resume.set()
    await sweep
    assert runner._sessions._agents["first"] is replacement
    assert set(runner._sessions._claims) == {"first", "second"}
    second.model.client.close.assert_not_awaited()
    runner.resources.clock = lambda: 15
    await runner.resources.sweep()
    assert runner.resources.snapshot()["history"][-1]["retained"] == 1
    ref = weakref.ref(first)
    del first
    gc.collect()
    assert ref() is None


async def test_close_failure_does_not_skip_fallback_or_next_agent():
    runner = runtime()
    model = seed(runner, "broken").model
    model.client.close.side_effect = RuntimeError("sensitive")
    other = NS(close=AsyncMock())
    model._fallback = NS(client=model.client, _fallback=NS(client=other))
    remaining = seed(runner, "remaining")
    runner.resources.clock = lambda: 10
    await runner.resources.sweep()
    model.client.close.assert_awaited_once()
    other.close.assert_awaited_once()
    remaining.model.client.close.assert_awaited_once()
    assert runner.resources.snapshot()["totals"]["close_errors"] == 1
    assert not runner._sessions._claims


async def test_progress_and_stalled_backplane_are_diagnostic_only():
    runner = runtime()
    bus = runner._bus
    idle, stalled, progressing = [bus.subscribe(key) for key in ("idle", "stalled", "progressing")]
    for q in (stalled, progressing):
        q.put_nowait(1)
        q.put_nowait(2)
    blocker = asyncio.Event()

    async def publish(event):
        await blocker.wait()

    bus.attach_backplane(NS(publish=publish))
    bus.publish("other", "token.delta", {})
    await runner.resources.sweep()
    await progressing.get()
    runner.resources.clock = lambda: 5
    await runner.resources.sweep()
    sample = runner.resources.snapshot()["history"][-1]
    assert sample["stalled_queues"] == sample["long_tasks"] == 1
    assert sample["queued"] == sample["subscriptions"] == 3 and idle.empty()
    assert not next(iter(bus._pending)).cancelled()
    await bus.shutdown(timeout=0)
    await runner.resources.sweep()
    assert not bus._pending and not bus._subscribers and not runner.resources._seen


async def test_broadcast_error_consumed():
    bus = TradeEventBus()
    bus.attach_backplane(NS(publish=AsyncMock(side_effect=ValueError("synthetic"))))
    bus.publish("session", "error", {})
    await bus.shutdown()
    assert bus.broadcast_errors == 1 and not bus._pending


async def test_cancel_before_first_context_step_unlocks():
    runner = runtime()
    store = NS(context_operation=AsyncMock(side_effect=SessionNotFound()),
               load=AsyncMock(return_value=None),
               create_context_operation=AsyncMock(return_value=({"operation_id": "test"}, True)))
    service = ContextService(runner, store, None)
    await service.start("session", "buyer", "request", 1)
    lock = runner._session_locks["session"]
    assert lock.locked()
    await service.shutdown()
    assert not service.tasks and not lock.locked()


async def test_worker_capacity_and_idempotent_stop():
    runner = runtime()
    control = runner.resources
    control.start()
    control.start()
    try:
        await asyncio.sleep(0)
        for i in range(68):
            seed(runner, str(i))
        async with asyncio.timeout(3):
            while len(runner._sessions._agents) > 2:
                await asyncio.sleep(0)
        assert control.snapshot()["totals"]["capacity"] == 66
    finally:
        await control.stop()
        await control.stop()
    assert control._task is None


async def test_metrics_require_authorization_and_hide_identifiers():
    api = FastAPI()
    register_rsi_routes(api)
    runner = runtime("observe")
    seed(runner, "private-session")
    runner._injected_preferences["private-session"] = "secret-preference"
    runner._sessions._claims["orphan"] = object()
    api.state.resources = runner.resources
    await runner.resources.sweep()
    api.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    api.state.metrics_reader_buyers = ("ops",)
    path = "/commerce/rsi/latency"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        assert (await client.get(path)).status_code == 401
        response = await client.get(path, headers={"Authorization": "Bearer "+api.state.identity_policy.issue("ops")})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()["resource_lifecycle"]
    assert data["history"][-1]["unpaired"] == 1
    assert "private-session" not in json.dumps(data) and "secret-preference" not in response.text
