"""功能必须落在同一款、同一可售规格，排序和目录补查不允许绕过。"""
from dataclasses import replace
import pytest

from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.catalog.requirements import parse, check
from tests.test_retrieval_algorithm_contracts import _product, _sku, _search
from tests.test_visual_search import client, repo, search


@pytest.mark.parametrize("query,yes,no", [
    ("至少一升","1200ml","900ml"),
    ("不超过45瓦","30W","65W"),
    ("三口充电器","三口全球插脚","四口"),
    ("单个HDMI 4K 60Hz","HDMI4K60Hz","双HDMI4K60Hz"),
    ("显色指数九十五","显色指数95","显色指数90"),
    ("背包不要防雨罩","无防雨罩","带防雨罩"),
    ("双层过滤","双层过滤","三层过滤"),
    ("至少两万毫安时","20000mAh","10000mAh"),
    ("舒适温度为五摄氏度","舒适温5℃","舒适温-5℃"),
    ("舒适温零下10度","-10°C","10°C"),
    ("四件套","4件","14件"),
    ("检测水中铅含量","检测水中铅含量","检测水中铜含量"),
])
def test_requirements(query,yes,no):
    p=_product(skus=[_sku("P1001",1,"黑色",99)])
    req=parse(query)
    assert req and not check(replace(p,model_spec=yes),p.skus[0],req)
    assert check(replace(p,model_spec=no),p.skus[0],req)
    assert check(p,p.skus[0],req)
    assert not parse("买三件，预算500元")


@pytest.mark.parametrize("path",["keyword","dense","hybrid"])
async def test_same_sku_only(path):
    p=_product(kind="充电器",title="充电器",skus=[
        _sku("P1001",1,"三口 30W",50),_sku("P1001",2,"双口 65W",70),
        _sku("P1001",3,"三口 65W",95)])
    engine,_=_search([p],path=path)
    q=ProductSearchSpec(normalized_query="三口65W充电器",product_type="充电器")
    r=await engine.execute(q)
    card=r["hits"][0]
    assert card["eligible_sku_ids"]==["P1001-S3"]
    assert len(card["skus"])==1 and card["pricing"]["sku_id"]=="P1001-S3"
    assert len(card["evidence"]["verified_requirements"])==2
    for extra in (dict(price_max_major=75),dict(sku_id="P1001-S2"),dict(quantity=10)):
        assert not (await engine.execute(replace(q,**extra)))["hits"]


async def test_conflict_and_missing():
    p=replace(_product(kind="背包",title="背包 20L"),model_spec="35L")
    engine,_=_search([p])
    for query in ("20L背包","35L背包","带防雨罩的背包"):
        assert not (await engine.execute(ProductSearchSpec(normalized_query=query)))["hits"]


def test_official_bundle_is_not_order_quantity():
    p = _product(title="旅行三件套",kind="旅行套装")
    req = parse("旅行三件套，买两件")
    assert len(req)==1 and not check(p,p.skus[0],req)
    assert check(p,_sku("P1001",2,"4件",50),req)=="requirement_conflict"
    isolated=replace(p,mapping_conflict=True)
    assert not check(isolated,p.skus[0],req)
    assert check(isolated,_sku("P1001",2,"4件",50),req)=="requirement_conflict"
    assert check(isolated,p.skus[0],parse("旅行三件套 20L"))=="requirement_conflict"


async def test_visual_and_text(client):
    for asset in ("backpack",None):
        r=await search(client,asset,"35L背包带防雨罩")
        assert r["hits"] and all(h["evidence"]["verified_requirements"] for h in r["hits"])
        assert not (await search(client,asset,"999L背包"))["hits"]
