"""建议、确认重查和交易相互隔离。"""
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.presentation.visual_search import register_visual_routes
from tests.test_retrieval_algorithm_contracts import _product, _sku


def catalog():
    return InMemoryProductRepository([
        _product(kind="背包",skus=[_sku("P1001",1,"红色 20L",180),_sku("P1001",2,"蓝色 20L",90)]),
        _product(1002,kind="背包",skus=[_sku("P1002",1,"红色 10L",25)]),
        replace(_product(1003,kind="背包",skus=[_sku("P1003",1,"红色 20L",30)]),mapping_conflict=True),
    ])


@pytest.fixture
async def store():
    repo = catalog()
    api = FastAPI()
    register_visual_routes(api,lambda:repo)
    policy = api.state.identity_policy = IdentityPolicy(mode="hmac",secret="local-test"*4)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url="http://offline") as c:
        async def ask(buyer="a",**overrides):
            params=dict(query="20L背包",sku_spec="红色",price_max_major=100,flexible_spec=True)
            params.update(overrides)
            r=await c.post("/commerce/catalog/visual-search",params={"buyer_id":buyer},
                           headers={"Authorization":"Bearer "+policy.issue(buyer)},json=params)
            assert r.status_code==200,r.text
            return r.json()
        yield repo,ask


async def test_multi_round_feedback(store):
    _, ask = store
    first = await ask(feedback={})
    alt, budget = first["proposals"]
    lock = dict(fixed_budget=True)
    second = await ask(feedback=lock)
    only, = second["proposals"]
    assert only["skip_token"] == alt["skip_token"] and "budget_advice" not in second["recovery"]
    assert (await ask(feedback=lock, choice=budget["choice"]))["reason"] == "stale_choice"
    accepted = await ask(feedback=lock, choice=only["choice"])
    assert accepted["skip_tokens"]["P1001"] == only["skip_token"]
    refused = dict(lock, skipped=[only["skip_token"]])
    exhausted = await ask(feedback=refused)
    assert not exhausted["hits"] and "proposals" not in exhausted
    assert (await ask(feedback=refused, choice=only["choice"]))["reason"] == "stale_choice"
    updated = await ask(feedback=refused, query="背包", sku_spec=None)
    assert "P1001" not in updated["skip_tokens"] and "P1002" in updated["skip_tokens"]
    for params in [dict(buyer="b", feedback=refused), dict(feedback=lock)]:
        assert (await ask(**params))["proposals"][0]["change"] == "spec"


async def test_cross_market_feedback():
    from app.application.usecases.catalog_negotiation import Feedback
    products = [replace(p, canonical_product_id="same") for p in (await catalog().list_all())[:2]]
    skipped = Feedback("a").token("same", "P1001")
    repo = InMemoryProductRepository(products)
    for hybrid in (True, False):
        engine = CatalogSearchUseCase(repo, hybrid_enabled=hybrid,
                                      feedback=Feedback("a", frozenset([skipped])))
        spec = ProductSearchSpec(normalized_query="背包")
        for terms in [spec, replace(spec, price_max_major=1), replace(spec, sku_spec="绿色")]:
            proposals = []
            response = await engine.execute(terms, proposals=proposals, flexible_spec=True)
            assert not response["hits"] and not proposals


async def test_choose_one_change_only(store):
    repo,ask=store
    initial=await ask()
    assert not initial["hits"]
    spec,budget=initial["proposals"]
    assert spec["change"]=="spec" and spec["amount"]==90 and spec["proposed_spec"]=="蓝色 20L"
    assert budget["change"]=="budget" and budget["increase"]==80 and "title" not in budget
    assert all("product_id" not in p and "sku_id" not in p and p["retained"] for p in (spec,budget))
    for p,sku,cap in [(spec,"P1001-S2",100),(budget,"P1001-S1",180)]:
        new=await ask(choice=p["choice"])
        assert new["reason"]=="negotiated"
        card,=new["hits"]
        assert card["eligible_sku_ids"]==[sku]
        assert card["pricing"]["price_max_major"]==cap and card["pricing"]["within_budget"]
    assert [s.stock for s in (await repo.find_by_id("P1001")).skus]==[8,8]
    assert [p["change"] for p in (await ask(flexible_spec=False))["proposals"]]==["budget"]


@pytest.mark.parametrize("mutation",["stock","remaining","price","buyer","destination","quantity","input","digest"])
async def test_drift_never_substitutes(store,mutation):
    repo,ask=store
    choice=(await ask())["proposals"][0]["choice"]
    sku=(await repo.find_by_id("P1001")).skus[1]
    changes=dict(choice=choice)
    if mutation=="stock": sku.stock=0
    elif mutation=="remaining": sku.stock=6
    elif mutation=="price": sku.price=_sku("P1001",2,"蓝色 20L",89).price
    elif mutation=="buyer": changes["buyer"]="b"
    elif mutation=="destination": changes["ship_to"]="US"
    elif mutation=="quantity": changes["quantity"]=2
    elif mutation=="input": changes["sku_spec"]="灰色"
    else: changes["choice"]="0"*64
    r=await ask(**changes)
    assert r["reason"]=="stale_choice" and not r["hits"]


@pytest.mark.parametrize("scope",["unit","subtotal","landed"])
async def test_exact_budget_basis_and_stable_constraints(scope):
    engine=CatalogSearchUseCase(catalog())
    spec=ProductSearchSpec(normalized_query="20L背包",sku_spec="红色",quantity=2,ship_to="CN",
                           price_scope=scope,price_max_major=1)
    result=await engine.execute(spec)
    advice=result["recovery"]["budget_advice"]
    assert not result["hits"] and advice["price_scope"]==scope
    assert "暂无库存" not in result["recovery"]["message"]
    assert advice["amount"]>= (180 if scope=="unit" else 360)
    for extra in [dict(sku_id="P1001-S1"),dict(ship_to="JP"),dict(quantity=99),
                  dict(required_material_tags=["天然纤维"]),dict(max_weight_kg=.01)]:
        r=await engine.execute(replace(spec,**extra))
        assert not r["hits"] and "budget_advice" not in r["recovery"]
