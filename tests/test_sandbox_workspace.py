"""无网络的双库生命周期、误操作与故障恢复。"""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.infrastructure.commerce.sandbox_desk import SandboxDesk, BUYER, SESSION
from app.presentation.sandbox_workspace import workspace


def sync(desk):
    desk.sync(desk.overview()["snapshot"])


async def quote(desk, key="first", items=None):
    return await desk.prepare(items or ["demo-cup"], key, desk.overview()["snapshot"])


async def pay(desk, key="first", items=None):
    sync(desk)
    card = await quote(desk, key, items)
    result = await desk.resolve(card["id"], card["snapshot_hash"], True)
    return result["id"], result["checkout"]["order"]["id"]


async def test_preview_ttl_revision_and_withdraw(tmp_path):
    now = [1000]
    d = SandboxDesk(tmp_path, clock=lambda: now[0])
    preview = d.overview()
    assert len(preview["differences"]) == 2 and not preview["fresh"]
    with pytest.raises(ValueError):
        await quote(d)
    sync(d)
    assert d.overview()["fresh"] and not d.overview()["differences"]
    now[0] += 300
    with pytest.raises(ValueError):
        await quote(d)
    with d.ledger.db() as c:
        c.execute("UPDATE inventory SET price=4000 WHERE sku='demo-cup'")
    with pytest.raises(ValueError):
        d.sync(preview["snapshot"])
    assert d.overview()["differences"][0]["after"]["price_minor"] == 4000
    sync(d)
    assert (await quote(d))["checkout"]["totals"][0]["amount"] == 4000
    d.withdraw()
    assert not d.overview()["fresh"] and len(d.overview()["differences"]) == 2
    assert d.overview()["stock"]["demo-cup"]["stock"] == 10
    with d.ledger.db() as c:
        c.execute("UPDATE supply SET rev=1")
    assert "revision" in d.overview()["issues"]
    with pytest.raises(ValueError):
        sync(d)


async def test_expired_without_price_change(tmp_path, monkeypatch):
    from app.infrastructure.commerce import sandbox

    class Past(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) - timedelta(minutes=6)

    monkeypatch.setattr(sandbox, "datetime", Past)
    d = SandboxDesk(tmp_path)
    sync(d)
    a = await quote(d)
    with pytest.raises(ValueError, match="已过期"):
        await d.resolve(a["id"], a["snapshot_hash"], True)
    assert d.overview()["approvals"][0]["status"] == "stale"
    assert d.overview()["net_minor"] == 0


async def test_expired_or_changed_before_commit(tmp_path):
    d = SandboxDesk(tmp_path)
    sync(d)
    a = await quote(d)
    with d.ledger.db() as c:
        current = a["checkout"]
        current["expires_at"] = (datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat()
        c.execute("UPDATE sessions SET body=? WHERE id=?", (json.dumps(current), current["id"]))
    with pytest.raises(ValueError):
        await d.resolve(a["id"], a["snapshot_hash"], True)
    assert d.overview()["approvals"][0]["status"] == "stale"
    b = await quote(d, "second")
    client = d.approvals.client
    complete = client.complete

    async def race(*args, **kwargs):
        with d.ledger.db() as c:
            c.execute("UPDATE inventory SET price=price+1")
        return await complete(*args, **kwargs)

    client.complete = race
    with pytest.raises(ValueError):
        await d.resolve(b["id"], b["snapshot_hash"], True)
    assert d.overview()["captured_minor"] == 0 and not d.overview()["fresh"]


async def test_full_return_refund_and_replay(tmp_path):
    desk = SandboxDesk(tmp_path)
    a, order = await pay(desk, items=["demo-backpack-black", "demo-cup"])
    assert desk.overview()["net_minor"] == 16800 and not desk.overview()["fresh"]
    assert len(desk.overview()["differences"]) == 2
    with pytest.raises(LookupError):
        desk.apply(a, "other", 1, "ship", "id")
    with pytest.raises(ValueError):
        desk.apply(a, order, 1, "refund", "early")
    for version, action in enumerate(["ship", "deliver", "return", "receive", "refund"], 1):
        desk = SandboxDesk(tmp_path)
        assert desk.apply(a, order, version, action, action)
        assert not desk.apply(a, order, version, action, action)
        assert not desk.overview()["issues"]
        assert desk.overview()["stock"]["demo-cup"]["stock"] == (10 if version >= 4 else 9)
        with pytest.raises(ValueError):
            desk.apply(a, order, version, "cancel", "late")
    assert not desk.apply(a, order, 1, "ship", "ship")
    with pytest.raises(ValueError):
        desk.apply(a, order, 6, "refund", "again")
    state = desk.overview()
    assert state["captured_minor"] == state["refunded_minor"] == 16800
    assert state["net_minor"] == 0 and state["approvals"][0]["sale"]["actions"] == []


async def test_ship_cancel_compete_and_callback_collision(tmp_path):
    d = SandboxDesk(tmp_path)
    a, o = await pay(d)

    def act(action):
        return d.ledger.transition(o, 1, action, action)

    results = await asyncio.gather(*(asyncio.to_thread(act, action) for action in ("ship", "cancel")),
                                   return_exceptions=True)
    assert results.count(True) == 1 and sum(isinstance(r, ValueError) for r in results) == 1
    assert d.overview()["issues"] == []
    a2, o2 = await pay(d, "second")
    with pytest.raises(ValueError):
        d.apply(a2, o2, 1, "cancel", ("ship", "cancel")[results.index(True)])
    assert d.apply(a2, o2, 1, "cancel", "cancel2")
    assert d.overview()["net_minor"] == (3900 if results[0] is True else 0)


async def test_last_unit_concurrent_checkouts_and_multiline_rollback(tmp_path):
    d = SandboxDesk(tmp_path)
    for i in range(9):
        await pay(d, str(i))
    sync(d)
    cards = [await quote(d, str(i)) for i in range(9, 16)]
    extra = await quote(d, "both", ["demo-backpack-black", "demo-cup"])

    async def resolve(a):
        return await d.approvals.resolve(BUYER, SESSION, a["id"], a["snapshot_hash"], True)

    results = await asyncio.gather(*(resolve(a) for a in cards), return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    with pytest.raises(ValueError):
        await resolve(extra)
    state = d.overview()
    assert state["net_minor"] == 39000 and not state["issues"]
    assert state["stock"]["demo-cup"]["stock"] == 0
    assert state["stock"]["demo-backpack-black"]["stock"] == 10


async def test_uncertain_reconcile_after_restart_no_second_charge(tmp_path):
    d = SandboxDesk(tmp_path)
    sync(d)
    card = await quote(d)
    complete = d.approvals.client.complete

    async def disconnect(*args, **kwargs):
        await complete(*args, **kwargs)
        raise httpx.ReadTimeout("synthetic")

    d.approvals.client.complete = disconnect
    with pytest.raises(httpx.ReadTimeout):
        await d.resolve(card["id"], card["snapshot_hash"], True)
    assert "uncertain" in d.overview()["issues"]
    d = SandboxDesk(tmp_path)
    with pytest.raises(ValueError):
        await d.resolve(card["id"], card["snapshot_hash"], True)
    state = await d.reconcile()
    assert not state["issues"] and state["captured_minor"] == 3900
    assert d.approvals.save_status(BUYER, SESSION, card["id"], "uncertain")["status"] == "completed"
    assert (await d.reconcile()) == state


@pytest.mark.parametrize("fault,issue", [
    ("UPDATE inventory SET stock=99", "inventory"),
    ("DELETE FROM movements", "order_state"),
    ("UPDATE movements SET body=json_set(body,'$.amount_minor',1)", "movement"),
    ("UPDATE sales SET body=json_set(body,'$.total_minor',1)", "amount"),
    ("UPDATE sessions SET body=json_set(body,'$.order.id','other')", "receipt"),
    ("UPDATE sales SET body=json_set(body,'$.state','delivered')", "order_state"),
    ("DELETE FROM sessions", "missing_receipt"),
])
async def test_mismatch_freezes_writes(tmp_path, fault, issue):
    d = SandboxDesk(tmp_path)
    a, order = await pay(d)
    with d.ledger.db() as c:
        c.execute(fault)
    state = await d.reconcile()
    assert issue in state["issues"] and not state["fresh"]
    with pytest.raises(ValueError):
        d.apply(a, order, 1, "cancel", "blocked")
    with pytest.raises(ValueError):
        sync(d)


async def test_ledger_failure_rolls_back_stock_and_sale(tmp_path):
    d = SandboxDesk(tmp_path)
    with d.ledger.db() as c:
        c.execute("CREATE TRIGGER fail BEFORE INSERT ON movements BEGIN SELECT RAISE(ABORT,'fail'); END")
    with pytest.raises(sqlite3.Error):
        await pay(d)
    assert d.merchant.state.completed_count() == 0
    assert not d.ledger.statement()["orders"]
    assert d.overview()["stock"]["demo-cup"]["stock"] == 10
    assert (await d.reconcile())["issues"] == ["uncertain"]


async def test_workspace_surface_rejects_cross_origin_and_payment_fields(tmp_path):
    app = workspace(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        assert (await client.get("/simulation")).status_code == 403
        client.headers["X-Globex-Sandbox"] = "local"
        assert (await client.get("/simulation", headers={"Origin": "http://else.invalid"})).status_code == 403
        assert (await client.get("/simulation", headers={"Host": "else.invalid"})).status_code == 400
        assert (await client.get("/commerce/ag-ui/sessions")).status_code == 404
        bad = await client.post("/simulation", json={"action":"reconcile", "payment_data":"synthetic"})
        assert bad.status_code == 422 and "synthetic" not in bad.text
        snapshot = (await client.get("/simulation")).json()["snapshot"]
        assert (await client.post("/simulation", json=dict(action="sync",snapshot=snapshot))).json()["fresh"]
        response = await client.post("/simulation", json=dict(action="quote", key="test", items=["demo-cup"], snapshot=snapshot))
        approval = response.json()["approvals"][0]
        params = dict(action="decide", approval=approval["id"], snapshot_hash=approval["snapshot_hash"])
        assert (await client.post("/simulation", json=dict(**params, approved=1))).status_code == 422
        paid = (await client.post("/simulation", json=dict(**params, approved=True))).json()
        assert paid["net_minor"] == 3900
        order = paid["approvals"][0]["sale"]["id"]
        event = dict(action="cancel", approval=approval["id"], order=order, version=1, event="one")
        for _ in range(2):
            response = await client.post("/simulation", json=event)
            assert response.json()["refunded_minor"] == 3900 and response.json()["net_minor"] == 0
        assert (await client.post("/simulation", json=dict(event, action="ship"))).status_code == 409
