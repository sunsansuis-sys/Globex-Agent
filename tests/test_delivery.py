"""G5 验证。真实 SQLite 和本地 ASGI，不把模拟的 Redis 传输当作真实验收。"""
import asyncio
from contextlib import closing
import json
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.agent_runtime import AGUIRuntime
from app.domain.queue.ports.task_queue import IntentTask, QueueDelivery
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.delivery_health import probe
from app.infrastructure.delivery_metrics import report, reference
from app.infrastructure.identity import IdentityPolicy, IdentityError
from app.infrastructure.queue.redis_stream_queue import RedisStreamTaskQueue, PermanentTaskError
from app.infrastructure.runtime_version import app_source_fingerprint
from scripts.data_snapshot import backup, restore
from scripts.delivery_check import deployment, load_check
from tests.test_ag_ui_journal import body, ControlledOrchestrator, application
from tests.test_automations import definition, real_time_service  # noqa: F401
from tests.test_identity import secured, auth  # noqa: F401
from tests.trade_test_helpers import confirmation_env  # noqa: F401


async def test_readiness_is_separate_from_liveness_and_masks_errors(secured):
    client, c = secured.client, secured.container
    assert (await client.get("/livez")).status_code == 200
    assert (await client.get("/readyz")).status_code == 503
    c.task_queue = SimpleNamespace(depth=AsyncMock(side_effect=ConnectionError("private-text")))
    c.db_engine = SimpleNamespace(connect=lambda: (_ for _ in ()).throw(ValueError("private-text")))
    reply = await client.get("/health")
    assert reply.status_code == 503 and "private-text" not in reply.text
    assert reply.json()["queue_depth"] is None and reply.json()["database"]=="error"
    assert (await client.get("/livez")).status_code == 200


async def test_signed_operator_sees_window_but_no_free_text(secured,tmp_path):
    api=secured.client._transport.app
    api.state.delivery_journal=journal=AGUIJournal(tmp_path/"ops.db")
    api.state.metrics_reader_buyers=("ops",)
    await journal.reserve(body(query="private-text"),"b1","lease",-1)
    await journal.recover_expired()
    endpoint="/commerce/rsi/latency"
    assert (await secured.client.get(endpoint,headers=auth())).status_code==403
    reply=await secured.client.get(endpoint,headers=auth("ops"))
    assert reply.status_code==200 and reply.headers["cache-control"]=="no-store"
    data=reply.json()["delivery"]
    assert "private-text" not in reply.text and data["recent"][0]["ref"]==reference("r1")
    assert data["channels"]["web"]["faults"]=={"interrupted":1}


async def test_dependency_timeout_is_bounded_and_model_is_unknown(secured,tmp_path):
    c=secured.container
    c.ag_ui_runtime=SimpleNamespace(journal=AGUIJournal(tmp_path/"probe.db"))
    await c.ag_ui_runtime.journal.initialize()
    c.product_repo=SimpleNamespace(find_by_id=AsyncMock(return_value=object()))
    assert (await secured.client.get("/readyz")).status_code==200
    c.cache=SimpleNamespace(enabled=True,ping=lambda:asyncio.sleep(60))
    data,ready=await asyncio.wait_for(probe(c,timeout=.1),2)
    assert not ready and data["redis"]=="timeout" and data["model_check"]=="unknown"


async def test_resume_is_counted_once_without_duplicate_execution(tmp_path):
    journal=AGUIJournal(tmp_path/"ops.db")
    orchestrator=ControlledOrchestrator()
    runtime=AGUIRuntime(journal,orchestrator)
    await runtime.startup()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application(runtime)),base_url="http://test") as client:
        for _ in range(2):
            assert (await client.post("/commerce/ag-ui/run",json=body())).status_code==200
        assert (await client.get("/commerce/ag-ui/runs/r1/events?buyer_id=b1&after=1")).status_code==200
        assert (await client.get("/commerce/ag-ui/runs/r1/events?buyer_id=b2&after=1")).status_code==403
    group=(await report(AGUIJournal(journal.path)))["channels"]["web"]
    assert group["success"]["first_count"]==group["reconnects"]==orchestrator.calls==1
    assert group["resume_p95_ms"] is not None and group["all"]["p95_ms"]>=group["all"]["first_p95_ms"]
    await runtime.shutdown()


async def test_automation_group_is_trusted(real_time_service):
    service,_=real_time_service
    saved=await service.save("b",definition(),"save")
    await service.store.manual(saved["id"],"b","run",1)
    await service.execute(await service.store.claim("worker"))
    await asyncio.gather(*(entry.task for entry in service.runtime.running.values()))
    groups=(await report(service.runtime.journal))["channels"]
    assert groups["automation"]["success"]["count"]==1 and not groups["web"]["all"]["count"]


async def test_missing_consumer_group_is_not_healthy():
    client=SimpleNamespace(xinfo_groups=AsyncMock(return_value=[]))
    queue=RedisStreamTaskQueue(client)
    with pytest.raises(RuntimeError):
        await queue.probe_depth()


@pytest.mark.parametrize("scenario",["ack_lost","permanent","transient"])
async def test_worker_delivery_status_does_not_replay_acknowledged_result(tmp_path,scenario):
    queue=RedisStreamTaskQueue(AsyncMock())
    queue.metrics_journal=AGUIJournal(tmp_path/"ops.db")
    queue.get_status=AsyncMock(return_value=None)
    queue.set_status=AsyncMock()
    queue._dead_letter=AsyncMock()
    queue._ack=AsyncMock(side_effect=ConnectionError("synthetic"))
    queue._release=AsyncMock()
    task=IntentTask("test","session","buyer","zh-CN","CNY","private-text")
    message=QueueDelivery("stream","1",json.dumps(task.to_dict()))
    handler=AsyncMock(return_value="private-text")
    if scenario=="permanent":
        handler.side_effect=PermanentTaskError("version")
    if scenario=="transient":
        handler.side_effect=TimeoutError()
    await queue._handle_one("stream","1",{},handler,1 if scenario=="ack_lost" else 3,delivery=message)
    states=[call.args[0].state for call in queue.set_status.await_args_list]
    data=await report(queue.metrics_journal)
    assert "private-text" not in json.dumps(data)
    assert queue._dead_letter.await_count==int(scenario=="permanent")
    if scenario=="ack_lost":
        assert states==["running","done"]
        queue.get_status.return_value=SimpleNamespace(state="done")
        queue._ack.side_effect=None
        await queue._handle_one("stream","1",{},handler,1,delivery=message)
        assert handler.await_count==1 and data["channels"]["queue"]["success"]["count"]==1
    elif scenario=="transient":
        assert states==["running","retrying"] and data["channels"]["queue"]["faults"]=={"network":1}
    else:
        assert data["channels"]["queue"]["failed"]["count"]==1


async def test_window_is_bounded(tmp_path):
    journal=AGUIJournal(tmp_path/"ops.db")
    async with journal._db(True) as db:
        await db.executemany("INSERT INTO delivery_window(ref,channel,submitted,started,outcome) VALUES(?,'web',1,1,'running')",
                             [(str(i),) for i in range(4120)])
    assert (await report(journal))["channels"]["web"]["active"]==4096


def test_stopped_snapshot_includes_wal_excludes_credentials_and_can_rollback(tmp_path):
    source=tmp_path/"data"
    source.mkdir()
    (source/".secrets").mkdir()
    (source/".secrets/model_registry.key").write_bytes(b"fixture")
    (source/"preferences").mkdir()
    (source/"preferences/test.json").write_text("[]")
    original=source/"globex.db"
    archive=tmp_path/"archive"
    with closing(sqlite3.connect(original)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sample(number INTEGER)")
        db.execute("INSERT INTO sample VALUES (1)")
        db.commit()
        with pytest.raises(ValueError):
            backup(source,archive)
        manifest=backup(source,archive,quiesced=True)
        assert manifest["count"]==2 and not (archive/"payload/.secrets").exists()
        db.execute("UPDATE sample SET number=2")
        db.commit()
    dst=tmp_path/"rollback"
    digest=manifest["manifest_sha256"]
    with pytest.raises(ValueError):
        restore(archive,dst,expected_digest=digest,target_version="old")
    def recover(target):
        return restore(archive,target,expected_digest=digest,target_version=app_source_fingerprint())
    assert recover(dst)["activated"] is False
    for path,want in ((dst/"globex.db",1),(original,2)):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT number FROM sample").fetchone()==(want,)
    with pytest.raises(ValueError):
        recover(source)
    (archive/"payload/preferences/test.json").write_text("[1]")
    with pytest.raises(ValueError):
        recover(tmp_path/"corrupt")


def test_checkpointed_wal_snapshot_accepts_empty_sidecar(tmp_path):
    from scripts.data_snapshot import _stamp, _inventory
    source=tmp_path/"data"
    source.mkdir()
    with closing(sqlite3.connect(source/"journal.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE probe(n INTEGER)")
    before=_stamp(_inventory(source))
    assert backup(source,tmp_path/"frozen",quiesced=True)["count"]==1
    assert before==_stamp(_inventory(source))
    with closing(sqlite3.connect(source/"journal.db")) as db:
        db.execute("INSERT INTO probe VALUES (1)")
        db.commit()
        assert before!=_stamp(_inventory(source))


async def test_refuse_busy_snapshot(tmp_path):
    journal=AGUIJournal(tmp_path/"data/ag_ui_runs.db")
    await journal.reserve(body(),"b1","owner")
    with pytest.raises(ValueError):
        backup(tmp_path/"data",tmp_path/"backup",quiesced=True)
    assert not (tmp_path/"backup/manifest.json").exists()


def test_rotation_and_preflight_do_not_expose_keys(tmp_path):
    old,new=[IdentityPolicy("hmac",os.urandom(32).hex()) for _ in range(2)]
    with pytest.raises(IdentityError):
        new.verify(old.issue("tester"))
    assert new.verify(new.issue("tester"))=="tester"
    env=dict(IDENTITY_HMAC_SECRET=new.secret,IDENTITY_MODE="hmac",METRICS_READER_BUYERS="ops",
             DATA_DIR=str(tmp_path),QUEUE_ENABLED="0",LLM_BASE_URL="https://fixture.test",LLM_API_KEY="fixture")
    assert all(deployment(env).values()) and new.secret not in json.dumps(deployment(env))
    assert not deployment({})["owner_binding"] and not load_check({})


async def test_queue_setup_recovers_and_cancel_propagates():
    queue=RedisStreamTaskQueue(AsyncMock())
    queue.ensure_group=AsyncMock(side_effect=[ConnectionError(),None])
    queue.claim_stale=AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(queue.consume("worker",AsyncMock(),lambda:False),2)
    assert queue.ensure_group.await_count==2


async def test_version_failure_is_accounted_before_agent_start(real_time_service):
    service,_=real_time_service
    saved=await service.save("b",definition(),"save")
    await service.store.manual(saved["id"],"b","stale",1)
    service.registry.resolve.return_value={"profile_revision":2}
    await service.execute(await service.store.claim("worker"))
    group=(await report(service.runtime.journal))["channels"]["automation"]
    assert group["failed"]["count"]==1 and group["faults"]=={"preflight":1}


async def test_deleted_preference_not_revived_in_new_snapshot(tmp_path):
    from app.domain.buyer.preference import BuyerPreference
    from app.infrastructure.persistence.json_file_stores import JsonFilePreferenceStore
    source=tmp_path/"data"
    store=JsonFilePreferenceStore(source)
    await store.append(BuyerPreference(buyer_id="synthetic",kind="like",statement="喜欢蓝色"))
    assert await store.delete("synthetic","喜欢蓝色")
    archive=tmp_path/"archive"
    saved=backup(source,archive,quiesced=True)
    restored=tmp_path/"restored"
    restore(archive,restored,expected_digest=saved["manifest_sha256"],target_version=saved["source"])
    assert await JsonFilePreferenceStore(restored).list_by_buyer("synthetic")==[]


def test_load_gate_requires_raw_failures_and_current_source():
    import hashlib
    from scripts.delivery_check import ROOT, P95_MS
    workload=hashlib.sha256((ROOT/"scripts/delivery_drill.py").read_bytes()).hexdigest()
    data=dict(workload=workload,source=app_source_fingerprint(),external_model=False,stages=[])
    for level in P95_MS:
        rows=[dict(id=i,expected=True,ok=i%8!=7,ms=10,
                   terminal="RUN_FINISHED" if i%8!=7 else "RUN_ERROR") for i in range(16)]
        data["stages"].append(dict(rows=rows,unexpected=0,active_after=0,requests=16,calls=16,
                                   peak=level,concurrency=level,success=14,heap_peak_bytes=100,
                                   all_p95=10,success_p95=10))
    assert load_check(data)
    rows[-1]["ms"]=10000
    assert not load_check(data)

async def test_replay_reads_committed_snapshot_during_unrelated_write(tmp_path):
    journal=AGUIJournal(tmp_path/"readers.db")
    await journal.reserve(body(),"b1","owner")
    await journal.append("r1","owner",[{"type":"RUN_STARTED","threadId":"s1","runId":"r1"}])
    async with journal._db(True) as writer:
        await writer.execute("UPDATE agui_runs SET stop_requested=1 WHERE run_id='r1'")
        events,status,last=await asyncio.wait_for(journal.events("r1","b1"),2)
        assert status=="running" and last==len(events)==1
        assert not (await asyncio.wait_for(journal.run("r1","b1"),2))["stopRequested"]
    assert (await journal.run("r1","b1"))["stopRequested"]


async def test_concurrent_cursors_recover_lease_once(tmp_path):
    journal=AGUIJournal(tmp_path/"restart.db")
    await journal.reserve(body(),"b1","owner",-1)
    snapshots=await asyncio.gather(*(journal.events("r1","b1") for _ in range(6)))
    for events,status,last in snapshots:
        assert status=="interrupted" and last==len(events)
        assert sum(x["event"]["type"]=="RUN_ERROR" for x in events)==1


async def test_configured_queue_cannot_silently_disappear(secured,tmp_path):
    c = secured.container
    c.ag_ui_runtime = SimpleNamespace(journal=AGUIJournal(tmp_path/"ready.db"))
    await c.ag_ui_runtime.journal.initialize()
    c.product_repo = SimpleNamespace(find_by_id=AsyncMock(return_value=object()))
    c.settings.queue_enabled = True
    c.settings.redis_url = "redis://fixture.invalid"
    c.task_queue = None
    r = await secured.client.get("/readyz")
    assert r.status_code == 503 and r.json()["queue"] == "error"
    assert (await secured.client.get("/livez")).status_code == 200
    c.task_queue = SimpleNamespace(probe_depth=AsyncMock(return_value=0))
    assert (await secured.client.get("/readyz")).status_code == 200
    c.ag_ui_runtime = None
    assert (await secured.client.get("/readyz")).status_code == 503

