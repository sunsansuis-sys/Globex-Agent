from types import SimpleNamespace

import pytest

from scripts.eval.shopping_holdout import assess, fixtures, summary, measure, InMemoryProductRepository


def test_v4_unique_cases_and_balance():
    rows = fixtures()
    assert len(rows) == 250
    assert len({k for _, _, k, _ in rows if k}) == 40
    assert sum(k is None for _, _, k, _ in rows) == 50


def test_category_purity_and_abstention():
    products = {"a": SimpleNamespace(effective_product_type="台灯"),
                "b": SimpleNamespace(effective_product_type="外套")}
    mixed = dict(hits=[dict(product_id=i) for i in products])
    assert assess(mixed, products, "台灯")["wrong"]
    assert assess(mixed, products, None)["wrong"]
    assert assess({"hits": []}, products, None)["passed"]
    assert assess({"hits": []}, products, "台灯")["missed"]


def test_followup_is_not_first_turn_success():
    row = dict(family=1, expected="台灯", **assess({"hits": []}, {}, "台灯"))
    row["next"] = {"passed": True}
    score = summary([row])
    assert score["recovered"] == 1 and score["passed"] == score["complete_families"] == 0


@pytest.mark.asyncio
async def test_real_offline_route():
    repo = InMemoryProductRepository()
    products = {p.product_id: p for p in await repo.list_all()}
    data = await measure(repo, [(1, "zh", "台灯", "台灯"), (2, "zh", None, "商品编号 P99999988")], products)
    assert data["total"]["passed"] == 2
