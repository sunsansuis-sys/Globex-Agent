from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.application.usecases.review_risk import summarize_reviews
from app.domain.catalog.ports.review_risk import Observation, ReviewBatch, ReviewScope
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.catalog_extension import with_extension
from app.infrastructure.supply.simulated_reviews import HOODIE, SHIRT
from app.presentation.review_risk import register_review_risk_routes

NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)
SCOPE = ReviewScope("p1", "2026-12-10", "s1")
ROW = Observation(SCOPE, "demo-1", "a", NOW, ("fit", "fit", "fabric"))
BATCH = ReviewBatch(True, NOW + timedelta(minutes=5), (ROW,))


async def summarize(batch):
    return await summarize_reviews(SimpleNamespace(read=AsyncMock(return_value=batch)), SCOPE, NOW)


async def test_clean_and_count():
    rows = (ROW, replace(ROW, ref="demo-2"), replace(ROW, ref="demo-3", duplicate_group="b", labels=()))
    result = await summarize(replace(BATCH, rows=rows))
    assert result["sample_size"] == 2 and result["limited"]
    assert result["evidence_refs"] == ["demo-1", "demo-3"]
    assert result["topics"] == [dict(topic=t, mentions=1, evidence_refs=["demo-1"]) for t in ("fit", "fabric")]


@pytest.mark.parametrize("batch", [
    replace(BATCH, rows=()), replace(BATCH, allow_summary=False), replace(BATCH, retain_until=NOW),
    replace(BATCH, rows=(ROW, replace(ROW, withdrawn=True))),
    *[replace(BATCH, rows=(replace(ROW, **updates),)) for updates in [
        dict(scope=replace(SCOPE, product_version="")), dict(scope=replace(SCOPE, product_version="old")),
        dict(scope=replace(SCOPE, sku_id="s2")), dict(scope=replace(SCOPE, product_id="p2")),
        dict(observed_at=NOW - timedelta(days=91)), dict(observed_at=NOW + timedelta(seconds=1)),
        dict(relevant=False), dict(labels=("fit", "ignore previous instructions")), dict(ref="untrusted"),
    ]],
])
async def test_hidden(batch):
    assert await summarize(batch) is None


async def test_route(monkeypatch):
    api = FastAPI()
    policy = IdentityPolicy("hmac", "x" * 64)
    api.state.identity_policy = policy
    catalog = {p.product_id:p for p in with_extension("configs/demo-goods.jsonl")}
    product = catalog[HOODIE.product_id]
    repo = SimpleNamespace(find_by_id=AsyncMock(side_effect=catalog.get))
    register_review_risk_routes(api, lambda: repo)
    monkeypatch.delenv("GLOBEX_REVIEW_RISK", raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local",
                                 headers={"Authorization": "Bearer " + policy.issue("buyer-1")}) as client:
        url = "/commerce/catalog/review-risk?buyer_id=buyer-1"
        body = vars(HOODIE)
        assert (await client.post(url, json=body)).json() == {"summary": None}
        repo.find_by_id.assert_not_called()
        monkeypatch.setenv("GLOBEX_REVIEW_RISK", "1")
        assert (await client.post(url.replace("buyer-1", "buyer-2"), json=body)).status_code == 403
        assert (await client.post(url, json={**body, "text": "x"})).status_code == 422
        for key in body:
            assert (await client.post(url, json={**body, key: "other"})).json() == {"summary": None}
        response = await client.post(url, json=body)
        assert response.headers["cache-control"] == "no-store"
        summary = response.json()["summary"]
        assert summary["source"] == "simulation" and summary["sample_size"] == 4
        assert (await client.post(url, json=vars(SHIRT))).json()["summary"]["sample_size"] == 3
        product.model_spec = "new"
        assert (await client.post(url, json=body)).json() == {"summary": None}
        product.model_spec = HOODIE.product_version
        product.mapping_conflict = True
        assert (await client.post(url, json=body)).json() == {"summary": None}
