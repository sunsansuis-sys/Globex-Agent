"""实训接口只操作合成场景，不进入正式预审库。"""
import asyncio

import pytest

from tests.test_rsi_center import center, sign

ROOT = "/commerce/rsi/practice/"


async def test_bounds(center, tmp_path, monkeypatch):
    app, client = center
    url = ROOT+"budget"
    headers = sign(app, "reviewer")
    body = dict(revision=0, action="start")
    assert (await client.get(url)).status_code == 401
    for name in ("buyer", "ops"):
        assert (await client.post(url, headers=sign(app, name), json=body)).status_code == 403
    assert (await client.post(ROOT+"unknown", headers=headers, json=body)).status_code == 404
    for changes in ({"action":"publish"}, {"actor":"reviewer"}, {"revision":True}, {"skill":{}}):
        assert (await client.post(url, headers=headers, json=body|changes)).status_code == 422
    assert (await client.post(url, headers=headers, json=body|{"action":"approve"})).status_code == 409
    replies = await asyncio.gather(*(client.post(url, headers=headers, json=body) for _ in range(2)))
    assert sorted(r.status_code for r in replies) == [200,409]
    monkeypatch.setenv("RSI_REVIEWER_BUYERS","ops,reviewer")
    assert (await client.get(url, headers=sign(app,"ops"))).json()["revision"] == 0
    assert (await client.get(ROOT+"stock",headers=headers)).json()["revision"] == 0


@pytest.mark.parametrize("scenario", [
    "budget", "delivery", "currency", "variant", "stock", "camp", "flight", "charger",
    "hiking", "keyboard", "solar", "coffee", "headset", "towel", "pillow",
])
async def test_flow(center, tmp_path, scenario):
    app, client = center
    headers = sign(app, "reviewer")
    url = ROOT+scenario
    state = (await client.get(url, headers=headers)).json()
    assert state["stage"] == "ready"

    async def act(action, expected=200, **fields):
        payload = dict(revision=state["revision"], action=action, candidate=state.get("candidate"))
        res = await client.post(url, headers=headers, json=payload|fields)
        assert res.status_code == expected, res.text[:140]
        if expected == 200:
            assert res.headers["cache-control"] == "no-store"
            fresh = (await client.get(url, headers=headers)).json()
            assert fresh == res.json()
            assert not fresh["published"] and fresh["simulated"]
            assert all(not k.startswith("_") for k in fresh)
            state.clear()
            state.update(fresh)

    await act("start")
    assert state["trace"]["case"] and state["stage"]=="trace"
    await act("draft",409)
    await act("diagnose")
    await act("draft")
    assert state["diagnosis"]["rule"] in state["skill"]["body"]
    await act("approve",409)
    await act("retest",409,candidate="a"*64)
    if scenario=="budget":
        await act("repeat_fault")
        assert not state["test"]["passed"] and state["stage"]=="draft"
        await act("approve",409)
    await act("retest")
    assert state["test"]["passed"] and state["test"]["reverse"]
    assert all(state["test"]["lifecycle"].values())
    assert state["test"]["result"]["items"]==state["diagnosis"]["control"]["items"]
    if scenario == "camp":
        assert len(state["before"]["items"]) == 4 and len(state["test"]["result"]["items"]) == 3
        assert all(i["quantity"] == 3 and i["subtotal"] <= 300 for i in state["test"]["result"]["items"])
    if scenario == "coffee":
        assert not state["test"]["result"]["items"] and state["test"]["boundary"]["items"][0]["subtotal"] == 156
    await act("approve",409,candidate="b"*64)
    decision={"delivery":"return_coverage","currency":"return_quality"}.get(scenario,"approve")
    await act(decision)
    assert state["review"]["action"]==decision and state["stage"]=="review"
    await act("approve",409)
    if scenario=="budget":
        old=state["run"]
        await act("start")
        assert old!=state["run"] and "review" not in state
    assert not (tmp_path/"local"/"rsi_reviews.db").exists()
    assert not (tmp_path/"local"/"capabilities.db").exists()
    print(scenario,decision,"isolated")
