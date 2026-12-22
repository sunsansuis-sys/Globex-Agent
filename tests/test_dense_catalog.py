"""本地模型通道确定性测试，不依赖模型权重或网络。"""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio

import pytest
import numpy as np

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.embedding.local_bge import LocalBGE
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.retrieval.dense_catalog import DenseCatalog, SemanticMatch
from tests.test_retrieval_algorithm_contracts import _product


def vector(i=0):
    values = np.zeros(1024, dtype=np.float32)
    values[i] = 1
    return values


def catalog():
    return [_product(7531, kind="台灯", title="Luma", description="阅读照明。色温可调"),
            _product(7532, kind="背包", title="Trail", description="携带衣物")]


async def test_versioned_incremental_cache_and_uncertain_query(tmp_path):
    async def encode(texts):
        return [vector(int("背包" in t)) for t in texts]

    client = SimpleNamespace(embed_batch=encode, embed=AsyncMock(return_value=vector()))
    cache = tmp_path / "model.db"
    a,b = catalog()
    idx = await DenseCatalog.build([a,b,a],client,"v1",cache)
    assert idx.encoded == 2 and (await idx.match("study")).kind == "台灯"
    assert idx.classify((vector()+vector(1))/np.sqrt(2)).kind is None
    assert idx.classify(vector(2)).kind is None
    assert (await DenseCatalog.build([a,b],client,"v1",cache)).encoded == 0
    assert (await DenseCatalog.build([a,replace(b,description="背负")],client,"v1",cache)).encoded == 1
    assert (await DenseCatalog.build([a,b],client,"v2",cache)).encoded == 2
    for bad in ([np.nan]*1024, [0.0]*1024, [1.0], [1.0]*1024):
        with pytest.raises(ValueError):
            idx.classify(bad)
    client.embed_batch = AsyncMock(return_value=[vector()])
    with pytest.raises(ValueError):
        await DenseCatalog.build([a,b],client,"v3",cache)
    with pytest.raises(ValueError):
        await DenseCatalog.build([a,replace(b,mapping_conflict=True)],client,"v4",cache)


@pytest.mark.parametrize("hybrid", [True, False])
async def test_model_is_soft_and_cannot_authorize_facts_or_override_constraints(hybrid):
    a,b = catalog()
    repo = InMemoryProductRepository([a,b])
    model = SimpleNamespace(match=AsyncMock(return_value=SemanticMatch("台灯",.8,.12)))
    repo.dense_catalog = model
    engine = CatalogSearchUseCase(repo,hybrid_enabled=hybrid)
    spec = ProductSearchSpec(normalized_query="quiet study corner")
    result = await engine.execute(spec)
    card = result["hits"][0]
    assert card["product_id"] == a.product_id and card["evidence"]["basis"] == "candidate"
    assert card["evidence"]["catalog_profile"] == "semantic"
    assert not (await engine.execute(replace(spec,price_max_major=.01)))["hits"]
    assert not (await engine.execute(replace(spec,quantity=100)))["hits"]
    assert not (await engine.execute(replace(spec,ship_to="JP")))["hits"]
    calls = model.match.await_count
    for text in ("背包", "P7532", "Trail", "鼠标垫", "不要台灯", "MZ-123"):
        await engine.execute(replace(spec,normalized_query=text))
    assert model.match.await_count == calls
    model.match.return_value = SemanticMatch(None,.59,.01)
    other = replace(spec,normalized_query="Luma")
    assert (await engine.execute(other))["retrieval_diagnostics"]["semantic_recall"] == "abstained"
    model.match.side_effect = RuntimeError("unavailable")
    fallback = await engine.execute(other)
    assert fallback["hits"] and fallback["retrieval_diagnostics"]["semantic_recall"] == "unavailable"
    assert fallback["hits"][0]["evidence"].get("catalog_profile") != "semantic"
    model.match.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await engine.execute(other)


async def test_local_pipe_rejects_bad_input_and_closes_after_cancellation(tmp_path):
    client = LocalBGE(__file__, tmp_path)
    assert await client.embed_batch([]) == []
    with pytest.raises(ValueError):
        await client.embed(" ")
    with pytest.raises(RuntimeError):
        await client.embed("catalog")
    proc = SimpleNamespace(returncode=None, kill=lambda: None, wait=AsyncMock(),
                           stdin=SimpleNamespace(write=lambda data: None, drain=AsyncMock()),
                           stdout=SimpleNamespace(readexactly=AsyncMock(side_effect=asyncio.CancelledError)))
    client.process=proc
    with pytest.raises(asyncio.CancelledError):
        await client.embed("catalog")
    assert client.process is None and proc.wait.await_count == 1
