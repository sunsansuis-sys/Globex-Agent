"""G3.1 类型来源、否定与跨语召回。全部使用构造商品，不访问外部模型。"""
from dataclasses import replace

import pytest

from app.application.harness.search_planner import SearchGoal
from app.domain.catalog.product_attributes import infer_product_type, query_intent
from app.domain.catalog.product_search_spec import ProductSearchSpec
from tests.test_retrieval_algorithm_contracts import _product, _search


@pytest.mark.parametrize("title,kind", [
    ("Nord Vandringsryggsäck", "背包"), ("Firm INPAKZAKKEN", "收纳袋"),
    ("AMP Reisnekkussen", "颈枕"), ("Kopper Koptelefoon", "耳机"),
    ("Studio 扩展坞 USB‑C", "扩展坞"), ("Z 旅行用ドライヤー", "吹风机"),
    ("Łódź Lampka biurkowa", "台灯"), ("Mini Bouteille isotherme", "水壶"),
    ("Botella de aseo", "分装瓶"), ("Q 耳机", "耳机"),
    ("Flex 飯盒 lunchbox", "餐盒"), ("M Notebook 120 pages", "笔记本"),
    ("背包 35L 配防雨罩", "背包"), ("便携餐具附带收纳盒", "餐具"),
    ("Headphones with a case", "耳机"), ("旅行三件套（眼罩、颈枕）", "旅行套装"),
])
def test_catalog_names(title, kind):
    assert infer_product_type(title) == kind


@pytest.mark.parametrize("title", [
    "Notebook", "Notebook computer", "Notebook 16 GB RAM", "充电器保护壳", "笔记本支架替换件",
    "背包肩带", "颈枕替换套", "收纳箱盖", "鼠标垫", "露营灯灯罩", "台灯与挂烫机",
    "Koptelefoontest", "Protection case for headphones", "Laptop stand screws", "hair dryer diffuser",
    "Housse pour sac à dos", "充电器和耳机", "通用配件", "旅行装备",
])
def test_no_type_from_ambiguous_or_accessory_title(title):
    assert infer_product_type(title, "家居生活") is None


@pytest.mark.parametrize("query,kind", [
    ("stand for my work laptop", "笔记本支架"), ("宠物出行用的包", "宠物包"),
    ("陶瓷杯子喝咖啡", "咖啡杯"), ("去徒步想借力下坡", "登山杖"),
    ("衣物要压缩才能放进行李箱", "收纳袋"), ("筷子和勺子，另带收纳盒", "餐具"),
    ("need a bag for a kitten", "宠物包"), ("下班想用杯子喝咖啡", "咖啡杯"),
])
def test_query_hints_never_become_type_constraints(query, kind):
    intent = query_intent(query)
    assert intent.kind == kind
    if intent.contextual:
        assert SearchGoal.parse(query).kind is None
        assert infer_product_type(query) != kind


def test_negative_scoping_and_non_product_uses():
    assert query_intent("不想要背包，找便携台灯").excluded == {"背包"}
    assert query_intent("no headphones, need a power bank").kind == "移动电源"
    assert not query_intent("不用充电的露营灯").excluded
    assert query_intent("登山背包 配防雨罩").lexical_query.endswith("配防雨罩")
    assert query_intent("登山背包 配防雨罩").kind == "背包"
    assert query_intent("咖啡杯套").accessory
    assert infer_product_type("coffee mug lid") is None
    assert infer_product_type("陶瓷咖啡杯套装") == "咖啡杯"
    assert not query_intent("背包和咖啡杯").kind
    assert query_intent("带电脑出门").kind is None
    bundled = query_intent("筷子和勺子，另带收纳盒")
    assert bundled.contextual and bundled.kind == "餐具" and "收纳盒" in bundled.lexical_query
    assert query_intent("低噪按键").kind is None
    assert "静音" in query_intent("低噪按键").lexical_query
    base = ProductSearchSpec(normalized_query="不要背包，找耳机")
    assert base.intent.excluded == {"背包"}
    assert replace(base, normalized_query="背包").intent.kind == "背包"


@pytest.mark.parametrize("path", ["keyword", "hybrid"])
async def test_cross_language_and_constraints(path):
    p = _product(7101, title="Azul Suporte para portátil", description="可放在收纳箱里")
    other = _product(7102, title="Funda para laptop stand")
    engine, _ = _search([other, p], path=path)
    spec = ProductSearchSpec(normalized_query="帮我选把笔记本电脑架高的支架", ship_to="CN")
    hit = (await engine.execute(spec))["hits"][0]
    assert hit["product_id"] == p.product_id and hit["product_type"] == "笔记本支架"
    ev = hit["evidence"]
    assert ev["type_source"] == "title_or_category" and ev["type_match"] == "context"
    assert "product_type" not in ev["checked"] and ev["warranty"] is None
    for filters in [dict(ship_to="JP"), dict(price_max_major=1), dict(quantity=999),
                    dict(sku_spec="完全不同的规格"), dict(required_material_tags=["纯棉"])]:
        assert not (await engine.execute(replace(spec, **filters)))["hits"]
    p.skus[0].stock = 0
    assert not (await engine.execute(replace(spec, product_type="笔记本支架")))["hits"]


@pytest.mark.parametrize("path", ["keyword", "hybrid", "dense"])
async def test_negation_and_accessories_do_not_promote_main_product(path):
    towel = _product(7101, title="浴巾 60cm")
    cloth = _product(7102, title="天然洁面巾")
    engine, _ = _search([towel, cloth], path=path)
    spec = ProductSearchSpec(normalized_query="不要毛巾，我要洁面巾")
    assert [h["product_id"] for h in (await engine.execute(spec))["hits"]] == ["P7102"]
    engine, _ = _search([_product(7111, title="耳机"), _product(7112, title="耳机保护套")], path=path)
    hits = (await engine.execute(ProductSearchSpec(normalized_query="耳机保护套")))["hits"]
    assert len(hits) == 1 and hits[0]["product_id"] == "P7112"
    assert hits[0]["evidence"]["basis"] == "candidate"


async def test_no_type_from_other_listing_or_description():
    p = _product(7101, title="中性用品", description="用于升高电脑的笔记本支架", canonical="same")
    other = _product(7102, title="Laptop stand", canonical="same")
    engine, _ = _search([p, other])
    assert p.effective_product_type is None
    assert not (await engine.execute(ProductSearchSpec(product_id="P7101", product_type="笔记本支架")))["hits"]


def test_negated_context_is_not_a_positive_hint():
    for text in ("not a bag for my dog", "without bottles for shampoo", "不要分装洗发水"):
        assert not query_intent(text).contextual


@pytest.mark.parametrize("text,kind", [
    ("un ratón inalámbrico para trabajar", "鼠标"),
    ("meine Wäsche trocknen", "晾衣架"),
    ("eine Schlafgelegenheit im Zelt", "睡袋"),
    ("quiero mantener caliente mi café", "咖啡杯"),
    ("a USB hub with HDMI for my monitor", "扩展坞"),
    ("not a wireless mouse", None),
    ("water. hiking", None),
    ("hiking with water and hot coffee", None),
])
def test_functional_clues_require_one_positive_intent(text, kind):
    assert query_intent(text).kind == kind


@pytest.mark.parametrize("text,kind", [
    ("para secar el pelo", "吹风机"), ("Haar trocknen", "吹风机"),
    ("mysz bez kabla", "鼠标"), ("raton inalambrico", "鼠标"),
    ("sova i tält", "睡袋"), ("not a borraccia", None),
    ("a USB hub to connect USB accessories and HDMI", "扩展坞"),
    ("HDMI and USB accessories for a monitor", None),
    ("USB accessories to connect HDMI", None),
    ("replacement accessories for a backpack", None),
    ("a backpack with accessories included", "背包"),
    ("dry laundry and hair", None), ("hair. dry", None),
])
def test_indirect_requests_and_accessory_scope(text, kind):
    assert query_intent(text).kind == kind


@pytest.mark.parametrize("path", ["keyword", "hybrid"])
async def test_functional_match_is_soft_and_keeps_constraints(path):
    dryer = _product(7104, title="Travel hair dryer")
    other = _product(7105, title="Backpack", description="Haare trocknen schnell nach dem Sport in Berlin")
    engine, _ = _search([other, dryer], path=path)
    spec = ProductSearchSpec(normalized_query="Haare trocknen schnell nach dem Sport in Berlin")
    hits = (await engine.execute(spec))["hits"]
    assert hits[0]["product_id"] == dryer.product_id and hits[0]["evidence"]["type_match"] == "context"
    assert not (await engine.execute(replace(spec, price_max_major=.01)))["hits"]


@pytest.mark.parametrize("text, expected", [
    ("water bottle to carry in my backpack", "水壶"),
    ("把充电器装进行李箱", "充电器"),
    ("butelka na wodę do plecaka", "水壶"),
    ("vorrei una borraccia nello zaino", "水壶"),
    ("backpack and water bottle", None),
    ("accessories for a water bottle in my backpack", None),
    ("not a water bottle in my backpack", None),
    ("a mystery gadget in my backpack", None),
    ("a backpack for carrying bottles", "背包"),
])
def test_storage_location_is_not_the_requested_product(text, expected):
    intent = query_intent(text)
    assert intent.kind == expected
    if expected == "水壶":
        assert intent.contextual and not intent.named_kind


@pytest.mark.parametrize("hybrid", [False, True])
async def test_catalog_profile_retrieves_across_languages_without_hard_filter(hybrid):
    # 与用品词表无关的合成用途，只有目录描述提供跨语联系。
    clue = _product(7310, kind="台灯", title="Luma", description="prismatic nocturnal focus")
    sold = replace(clue, skus=[replace(clue.skus[0], stock=0)])
    available = _product(7311, kind="台灯", title="Lumi", description="明亮")
    distractor = _product(7312, kind="背包", description="prismatic")
    engine, _ = _search([distractor, sold, available], hybrid_enabled=hybrid)
    spec = ProductSearchSpec(normalized_query="nocturnal prismatic")
    result = await engine.execute(spec)
    assert result["hits"][0]["product_id"] == available.product_id
    assert result["hits"][0]["evidence"]["catalog_profile"] == "matched"
    assert result["hits"][0]["evidence"]["basis"] == "candidate"
    assert not (await engine.execute(replace(spec, price_max_major=.01)))["hits"]
    for text in ("no nocturnal prismatic", "nocturnal prismatic mouse pad", "P7311"):
        result = await engine.execute(ProductSearchSpec(normalized_query=text))
        assert not result.get("retrieval_diagnostics", {}).get("catalog_profile")


def test_profiles_are_snapshot_bound_and_do_not_add_votes():
    from app.infrastructure.retrieval.catalog_profiles import CatalogProfiles
    one = _product(7301, title="Alpha", kind="台灯", description="prismatic nocturnal")
    two = _product(7302, title="Beta", kind="背包", description="prismatic nocturnal")
    assert CatalogProfiles([one]*10+[two]).match("nocturnal prismatic").kind is None
    assert CatalogProfiles([two]).match("nocturnal prismatic").kind == "背包"
    split = [replace(one, description=w) for w in ["prismatic","nocturnal"]]
    assert not CatalogProfiles(split).match("prismatic nocturnal").kind
    assert not CatalogProfiles([one]).match("prismatic prismatic").kind


async def test_profile_failure_falls_back_and_threshold_stays_bound(monkeypatch):
    one = _product(7301, title="Alpha", kind="台灯", description="prismatic nocturnal")
    engine, _ = _search([one])
    spec = ProductSearchSpec(normalized_query="prismatic nocturnal")
    def unavailable(text):
        raise RuntimeError("offline failure")
    monkeypatch.setattr(engine._product_repo.catalog_profiles, "match", unavailable)
    result = await engine.execute(spec)
    assert result["hits"] and result["retrieval_diagnostics"]["catalog_profile"] == "unavailable"
    calibrated, _ = _search([one], min_relevance_score=100, relevance_score_kind="keyword")
    assert not (await calibrated.execute(spec))["hits"]


def test_profile_context_alone_must_not_override_the_requested_item():
    from app.infrastructure.retrieval.catalog_profiles import CatalogProfiles
    p = _product(7331, kind="背包", title="Luma", description="alpine expedition")
    index = CatalogProfiles([p])
    assert index.match("alpine expedition").kind == "背包"
    weak = index.match("record wildlife sounds alpine expedition")
    assert weak.kind is None and weak.status == "insufficient"
    assert index.match("alpine expedition").kind == "背包"
