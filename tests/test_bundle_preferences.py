"""验证近邻推荐能改变选择，且不会根据单个弱特征推断偏好。"""
from dataclasses import replace

from app.application.usecases.bundle import Bundle, solve_bundle
from app.application.usecases.bundle_preferences import infer_preferences
from app.infrastructure.persistence.seed_products import build_seed_products


def test_neighbors_match_without_leaking_snapshots_or_cross_category_brand():
    first, second, third = build_seed_products()[:3]
    reference = replace(second, brand=first.brand, category=first.category, product_type=first.product_type)
    products = {p.product_id: p for p in (first, reference, third)}
    plan = Bundle(ship_to="CN", currency="CNY", budget_minor=80000, items=[
        dict(item_id="a", purpose="日用", quantity=1,
             candidates=[dict(product_id=p.product_id, sku_id=p.skus[0].sku_id) for p in (first, third)])])
    key = ("a", first.product_id, first.skus[0].sku_id)
    assert solve_bundle(plan, products)["rows"][0]["product_id"] == third.product_id
    favorites = {reference.product_id, "P0000"}
    signals = infer_preferences(plan, products, favorites)
    score, reasons = signals[key]
    assert 0 < score <= 20 and reasons == ["similar"]
    assert solve_bundle(plan, products, signals=signals)["rows"][0]["product_id"] == first.product_id
    for unrelated in (replace(reference, mapping_conflict=True),
                      replace(reference, category="图书", title="外文原版", product_type="图书"),
                      replace(reference, brand="其他品牌", title="外文原版", product_type="图书")):
        products[reference.product_id] = unrelated
        assert infer_preferences(plan, products, favorites)[key] == (0, [])


def test_same_product_different_skus_do_not_inherit_exclusion_or_priority():
    first = build_seed_products()[0]
    plan = Bundle(ship_to="CN", currency="CNY", budget_minor=80000, items=[
        dict(item_id="a", purpose="沙漠黄", quantity=1,
             candidates=[dict(product_id=first.product_id, sku_id=s.sku_id) for s in first.skus])])
    item = plan.items[0]
    for action in ("exclude", "prefer", "keep"):
        item.candidates[0].action = action
        signals = infer_preferences(plan, {first.product_id: first}, {first.product_id})
        assert signals["a", first.product_id, first.skus[1].sku_id] == (40, ["favorite", "match"])
        if action == "exclude":
            assert ("a", first.product_id, first.skus[0].sku_id) not in signals

