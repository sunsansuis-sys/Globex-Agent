"""组合方案跨会话、跨标签页、刷新及候选分组回归。"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.application.agents.product_candidate_projection import ProductCandidateProjection
from app.domain.session.ports.session_store import SessionNotFound, SessionOwnerMismatch
from app.infrastructure.bundle_store import BundleStore
from app.infrastructure.buyer_favorites import BuyerFavoriteStore
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.presentation.bundle import register_bundle_routes

PATH = "/commerce/catalog/bundle?buyer_id=buyer-1&task_id=task-1"


def payload(revision=0, sku="P1001-S2"):
    return dict(revision=revision, plan=dict(ship_to="CN", currency="CNY", budget_minor=80000,
        items=[dict(item_id="first", purpose="日用", quantity=1,
                    candidates=[dict(product_id="P1001", sku_id=sku, action="keep"),
                                dict(product_id="P1003", sku_id="P1003-S1")])]))


@pytest.fixture
async def client(monkeypatch, tmp_path):
    owners = {}
    async def check(session, buyer, *, create, enforce_owner):
        if create:
            owners.setdefault(session, buyer)
        if session not in owners:
            raise SessionNotFound()
        if owners[session] != buyer:
            raise SessionOwnerMismatch()

    api = FastAPI()
    policy = IdentityPolicy("hmac", "x" * 64)
    api.state.identity_policy = policy
    api.state.session_store = SimpleNamespace(assert_owner=check)
    register_bundle_routes(api, InMemoryProductRepository, lambda: BundleStore(tmp_path / "plans.db"))
    monkeypatch.setenv("GLOBEX_BUNDLE_PLANNER", "1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local",
                                 headers={"Authorization": "Bearer " + policy.issue("buyer-1")}) as c:
        yield c, policy


async def test_restore_reprice_replace_and_reject_stale(client):
    c, _ = client
    assert (await c.get(PATH)).json() == dict(revision=0, plan=None, result=None)
    initial = await c.put(PATH, json=payload())
    assert initial.status_code == 200
    data = initial.json()
    assert data["result"]["rows"][0]["sku_id"] == "P1001-S2"
    assert data["result"]["remaining_minor"] is None
    assert (await c.get(PATH)).json()["plan"] == data["plan"]
    replacement = (await c.put(PATH, json=payload(1, "P1001-S1"))).json()
    assert replacement["result"]["rows"][0]["sku_id"] == "P1001-S1"
    stale = await c.put(PATH, json=payload(1))
    assert stale.status_code == 409 and stale.json()["plan"] == replacement["plan"]
    assert stale.headers["cache-control"] == "no-store"
    removed = await c.put(PATH, json=payload(2, "missing"))
    assert removed.json()["result"]["status"] == "conflict"
    assert (await c.get(PATH)).json()["plan"]["items"][0]["candidates"][0]["sku_id"] == "missing"


async def test_isolation_and_disable(client, monkeypatch):
    c, policy = client
    assert (await c.put(PATH, json=payload())).status_code == 200
    assert (await c.get(PATH.replace("task-1", "task-2"))).json()["plan"] is None
    other = PATH.replace("buyer-1", "buyer-2")
    assert (await c.get(other)).status_code == 403
    auth = {"Authorization": "Bearer " + policy.issue("buyer-2")}
    assert (await c.get(other, headers=auth)).status_code == 403
    assert (await c.put(other, headers=auth, json=payload())).status_code == 403
    monkeypatch.delenv("GLOBEX_BUNDLE_PLANNER")
    assert (await c.get(PATH)).status_code == 404
    assert (await c.put(PATH, json=payload(1))).status_code == 404


async def test_concurrent_save_and_forged_total(client):
    c, _ = client
    assert (await c.put(PATH, json=dict(**payload(), result={"total_minor": 0}))).status_code == 422
    for rev in [0, 1]:
        replies = await asyncio.gather(*(c.put(PATH, json=payload(rev)) for _ in range(3)))
        assert sorted(r.status_code for r in replies) == [200, 409, 409]
        assert {r.json()["revision"] for r in replies} == {rev + 1}


async def test_favorites_are_private_recomputed_and_never_trust_snapshots(client, tmp_path):
    c, _ = client
    body = payload()
    first = body["plan"]["items"][0]["candidates"][0]
    first.pop("action")
    favorites = BuyerFavoriteStore(tmp_path / "buyer_favorites.db")
    fake = dict(product_id="P1001", title="日用", preference=100)
    await favorites.save("buyer-2", fake)
    saved = (await c.put(PATH, json=body)).json()
    assert saved["result"]["rows"][0]["product_id"] == "P1003"
    assert "favorite" not in saved["result"]["offers"][0]["reasons"]
    await favorites.save("buyer-1", fake)
    changed = (await c.get(PATH)).json()
    winner, = changed["result"]["rows"]
    assert winner["product_id"] == "P1001" and winner["preference"] == 28
    assert "favorite" in winner["reasons"] and "match" not in winner["reasons"]
    assert changed["plan"] == saved["plan"] and changed["revision"] == 1
    await favorites.delete("buyer-1", "P1001")
    assert (await c.get(PATH)).json() == saved


async def test_legacy_upgrade_is_read_only_and_cannot_be_submitted(client, tmp_path):
    c, _ = client
    body = payload()
    assert (await c.put(PATH, json=body)).status_code == 200
    item = body["plan"]["items"][0]
    item["locked"] = True
    item["candidates"][0].pop("action")
    item["candidates"][1]["preference"] = 100
    store = BundleStore(tmp_path / "plans.db")
    raw = json.dumps(body["plan"])
    assert store.save("buyer-1", "task-1", 1, raw)
    restored = (await c.get(PATH)).json()
    assert restored["plan"]["items"][0]["candidates"][0]["action"] == "keep"
    alternative = restored["result"]["offers"][1]
    assert "similar" in alternative["reasons"] and 0 < alternative["preference"] <= 20
    assert store.load("buyer-1", "task-1") == (2, raw)
    body["revision"] = 2
    item.pop("locked")
    assert (await c.put(PATH, json=body)).status_code == 422
    saved = await c.put(PATH, json=dict(revision=2, plan=restored["plan"]))
    assert saved.status_code == 200 and saved.json()["result"] == restored["result"]
    migrated = json.loads(store.load("buyer-1", "task-1")[1])
    assert migrated == restored["plan"] and "preference" not in str(migrated)


async def test_purpose_priority_exclusion_and_recovery(client):
    c, _ = client
    body = payload()
    item = body["plan"]["items"][0]
    item["purpose"] = "沙漠黄"
    for revision, (a, b, expected) in enumerate([
            ("neutral", "neutral", "match"), ("neutral", "prefer", "prefer"),
            ("keep", "prefer", "keep"), ("exclude", "exclude", None),
            ("neutral", "exclude", "match")]):
        body["revision"] = revision
        for candidate, action in zip(item["candidates"], (a, b)):
            candidate["action"] = action
        saved = (await c.put(PATH, json=body)).json()
        assert (await c.get(PATH)).json() == saved
        result = saved["result"]
        if expected:
            winner, = result["rows"]
            assert expected in winner["reasons"] and "selected" in winner["reasons"]
        else:
            assert result["status"] == "conflict" and not result["rows"]


def test_same_turn_group_replacement_empty_and_answer_refs():
    projection = ProductCandidateProjection("外套和裤子")
    def emit(kind, pid, ref):
        hits = [dict(product_id=pid, default_sku_id=pid+"-S1", product_type=kind)] if pid else []
        assert projection.apply(dict(tool="product_search_tool", query_conditions={"product_type":kind},
                                     hits=hits, result_ref=ref))
        return projection.result
    emit("上衣", "P3001", "a")
    assert emit("裤子", "P3002", "b")["result_refs"] == ["a", "b"]
    updated = emit("上衣", "P3003", "c")
    assert updated["result_refs"] == ["c", "b"]
    assert [hit["default_sku_id"] for hit in updated["hits"]] == ["P3003-S1", "P3002-S1"]
    assert "P3001" not in projection.verified_answer("选 P3001")
    assert emit("裤子", "", "d")["result_refs"] == ["c"]
    assert emit("上衣", "", "e")["hits"] == []

