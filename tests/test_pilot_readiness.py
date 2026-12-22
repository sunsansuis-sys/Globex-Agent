"""试点准入的确定性故障注入，不使用外部服务。"""
import asyncio
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from app.infrastructure.queue.redis_stream_queue import RedisStreamTaskQueue, _STREAM
from app.infrastructure.shared_throttle import GatewayQuotaTimeout, GatewayQuotaUnavailable, RedisGatewayThrottle


@pytest.mark.parametrize("wait,operation,expected", [
    (.03, 1, GatewayQuotaTimeout), (1, .03, GatewayQuotaUnavailable),
])
@pytest.mark.parametrize("late_response", [False, True])
async def test_limit_cause_and_local_recovery(wait, operation, expected, late_response):
    calls = []

    async def command(script, *args):
        calls.append(script)
        if len(calls) == 1:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                if not late_response:
                    raise
        return [1, 0]

    quota = RedisGatewayThrottle(SimpleNamespace(eval=command), 1, 0, namespace="test",
                                 wait_timeout_seconds=wait, operation_timeout_seconds=operation)
    with pytest.raises(expected):
        async with quota.slot():
            pytest.fail("超时不得放行")
    async with quota.slot():
        assert len(calls) == 3


async def test_upstream_timeout_is_not_wait_deadline():
    client = SimpleNamespace(eval=AsyncMock(side_effect=[TimeoutError(), 1]))
    quota = RedisGatewayThrottle(client, 1, 0, namespace="test", wait_timeout_seconds=.5)
    with pytest.raises(GatewayQuotaUnavailable):
        async with quota.slot():
            pytest.fail("上游超时不得放行")


async def test_partial_read_delivers_first_stream_even_when_second_fails():
    stopped = asyncio.Event()
    client = AsyncMock()
    queue = RedisStreamTaskQueue(client)
    queue.ensure_group = AsyncMock()
    queue.claim_stale = AsyncMock(return_value=[])
    queue._handle_one = AsyncMock()
    client.xpending_range.return_value = []
    async def read(group, consumer, streams, count):
        if _STREAM in streams:
            return [(_STREAM, [("1-0", {"payload": "fixture"})])]
        stopped.set()
        raise ConnectionError()
    client.xreadgroup.side_effect = read
    await asyncio.wait_for(queue.consume("local", AsyncMock(), stopped.is_set, concurrency=2), 2)
    queue._handle_one.assert_awaited_once()
    assert queue._handle_one.await_args.args[:2] == (_STREAM, "1-0")


def test_ci_covers_delivery_and_runtime():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root/".github/workflows/buyer-journey.yml").read_bytes(),Loader=yaml.BaseLoader)
    paths = ["Dockerfile","docker/docker-compose.yaml","start-all.ps1","scripts/start-local.ps1",
             "scripts/data_snapshot.py","scripts/delivery_check.py","scripts/delivery_drill.py",
             "scripts/acp_sandbox.py","scripts/build_product_media.py"]
    for event in ("push","pull_request"):
        rules = workflow["on"][event]["paths"]
        assert all(any(fnmatchcase(p, rule) for rule in rules) for p in paths)
    job = workflow["jobs"]["business"]["steps"][-1]["run"]
    for suite in ("pilot_readiness","shared_throttle","queue_api","queue_retention","model_stream_lifecycle"):
        assert f"tests/test_{suite}.py" in job


def test_preflight_validates_revocations_and_endpoint():
    from scripts.delivery_check import deployment
    for value in ("redis://", "redis://fixture:abc", "redis://fixture:0", "http://fixture"):
        assert not deployment({"REDIS_URL": value})["queue_configured"]
    assert deployment({"REDIS_URL": "rediss://fixture:6379"})["queue_configured"]
    assert not deployment({"IDENTITY_REVOKED_THROUGH": '{"fixture":false}'})["revocations_valid"]
    assert deployment({"IDENTITY_REVOKED_THROUGH": '{"fixture":1000}'})["revocations_valid"]
