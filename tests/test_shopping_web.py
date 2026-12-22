from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from app.application.agents.orchestrator import SubmitIntentInput
from app.application.usecases.catalog_search import CatalogSearchUseCase, ProductSearchSpec
from app.infrastructure.persistence.catalog_extension import with_extension
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.rag.knowledge_retrieval import supported_insights
from app.infrastructure.shopping_web import ShoppingWeb, can_assist, cited_lines, keyword


async def test_distinct_local_cards_and_material():
    catalog = with_extension("configs/demo-goods.jsonl")
    engine = CatalogSearchUseCase(InMemoryProductRepository(catalog))
    browse = await engine.execute(ProductSearchSpec("衣服", top_k=6))
    assert len({row["product_type"] for row in browse["hits"]}) == 6
    assert not any(row["product_type"] == "运动鞋" for row in browse["hits"])
    assert not (await engine.execute(ProductSearchSpec("衣服", price_max_major=20)))["hits"]
    from app.domain.catalog.product_attributes import browse_apparel
    assert browse_apparel("还没确定买什么衣服，先看看")
    assert not browse_apparel("买衣服用的收纳袋")
    for term in ["羊毛衫", "羊毛针织衫", "羽绒服"]:
        result = await engine.execute(ProductSearchSpec(term))
        assert not result["hits"] and result["recovery"]["catalog_checked"]
    assert not (await engine.execute(ProductSearchSpec("针织衫", required_material_tags=["羊毛"])))["hits"]
    assert (await engine.execute(ProductSearchSpec("衬衫", required_material_tags=["棉"])))["hits"]


def test_guide_is_scoped():
    other = [{"source": "camping.md", "content": "帐篷"}]
    rows, _ = supported_insights("服装有哪些品类", other)
    assert len(rows) == 1 and "衬衫" in rows[0]["content"] and rows[0]["usage"] == "category_reference_only"
    assert not supported_insights("羊毛衫进口关税", other)[0]
    assert not supported_insights("羊毛衫保修多久", other)[0]
    assert supported_insights("行李箱收纳衣服", other)[0][0]["source"] == "camping.md"


def test_private_or_protected_requests_stay_local():
    intent = SubmitIntentInput("thread", "tester", "zh-CN", "CNY", "想买羊毛衫", interactive=True)
    assert can_assist(intent, False)
    assert not can_assist(intent, True)
    assert not can_assist(replace(intent, interactive=False), False)
    assert not can_assist(replace(intent, shopping_task={"source":"automation"}), False)
    for text in ("付款", "下单", "查P820001", "只查本地", "不要联网", "用户@example.com", "电话12345678900"):
        assert not can_assist(replace(intent, raw_query=text), False)
    assert not can_assist(replace(intent, raw_query="只在本地找衣服"), False)
    assert keyword("我想买咖啡磨豆机", {}) == "咖啡磨豆机"
    assert keyword("想买一件羊毛衫", {"normalized_query":"历史信息"}) == "羊毛衫"
    assert not keyword("推荐几款", {"normalized_query":"上一个人的信息"})


def response(url="https://example.org/wool"):
    text = "圆领羊毛衫。 (来源)"
    return dict(status="completed", output=[
        dict(type="web_search_call", status="completed"),
        dict(type="message", content=[dict(type="output_text", text=text,
            annotations=[dict(type="url_citation", url=url, start_index=text.index("("), end_index=len(text))])])])


def test_only_completed_citations():
    assert "example.org" in cited_lines(response())[0]
    for url in ("http://example.org", "https://127.0.0.1", "https://foo.local", "https://a@evil.com", "javascript:alert()"):
        assert not cited_lines(response(url))
    value = response()
    value["output"].pop(0)
    assert not cited_lines(value)


@pytest.fixture
def web():
    return ShoppingWeb(SimpleNamespace(gateway_ha_enabled=True, gateway_backup_url="https://api.openai.com/v1",
        gateway_backup_key="fixture", gateway_backup_model="gpt-5.4-mini"), None)


async def test_automatic_search_once_and_no_external_card(monkeypatch, web):
    calls = []
    async def post(self, url, *, json, headers):
        calls.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url), json=response())
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    empty = {"hits": [], "recovery":{"reasons":["no_match"]}}
    events = []
    answer = await web.supplement("想买一件羊毛衫", empty, {}, events.append)
    assert len(calls)==1 and "想买" not in calls[0]["input"] and calls[0]["store"] is False
    assert events==["running","completed"] and "https://" in answer and "本地" in answer and not empty["hits"]
    assert not await web.supplement("想买羊毛衫", {"hits":[{}]}, {}, events.append)
    assert not await web.supplement("想买羊毛衫", dict(empty, recall_strategy="exact_id_lookup"), {}, events.append)
    assert not await web.supplement("想买羊毛衫", None, {}, events.append)
    assert len(calls)==1
    answer = await web.supplement("今年流行什么衣服", {"hits":[{"product_type":"衬衫"}]}, {}, events.append)
    assert "本地试选" in answer and "联网参考" in answer and len(calls)==2


async def test_restore_variety_when_model_picks_one_dress(web):
    from unittest.mock import AsyncMock
    web.search_local = AsyncMock()
    projection = SimpleNamespace(has_result=True, result={"hits":[{"product_type":"连衣裙"}]})
    await web.ensure_local("买衣服，先随便看看", projection, {"product_type":"连衣裙", "price_max_major":200})
    web.search_local.assert_awaited_once_with(normalized_query="衣服", price_max_major=200)
    projection.result["recall_strategy"] = "apparel_browse"
    await web.ensure_local("买衣服，先随便看看", projection, {})
    await web.ensure_local("想要连衣裙", projection, {})
    assert web.search_local.await_count == 1


async def test_timeout_and_disabled(monkeypatch, web):
    async def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("fixture")
    monkeypatch.setattr(httpx.AsyncClient, "post", timeout)
    async def request():
        return await web.supplement("想买羊毛衫", {"hits":[]}, {}, lambda _: None)
    assert "超时" in await request()
    web.key = ""
    assert "未配置" in await request()
