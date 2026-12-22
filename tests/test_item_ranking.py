"""仅用合成向量验证商品级排序、证据边界与回退。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.retrieval.dense_catalog import DenseCatalog
from tests.test_retrieval_algorithm_contracts import _product


def vector(score):
    v = np.zeros(1024, dtype=np.float32)
    v[:2] = score, (1 - score**2)**.5
    return v


async def engine_for(tmp_path, products, hybrid=False):
    def doc(text):
        if text.startswith("台灯。"):
            return vector(.8)
        if text.startswith("背包。"):
            return vector(.3)
        if text.startswith("Dim"):
            return vector(.4)
        if text.startswith("Bright"):
            return vector(.58)
        return vector(.61 if text.startswith("use") else .2)

    async def encode(texts):
        return [doc(text) for text in texts]

    client = SimpleNamespace(embed_batch=encode, embed=AsyncMock(return_value=vector(1)))
    repo = InMemoryProductRepository(products)
    repo.dense_catalog = await DenseCatalog.build(products,client,"v1",tmp_path/"vectors",rank_items=True)
    return CatalogSearchUseCase(repo,hybrid_enabled=hybrid),client


def items():
    return [_product(7531,kind="台灯", title="Dim", description="use reading"),
            _product(7532,kind="台灯", title="Bright", description="use study"),
            _product(7533,kind="背包", title="Pack", description="study kit")]


@pytest.mark.parametrize("hybrid",[False,True])
async def test_rank_and_price(tmp_path,hybrid):
    engine,client = await engine_for(tmp_path,items(),hybrid)
    spec = ProductSearchSpec(normalized_query="quiet study corner",ship_to="CN",top_k=1)
    result = await engine.execute(spec)
    assert client.embed.await_count == 1
    assert result["hits"][0]["product_id"] == "P7532"
    assert result["hits"][0]["evidence"]["item_ranking"] == "local_semantic"
    assert result["hits"][0]["evidence"]["basis"] == "candidate"
    assert result["rerank_applied"] and result["retrieval_diagnostics"]["item_rejected"] == 1
    assert not (await engine.execute(replace(spec,price_max_major=.01)))["hits"]
    assert not (await engine.execute(replace(spec,ship_to="JP")))["hits"]
    calls = client.embed.await_count
    exact = await engine.execute(replace(spec,normalized_query="P7531"))
    assert exact["hits"][0]["product_id"] == "P7531"
    assert "item_ranking" not in exact["hits"][0]["evidence"]
    assert client.embed.await_count == calls


@pytest.mark.parametrize("mode",["repeat","conflict","unavailable","stale"])
async def test_weak_purpose_needs_independent_eligible_support(tmp_path,mode):
    a,b,c = items()
    if mode=="repeat":
        b = replace(b,description=a.description)
    elif mode=="conflict":
        b = replace(b,mapping_conflict=True)
    elif mode=="unavailable":
        b.skus[0].stock=0
    engine,_ = await engine_for(tmp_path,[a,b,c])
    if mode=="stale":
        b.description = "changed after indexing"
    r = await engine.execute(ProductSearchSpec(normalized_query="quiet study corner"))
    assert not r["hits"]
    assert "unconfirmed_use" in r["recovery"]["reasons"]
    assert r["shortfall"]["reason"]=="low_relevance"


async def test_disabled_or_failed_ranker_does_not_fabricate_evidence(tmp_path):
    engine,client = await engine_for(tmp_path,items())
    client.embed.side_effect=RuntimeError("offline")
    r = await engine.execute(ProductSearchSpec(normalized_query="quiet study corner"))
    assert r["retrieval_diagnostics"]["semantic_recall"]=="unavailable"
    assert r["hits"] and all("item_ranking" not in h["evidence"] for h in r["hits"])


async def test_pure_name_is_not_an_accessory_reference(tmp_path):
    engine,client = await engine_for(tmp_path,[
        _product(9101,title="纸质笔记本",kind="笔记本"),
        _product(9102,title="电脑充电器",kind="充电器",description="支持笔记本电脑及纸质笔记本配套灯")])
    r = await engine.execute(ProductSearchSpec(normalized_query="纸质笔记本"))
    assert [h["product_id"] for h in r["hits"]]==["P9101"]
    client.embed.assert_not_awaited()


async def test_explicit_type_uses_details_and_cannot_bypass_rejection(tmp_path):
    a,b,c = items()
    engine,_ = await engine_for(tmp_path,[a,replace(b,description=a.description),c])
    spec = ProductSearchSpec(normalized_query="quiet study corner",product_type="台灯")
    result = await engine.execute(spec)
    assert not result["hits"] and "unconfirmed_use" in result["recovery"]["reasons"]
    assert result["retrieval_diagnostics"]["semantic_recall"] == "within_type"


def test_specific_description_can_distinguish_shared_purpose():
    from app.infrastructure.retrieval.dense_catalog import ItemRanking, _detail, _purpose
    a,b,_ = items()
    b = replace(b,description=a.description)
    ranker = ItemRanking({_purpose(a):0,_detail(a):1,_detail(b):2},np.array([.52,.40,.71]))
    assert [p for _,p in ranker.rank([(9,a),(1,b)],"台灯")] == [b]

