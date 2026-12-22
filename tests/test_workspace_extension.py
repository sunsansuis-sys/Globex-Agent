import httpx
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.ag_ui_journal import AGUIJournal, JournalConflict, JournalForbidden, JournalNotFound
from app.infrastructure.embedding.openai_embedding_client import CatalogAPI
from app.infrastructure.persistence.catalog_extension import with_extension
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.retrieval.dense_catalog import DenseCatalog
from tests.test_ag_ui_journal import body

PATH = Path("configs/demo-goods.jsonl")


async def test_history_management_atomic_and_persistent(tmp_path):
    j = AGUIJournal(tmp_path/"history.db")
    for i in range(3):
        await j.reserve(body(f"r{i}",f"s{i}"),"b1","owner")
        if i != 2:
            await j.append(f"r{i}", "owner", [{"type":"RUN_FINISHED","threadId":f"s{i}","runId":f"r{i}"}])
    await j.manage_history("b1",["s0"],"rename","标题")
    await j.manage_history("b1",["s0"],"pin")
    assert (await j.sessions("b1"))[0]["title"]=="标题"
    with pytest.raises(JournalForbidden):
        await j.manage_history("b2",["s0"],"delete")
    with pytest.raises(JournalConflict):
        await j.manage_history("b1",["s0","s2"],"delete")
    assert len(await j.sessions("b1"))==3
    await j.manage_history("b1",["s0","s1"],"delete")
    j = AGUIJournal(tmp_path/"history.db")
    assert set(await j.deleted_history("b1"))=={"s0","s1"}
    assert not await j.deleted_history("b2")
    with pytest.raises(JournalNotFound):
        await j.session("s0","b1")
    with pytest.raises(JournalConflict):
        await j.reserve(body("retry","s0"),"b1","owner")


async def test_owned_history_api(tmp_path):
    from tests.test_ag_ui_journal import application
    journal = AGUIJournal(tmp_path/"directory.db")
    await journal.reserve(body(), "b1", "agent")
    await journal.append("r1","agent",[{"type":"RUN_FINISHED","threadId":"s1","runId":"r1"}])
    app = application(SimpleNamespace(journal=journal))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test/commerce/ag-ui/") as c:
        url="history?buyer_id=b1"
        assert (await c.post(url,json=dict(action="rename",ids=["s1"],title="  "))).status_code==422
        assert (await c.post("history?buyer_id=b2",json=dict(action="delete",ids=["s1"]))).status_code==403
        for action in ("pin","rename","unpin"):
            assert (await c.post(url,json=dict(action=action,ids=["s1"],title="选购"))).status_code==200
        item=(await c.get("sessions?buyer_id=b1")).json()["sessions"][0]
        assert item["title"]=="选购" and not item.get("pinned")
        assert (await c.post(url,json=dict(action="delete",ids=["s1"]))).status_code==200
        assert (await c.get("sessions?buyer_id=b1")).json()=={"sessions":[],"deleted":["s1"]}


async def test_extension_and_accessory_scope():
    rows=with_extension(PATH)
    repo=InMemoryProductRepository(rows)
    engine=CatalogSearchUseCase(repo)
    for query, kind in [("推荐一台笔记本电脑","笔记本电脑"),("laptop","笔记本电脑"),
                        ("笔记本电脑支架","笔记本支架"),("纸质笔记本","笔记本")]:
        result=await engine.execute(ProductSearchSpec(normalized_query=query,top_k=5))
        assert result["hits"] and {p["product_type"] for p in result["hits"]}=={kind}
        if kind=="笔记本电脑":
            assert len(result["hits"])==4
    cheap=await engine.execute(ProductSearchSpec(normalized_query="笔记本电脑",price_max_major=500))
    assert not cheap["hits"]
    base=CatalogSearchUseCase(InMemoryProductRepository())
    assert not (await base.execute(ProductSearchSpec(normalized_query="笔记本电脑")))["hits"]


def test_standalone_does_not_override_content():
    from app.domain.catalog.product_attributes import query_intent
    from app.application.usecases.joint_selection import review_rewrite
    assert query_intent("装洗发水的分装瓶").kind == "分装瓶"
    assert query_intent("洗发水").named_kind == "洗发水"
    spec = ProductSearchSpec(normalized_query="笔记本电脑", category="办公学习")
    checked, _, _ = review_rewrite(None, spec, "适合编程学习的笔记本电脑", {}, False)
    assert checked.product_type == "笔记本电脑" and not checked.category
    assert review_rewrite(None, spec, "笔记本电脑", {}, True)[0].category == "办公学习"


def test_extension_rejects_duplicates(tmp_path):
    line=PATH.read_text(encoding="utf8").splitlines()[0]
    f=tmp_path/"duplicate.jsonl"
    f.write_text(line+"\n"+line,encoding="utf8")
    with pytest.raises(ValueError,match="重复"):
        with_extension(f)


async def test_api_vectors_model_isolation_and_normalization(tmp_path):
    products=with_extension(PATH)[-3:]
    client=SimpleNamespace(embed_batch=AsyncMock(side_effect=lambda xs:[[0,3,4] for _ in xs]))
    for name, encoded in [("one",True),("one",False),("two",True)]:
        settings=SimpleNamespace(embedding_base_url="https://example.invalid/v1",embedding_model=name,
                                 embedding_dim=3,embedding_version="v1")
        api=CatalogAPI(client,settings)
        dense=await DenseCatalog.build(products,api,api.version,tmp_path/"api.db",rank_items=True)
        assert bool(dense.encoded)==encoded
        assert (await dense.match("test")).ranking.provider=="embedding_api"
    for bad in ([0,0,0],[0,1],[float("nan"),1,2]):
        client.embed_batch.side_effect=lambda xs:[bad]
        with pytest.raises(ValueError):
            await api.embed("test")
