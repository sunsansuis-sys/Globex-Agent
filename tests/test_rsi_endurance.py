"""长周期测试聚焦跨周期状态和事务边界。所有模型评测均使用隔离矩阵。"""
import asyncio
import json
import os
from pathlib import Path
import sqlite3

import pytest

from app.application import rsi_scheduler as scheduler
from app.infrastructure.rsi_schedule_store import CYCLE_WINDOW
from scripts import meta_optimizer
from tests.test_rsi_scheduler import inbox, worker, fixture
from tests.test_rsi_experiment import inputs, exp, fake


async def test_write_failure_replays_next_tick_without_reexecution(inbox, tmp_path, monkeypatch):
    service = worker(tmp_path)
    finish = service.store.finish
    failures = 2

    def flaky(*args, **kwargs):
        nonlocal failures
        if failures:
            failures -= 1
            raise sqlite3.OperationalError("temporary")
        return finish(*args, **kwargs)

    monkeypatch.setattr(service.store, "finish", flaky)
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError):
            await service.tick()
        assert service.store.status()["counts"] == {"running": 1}
    assert (await worker(tmp_path, group="new").tick())["results"][0]["decision"] == "draft"
    assert (await service.tick())["status"] == "idle"
    view = service.store.status()
    assert view["jobs"][0]["attempt"] == 1
    assert view["health"]["scanErrors"] == 2 and view["health"]["reconciled"] == 1


async def test_idle_cache_is_content_bound_and_revalidates_claim(tmp_path, monkeypatch):
    (tmp_path/"inbox").mkdir()
    fixture(tmp_path)
    folder = (tmp_path/"source").rename(tmp_path/"inbox/entry")
    path = folder/"manifest.json"
    service = worker(tmp_path)
    assert (await service.tick())["decision"] == "draft"
    assert (await service.tick())["scan"]["reused"] == 1
    original = path.stat()
    path.write_bytes(path.read_bytes().replace(b'"dev"', b'"all"'))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert (await service.tick())["decision"] == "draft"
    assert service.store.status()["scan"]["reused"] == 0
    path.write_bytes(path.read_bytes().replace(b'"all"', b'"smoke"'))
    claim = service.store.claim

    def swap(*args, **kwargs):
        result = claim(*args, **kwargs)
        path.write_bytes(path.read_bytes().replace(b'"smoke"', b'"dev"'))
        return result

    monkeypatch.setattr(service.store, "claim", swap)
    monkeypatch.setattr(meta_optimizer, "generate", lambda *a, **kw: pytest.fail("不得运行过期输入"))
    assert (await service.tick())["error"] == "execution"


async def test_health_is_bounded_and_cancellation_is_visible(inbox, tmp_path, monkeypatch):
    service = worker(tmp_path)
    service.store.pause(True)
    for i in range(CYCLE_WINDOW+3):
        service.store.record_cycle("scan_error" if i < 3 else "idle", i)
    assert (await service.tick())["status"] == "paused"
    view = service.store.status()["health"]
    assert view["samples"] == CYCLE_WINDOW and not view["scanErrors"] and view["last"] == "paused"
    assert view["peakMs"] >= view["p95Ms"] > 0
    service.store.pause(False)

    async def cancel(*a, **kw):
        raise asyncio.CancelledError

    monkeypatch.setattr(meta_optimizer, "generate", cancel)
    with pytest.raises(asyncio.CancelledError):
        await service.tick()
    assert service.store.status()["health"]["cancelled"] == 1
    assert (await service.tick())["results"][0]["error"] == "interrupted"


async def test_missing_measurement_does_not_repeat_evaluation(inputs, monkeypatch):
    root, traces = inputs
    calls = fake(monkeypatch, "win")
    await exp.prepare(root, traces)
    await exp.measure(root, "smoke")
    (root/"measurements/g01").rename(root/"missing")
    for action in (exp.verify, exp.recover):
        with pytest.raises(ValueError, match="快照缺少对应测量"):
            await action(root)
    with pytest.raises(ValueError, match="快照缺少对应测量"):
        await exp.measure(root, "smoke")
    assert len(calls) == 1


@pytest.mark.parametrize("tamper", [False, True])
async def test_interrupted_checkpoint_only_promotes_exact_bytes(inputs, monkeypatch, tamper):
    root, traces = inputs
    await exp.prepare(root, traces)
    calls = fake(monkeypatch, "win")
    rename = Path.rename

    def interrupt(path, target):
        if path.name == ".g01.pending":
            raise OSError("interrupted")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt)
        with pytest.raises(OSError):
            await exp.measure(root, "smoke")
    with pytest.raises(ValueError, match="recover"):
        await exp.verify(root)
    pending = root/"checkpoints/.g01.pending"
    if tamper:
        (pending/"summary.json").write_bytes(b"{}")
        with pytest.raises(ValueError):
            await exp.recover(root)
        assert pending.exists() and not (root/"checkpoints/g01").exists()
    else:
        assert (await exp.recover(root))["status"] == "partial"
        assert (await exp.verify(root))["points"][0]["wins"] == 1
        with pytest.raises(ValueError):
            await exp.recover(root)
    assert len(calls) == 1


async def test_stop_on_regression_preserves_history_across_resume(inputs, monkeypatch):
    root, traces = inputs
    await exp.prepare(root, traces)
    calls = fake(monkeypatch, "loss", "win")
    result = await exp.measure(root, "smoke", remaining=True, stop_on_regression=True)
    assert result["status"] == "partial" and len(calls) == 1
    assert await exp.measure(root, "smoke", remaining=True, stop_on_regression=True) == result
    assert len(calls) == 1
    assert not (root/"measurements/g02").exists()
    result = await exp.measure(root, "smoke")
    view, = (await exp.catalog(root.parent.parent))["experiments"]
    assert result["status"] == "smoke_only" and len(calls) == 2
    assert view["stability"]["regressions"] == [1] and view["stability"]["latestLost"] == 0
    assert "stability" not in json.loads((root/"checkpoints/g02/summary.json").read_bytes())
    assert not result["published"] and not result["benefit_confirmed"]
