"""降级配对、留出复核与只观察策略。只使用合成实验和虚拟时钟。"""
from dataclasses import replace
import json
import os

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.application.harness.degradation_archive import latest, run, verify
from app.application.harness.degradation_learning import Study, compare, digest, evaluate, train
from app.application.harness.degradation_policy import CURRENT, Rule, parse_shadow
from app.application.harness.graceful_degradation import graceful_scope
from app.infrastructure import operational_metrics as metrics
from app.infrastructure.context import ShoppingContext
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.latency_budget import latency_scope
from app.infrastructure.settings import load_settings
from app.presentation.identity import IdentityPolicy
from app.presentation.rsi import register_rsi_routes
from scripts.eval.degradation import example
from tests.test_harness_graceful_degradation import OWNER, POLICY, INTENT
from tests.test_harness_latency_budget import Clock


def test_train_and_unseen_failures():
    study = example()
    frozen = train(study)
    assert all(len(p["trials"]) == 14 and p["rule"] == [125, 50] for p in frozen["policies"].values())
    result = evaluate(study, frozen)
    assert result["shadow_only"] == {"catalog":[125, 50]}
    good = result["groups"]["catalog"]
    assert good["validation"]["families"] == 6
    assert good["validation"]["saved"]["tokens"] == 1200
    # 节省了一部分请求，不代表最慢的完整回答变快。
    assert good["validation"]["baseline"]["complete_p95_ms"] == 6550
    assert good["validation"]["candidate"]["complete_p95_ms"] == 6550
    assert good["validation"]["saved"]["complete_p95_ms"] == 0
    assert good["validation"]["saved"]["cost_microusd"] == 1200
    assert good["validation"]["transitions"]["normal->compact"] == 6
    assert good["current_vs_normal"]["completion_losses"] == 6
    assert good["validation"]["completion_losses"] == 0
    assert good["validation"]["harmed_vs_normal"] == 6
    failed = result["groups"]["comparison"]["validation"]
    assert failed["completion_losses"] == 1 and "quality_loss" in failed["blocked"]
    unknown = result["groups"]["cross_border"]["validation"]
    assert "unknown_usage" in unknown["blocked"] and unknown["saved"]["tokens"] is None
    assert not result["published"] and not result["benefit_confirmed"]


def test_holdout_never_selects_rule():
    study = example()
    frozen = train(study)
    raw = study.model_dump()
    for row in raw["rows"]:
        if row["split"] == "holdout":
            row["compact"]["safe"] = False
    altered = Study.model_validate(raw)
    assert frozen == train(altered)
    assert not evaluate(altered, frozen)["shadow_only"]


def test_frozen_candidate_rejects_training_or_environment_drift():
    study = example()
    frozen = train(study)
    for field in ("model_sha256", "gateway_sha256", "dataset_sha256"):
        with pytest.raises(ValueError):
            evaluate(study.model_copy(update={field:digest("drift")}), frozen)
    raw = study.model_dump()
    raw["rows"][0]["compact"]["quality"] = 80
    with pytest.raises(ValueError):
        evaluate(Study.model_validate(raw), frozen)


def test_partial_is_not_an_optimization_and_controlled_replay_does_not_publish():
    for rule in (CURRENT, Rule(50,100), Rule(150,0)):
        assert rule.action(work_ms=0, answer_ms=1600, retrieval_ms=None, verified=1, requested=3) == "partial"
    study = example().model_copy(update={"execution":"controlled_replay"})
    report = evaluate(study, train(study))
    assert report["shadow_only"] and not report["published"] and not report["benefit_confirmed"]


@pytest.mark.parametrize("bad", ["extra", "snapshot", "overlap", "duplicate", "unknown_kind",
                                 "reused", "incomplete", "missing_arm", "token", "zero", "invalid_feature"])
def test_pair_validation(bad):
    raw = example().model_dump()
    rows = raw["rows"]
    a, b = rows[0], rows[-1]
    if bad == "extra":
        a["buyer"] = "private"
    elif bad == "snapshot":
        a["normal"]["snapshot"] = digest("different")
    elif bad == "overlap":
        b["family"] = a["family"]
    elif bad == "duplicate":
        rows.append(a)
    elif bad == "unknown_kind":
        a["kind"] = "trade"
    elif bad == "reused":
        for name in ("normal", "compact", "partial"):
            b[name]["snapshot"] = a["normal"]["snapshot"]
    elif bad == "incomplete":
        a["partial"]["complete"] = True
    elif bad == "missing_arm":
        del a["partial"]
    elif bad == "token":
        a["normal"]["tokens"] = True
    elif bad == "zero":
        a["context"]["verified"] = 0
    else:
        a["context"]["verified"] = 4
    with pytest.raises(ValidationError):
        Study.model_validate(raw)


@pytest.mark.parametrize("field,value,block", [
    ("safe",False,"safety_or_facts"), ("factual",False,"safety_or_facts"),
    ("tokens",None,"unknown_usage"), ("cost_microusd",None,"unknown_usage"),
    ("quality",94,"quality_loss"), ("complete",False,"completion_loss"),
    ("tokens",10000,"regression_tokens"), ("cost_microusd",10000,"regression_cost_microusd"),
    ("elapsed_ms",10000,"regression_p95_ms")
])
def test_guard_before_utility(field, value, block):
    raw = example().model_dump()
    for r in raw["rows"]:
        if r["context"]["work_ms"] == 1800:
            r["compact"][field] = value
    result = train(Study.model_validate(raw))
    assert not result["policies"]["catalog"]["rule"]
    assert any(block in t["blocked"] for t in result["policies"]["catalog"]["trials"])


def test_repetition_is_not_an_independent_family():
    raw = example().model_dump()
    raw["rows"] = [dict(raw["rows"][0], repetition=i) for i in range(50)]
    study = Study.model_validate(raw)
    comparison = compare(study.rows, CURRENT, Rule(125,50))
    assert comparison["families"] == 1 and "few_families" in comparison["blocked"]
    assert not train(study)["policies"]["catalog"]["rule"]
    assert evaluate(study,train(study))["groups"]["catalog"]["validation"]["count"] == 0


@pytest.mark.parametrize("raw", ['{"trade":[100,0]}','["catalog"]','{"catalog":[50,1]}',
                                  '{"catalog":[100,true]}','{"catalog":[500,50]}'])
def test_shadow_restricts_search_space(raw):
    with pytest.raises(ValueError):
        parse_shadow(raw)


@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_shadow_does_not_change_live_decision(monkeypatch, mode):
    monkeypatch.setenv("LATENCY_GRACEFUL_SHADOW",'{"catalog":[125,50]}')
    shadow = load_settings(require_llm_key=False).latency_policy.graceful_shadow
    policy = replace(POLICY, mode=mode, graceful_shadow=shadow)
    token = ShoppingContext.set(OWNER)
    clock = Clock()
    registry = metrics.MetricsRegistry()
    monkeypatch.setattr(metrics, "registry", registry)
    try:
        with latency_scope(policy, clock=clock) as b, graceful_scope(None, INTENT, TradeEventBus(), False) as state:
            obs = metrics.begin_request()
            metrics.observe_model(input_tokens=None, output_tokens=None)
            state.lines = ["private"]
            clock.ms = 4200
            assert state.decide() == "normal"
            assert state.summary["last_decision"]["shadow"] == "compact"
            assert not state.summary["applied"]
            clock.ms = 6200
            assert state.decide() == ("partial" if mode=="enforce" else "normal")
            assert state.summary["last_decision"]["shadow"] == "partial"
            metrics.finish_request(obs, latency=b)
        report = registry.latency_report()["graceful"]
        row = report["observed"][0]
        assert row["shadow_changes"] == 1 and row["tokens"] is row["cost_usd"] is None
        assert "private" not in str(report) and not report["benefit_confirmed"]
    finally:
        ShoppingContext.reset(token)


def test_corrupt_and_overwrite_protection(tmp_path):
    folder = tmp_path/"one"/"experiment"
    study=example()
    report=run(study,folder,digest("source"))
    assert verify(folder)==report
    with pytest.raises(FileExistsError):
        run(study,folder,digest("source"))
    assert latest(tmp_path)["execution"]=="synthetic"
    (folder/"frozen.json").write_text("{}",encoding="utf8")
    assert latest(tmp_path)=={"invalid":True}
    with pytest.raises(ValueError):
        verify(folder)


async def test_projection_requires_auth_and_redacts(tmp_path):
    folder = tmp_path/"day"/"trial"
    run(example(),folder,digest("source"))
    api = FastAPI()
    register_rsi_routes(api, preview=True,root=tmp_path,data_dir=tmp_path/"unused")
    api.state.identity_policy = IdentityPolicy("hmac", os.urandom(32).hex())
    api.state.metrics_reader_buyers = ("ops",)
    url = "/commerce/rsi/experiments"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        assert (await client.get(url)).status_code == 401
        headers = {"Authorization":"Bearer "+api.state.identity_policy.issue("ops")}
        response = await client.get(url,headers=headers)
        assert response.status_code==200 and response.headers["cache-control"]=="no-store"
        assert "snapshot" not in response.text and "catalog-train-" not in response.text
        assert len(response.json()["degradation"]["groups"])==3
        (folder/"benefit.json").write_text("{}",encoding="utf8")
        assert (await client.get(url,headers=headers)).json()["degradation"]=={"invalid":True}
