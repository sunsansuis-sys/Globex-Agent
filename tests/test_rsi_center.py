"""管理中心只读复核、隔离、签名预审及版本一致性。"""
import json
import secrets
import sqlite3
from contextlib import closing

import httpx
import pytest
from fastapi import FastAPI

from app.infrastructure.capability_registry import CapabilityRegistry
from app.infrastructure.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts import meta_optimizer as meta
from tests.test_critic import SECRET, fixture
from tests.test_meta_optimizer import sequence

URL = "/commerce/rsi"


@pytest.fixture
async def center(tmp_path, monkeypatch):
    app = FastAPI()
    register_rsi_routes(app, preview=True, root=tmp_path/"reports", data_dir=tmp_path/"local")
    monkeypatch.setenv("RSI_REVIEWER_BUYERS", "reviewer")
    app.state.metrics_reader_buyers = ("ops", "reviewer")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield app, client


def sign(app, name):
    if not hasattr(app.state, "identity_policy"):
        app.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    return {"Authorization": "Bearer " + app.state.identity_policy.issue(name)}


async def generate(tmp_path, monkeypatch, profile="dev"):
    calls = sequence(monkeypatch, "win" if profile == "dev" else "tie")
    folder = tmp_path/"reports/group/run"
    await meta.generate(folder, trajectory_dir=fixture(tmp_path), evaluate=profile)
    return folder, calls[0]["candidate"]


def body(run, reason="verified"):
    return {"run": run["id"], "candidate": run["rounds"][-1]["candidate_sha256"], "reason": reason}


async def test_draft_pair_isolated_and_bound_to_verified_documents(center, tmp_path):
    app, client = center
    folder = tmp_path/"reports/group/run"
    await meta.generate(folder, trajectory_dir=fixture(tmp_path))
    reviewer = sign(app, "reviewer")
    run = (await client.get(URL, headers=reviewer)).json()["runs"][0]
    payload = dict(run=run["id"], number=1, baseline=run["baseline"],
                   candidate=run["rounds"][0]["candidate_sha256"])

    async def send(headers=reviewer, **changes):
        return await client.post(URL+"/draft-pair", json={**payload, **changes}, headers=headers)

    assert (await send(sign(app, "ops"))).status_code == 403
    assert (await send(mode="model")).status_code == 422
    assert (await send(number=0)).status_code == 422
    for changes in (dict(number=2), dict(baseline="a"*64), dict(candidate="b"*64)):
        assert (await send(**changes)).status_code == 409
    response = await send()
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert SECRET not in response.text
    report = response.json()
    assert all(report[key] == value for key, value in payload.items())
    assert report["mode"] == "offline_rules_v1" and len(report["rows"]) == 9
    assert all(r["baseline"] == r["candidate"] for r in report["rows"] if r["kind"] == "正常输入")
    coffee = next(r for r in report["rows"] if r["title"] == "咖啡两袋限额" and r["kind"] == "故障注入")
    assert coffee["baseline"]["items"] and not coffee["baseline"]["passed"]
    assert not coffee["candidate"]["items"] and coffee["candidate"]["passed"]
    assert (await client.get(URL, headers=reviewer)).json()["runs"] == [run]
    assert not (tmp_path/"local").exists()
    (folder/"round-01/skill/candidate.json").write_text("{}", encoding="utf8")
    assert (await send()).status_code == 409


async def test_draft_pair_uses_rules_not_arm_or_expected_value(monkeypatch):
    from app.application import rsi_draft_pair as pair
    from app.domain.skill_optimization import build_documents

    docs, _ = build_documents({"missing_search": []}, "b"*64)
    assert pair.rules_for(docs["baseline"]) == set()
    assert pair.rules_for(docs["candidate"]) == {"missing_search"}
    monkeypatch.setitem(pair.FACTS, "stock", ({"current": False, "valid": True}, pair.FACTS["stock"][1]))
    report = await pair.compare(docs, ["missing_search"])
    # 故意给出错误标注。正常输入时新版也可能退化，不能拿期望值填充执行参数。
    normal = next(r for r in report["rows"] if r["title"] == "出行前核库存" and r["kind"] == "正常输入")
    assert normal["baseline"]["passed"] and not normal["candidate"]["passed"]
    assert normal["candidate"]["calls"] == 0
    boundary = next(r for r in report["rows"] if r["title"] == "机械键盘补查库存" and r["kind"] == "边界变更")
    assert boundary["baseline"]["calls"] == 1 and boundary["candidate"]["calls"] == 0
    assert boundary["candidate"]["passed"]


async def test_read_only_empty_and_quarantine(center, tmp_path, monkeypatch):
    app, client = center
    assert (await client.get(URL)).json() == {"runs": [], "skipped": 0, "older": 0, "canReview": False}
    await generate(tmp_path, monkeypatch, "smoke")
    bad = tmp_path/"reports/broken"
    bad.mkdir()
    for name in ("manifest.json", "plan.json"):
        (bad/name).write_text("{}", encoding="utf8")
    result = await client.get(URL)
    assert result.headers["cache-control"] == "no-store"
    assert SECRET not in result.text and "results.json" not in result.text and "tool_calls" not in result.text
    data = result.json()
    assert data["skipped"] == 1 and len(data["runs"]) == 1
    run = data["runs"][0]
    row = run["rounds"][0]
    assert row["changes"] and row["problems"] and row["failures"] and not row["eligible"]
    assert row["metrics"] and len(row["points"]) == 4
    assert (await client.post(URL+"/reviews", json=body(run))).status_code == 403
    assert (await client.post(URL+"/reviews", headers=sign(app, "reviewer"), json=body(run))).status_code == 409
    assert not (tmp_path/"local").exists()


@pytest.mark.parametrize("reason,decision", [("verified", "accept"), ("quality", "return")])
async def test_review_permissions_and_persistence(center, tmp_path, monkeypatch, reason, decision):
    app, client = center
    await generate(tmp_path, monkeypatch)
    ops, reviewer = sign(app, "ops"), sign(app, "reviewer")
    assert (await client.get(URL+"?buyer_id=reviewer")).status_code == 401
    assert (await client.get(URL, headers=sign(app, "buyer"))).status_code == 403
    assert not (await client.get(URL, headers=ops)).json()["canReview"]
    data = (await client.get(URL, headers=reviewer)).json()
    assert data["canReview"] and data["runs"][0]["rounds"][0]["eligible"]
    request = body(data["runs"][0], reason)

    async def send(headers=reviewer, **changes):
        return await client.post(URL+"/reviews", json={**request, **changes}, headers=headers)

    assert (await send(ops)).status_code == 403
    assert (await send(actor="other")).status_code == 422
    assert (await send(reason="publish")).status_code == 422
    assert (await send(candidate="a"*64)).status_code == 409
    assert not (tmp_path/"local").exists()
    response = await send()
    assert response.status_code == 201 and response.json()["decision"] == decision
    assert (await send()).status_code == 409
    updated = (await client.get(URL, headers=ops)).json()["runs"][0]["rounds"][0]
    assert updated["review"] == response.json() and updated["state"] == "unregistered"
    assert not (tmp_path/"local/capabilities.db").exists()
    with closing(sqlite3.connect(tmp_path/"local/rsi_reviews.db")) as db:
        assert db.execute("SELECT actor FROM reviews").fetchall() == [("reviewer",)]


async def test_registry_changes_and_tampering(center, tmp_path, monkeypatch):
    app, client = center
    folder, doc = await generate(tmp_path, monkeypatch)
    headers = sign(app, "reviewer")
    db = tmp_path/"local/capabilities.db"
    registry = CapabilityRegistry(db)
    registry.import_draft(doc, author="unit")
    run = (await client.get(URL, headers=headers)).json()["runs"][0]
    assert run["rounds"][0]["state"] == "draft"
    registry.review("skill", doc["id"], doc["version"], reviewer="unit", evidence="test")
    snapshot = db.read_bytes()
    assert (await client.post(URL+"/reviews", json=body(run), headers=headers)).status_code == 409
    assert db.read_bytes() == snapshot
    (folder/"round-01/skill/candidate.json").write_text(json.dumps({}), encoding="utf8")
    data = (await client.get(URL, headers=headers)).json()
    assert not data["runs"] and data["skipped"] == 1
    assert (await client.post(URL+"/reviews", json=body(run), headers=headers)).status_code == 409
    assert not (tmp_path/"local/rsi_reviews.db").exists()
