"""F5 组合核价与独立穷举对照。"""
from random import Random

import pytest
from pydantic import ValidationError

from app.application.usecases.bundle import Bundle, solve_bundle
from app.domain.catalog.money import Money
from app.domain.catalog.product import Product
from app.domain.catalog.sku import Sku


def pid(n):
    return f"P{n:04d}"


def catalog(prices, stock=5):
    return {pid(n): Product(pid(n), f"商品{n}", "品牌", "服饰", "CN", "",
                            ships_to=["CN", "CA"],
                            skus=[Sku(str(n), "M", Money.of(price, "CNY"), stock)])
            for n, price in enumerate(prices)}


def line(key, *ids, actions=None, **options):
    return dict(item_id=str(key), purpose="日用", quantity=1,
                candidates=[dict(product_id=pid(n), sku_id=str(n), action=(actions or {}).get(n, "neutral"))
                            for n in ids], **options)


def plan(items, budget=80000, ship_to="CN", currency="CNY"):
    return Bundle(items=items, budget_minor=budget, ship_to=ship_to, currency=currency)


def merchant_map(products):
    return {(k, p.primary_sku().sku_id): "store" for k, p in products.items()}


def test_replacement_and_requote():
    products = catalog([18000, 22000, 35000, 39000])
    items = [line("上衣", 0, 1, actions={0: "keep"}), line("裤子", 1), line("外套", 2)]

    def fees(merchant, rows, country, currency):
        assert (merchant, country, currency) == ("store", "CN", "CNY")
        return (4000 if len(rows) == 3 else 2000), 1000

    def price():
        return solve_bundle(plan(items), products, merchants=merchant_map(products), fee_lookup=fees)

    first = price()
    assert (first["status"], first["remaining_minor"]) == ("within_budget", 0)
    items[2] = line("外套", 3)
    second = price()
    assert second["rows"][0]["sku_id"] == "0"
    assert (second["status"], second["remaining_minor"]) == ("over_budget", -4000)
    items[1]["owned"] = True
    third = price()
    assert (third["total_minor"], third["remaining_minor"]) == (60000, 20000)
    assert products[pid(0)].primary_sku().stock == 5


def test_partial_merchant_coverage_and_unknown_freight():
    products = catalog([1000, 2000])
    items = [line("A", 0), line("B", 1)]
    merchants = merchant_map(products)
    merchants[pid(1), "1"] = "other"

    def quote(fee):
        return solve_bundle(plan(items), products, merchants=merchants,
                            fee_lookup=lambda m, *_: (100, 50) if m == "store" else fee)

    assert quote((20, 30))["total_minor"] == 3200
    for invalid in [None, (True, 0), (0, -1)]:
        result = quote(invalid)
        assert result["estimated_total_minor"] == 8000
        assert result["status"] == "estimated"
        assert result["remaining_minor"] is result["total_minor"] is None
    unknown = solve_bundle(plan(items, ship_to="CA"), products)
    assert unknown["status"] == "unknown"
    assert unknown["remaining_minor"] is unknown["estimated_total_minor"] is None


def test_optional_estimate_and_budget():
    products = catalog([1000, 2000])
    items = [line("a", 0, 1, required=False)]
    items[0]["candidates"][1]["action"] = "prefer"
    assert solve_bundle(plan(items, 4500), products)["rows"][0]["sku_id"] == "1"
    assert solve_bundle(plan(items, 3500), products)["rows"][0]["sku_id"] == "0"
    assert solve_bundle(plan(items, 3499), products)["rows"] == []


def test_shared_stock_keep_and_invalid_candidates():
    products = catalog([710, 1420], stock=1)
    items = [line("a", 0), line("b", 1, 0, actions={0: "keep"}, required=False)]
    assert solve_bundle(plan(items), products)["conflicts"] == ["a", "b"]
    items[1]["candidates"][1]["action"] = "prefer"
    result = solve_bundle(plan(items, currency="USD"), products)
    assert [x["sku_id"] for x in result["rows"]] == ["0", "1"]
    assert result["subtotal_minor"] == 300
    assert all(x["quote_id"] for x in result["rows"])
    products[pid(0)].skus[0].stock = 0
    locked = solve_bundle(plan([line("a", 0, 1, actions={0: "keep"})]), products)
    assert locked["status"] == "conflict" and locked["offers"][0]["error"] == "out_of_stock"
    items = [line("a", 3, 1)]
    items[0]["candidates"][1]["sku_id"] = "0"
    assert solve_bundle(plan(items), products)["conflicts"] == ["a"]
    assert solve_bundle(plan([line("a", 1)], ship_to="US"), products)["offers"][0]["error"] == "undeliverable"
    products[pid(1)].mapping_conflict = True
    assert solve_bundle(plan([line("a", 1)]), products)["offers"][0]["error"] == "mapping_conflict"
    assert solve_bundle(plan([]), {})["remaining_minor"] == 80000


def test_signals_actions_and_reasons():
    products = catalog([100, 200, 300, 400])
    signals = {("a", pid(0), "0"): (40, ["favorite"]),
               ("a", pid(2), "2"): (35, ["similar", "match"]),
               ("a", pid(3), "3"): (5, ["match"])}
    item = line("a", 0, 1, 2, 3, actions={0: "exclude", 3: "prefer"})
    result = solve_bundle(plan([item, line("b", 2)]), products, signals=signals)
    assert [(r["preference"], r["reasons"]) for r in result["offers"]] == [
        (0, ["exclude"]), (0, ["fallback", "lower_cost"]), (35, ["similar", "match"]),
        (65, ["prefer", "match", "selected"]), (0, ["fallback", "selected"])]
    assert result["rows"] == result["offers"][3:]
    item["candidates"][3]["action"] = "neutral"
    assert solve_bundle(plan([item]), products, signals=signals)["rows"][0]["sku_id"] == "2"
    item["candidates"][0]["action"] = "neutral"
    row = solve_bundle(plan([item]), products, signals=signals)["rows"][0]
    assert row["reasons"] == ["favorite", "lower_cost", "selected"]
    assert signals["a", pid(0), "0"] == (40, ["favorite"])


def test_keep_optional_and_exclude_all():
    products = catalog([100, 200])
    item = line("a", 0, 1, actions={1: "keep"}, required=False)
    row = solve_bundle(plan([item], budget=0), products)["rows"][0]
    assert (row["sku_id"], row["preference"], row["reasons"]) == ("1", 100, ["keep", "selected"])
    item["owned"] = True
    assert solve_bundle(plan([item]), products)["rows"] == []
    excluded = line("a", 0, actions={0: "exclude"})
    assert solve_bundle(plan([excluded]), products)["status"] == "conflict"
    excluded["required"] = False
    assert solve_bundle(plan([excluded]), products)["rows"] == []


@pytest.mark.parametrize("items", [
    [line("a", 1, locked=False)], [line("a", 1, actions={1: "unknown"})],
    [line("a", 1, 2, actions={1: "keep", 2: "keep"})],
    [dict(line("a", 1), candidates=[dict(product_id=pid(1), sku_id="1", preference=50)])],
    [line("a", 1, 1)], [line("a", 1), line("a", 2)], [line("a", *range(6))],
    [line(i, i) for i in range(6)], [line(" ", 1)], [line("a", 1, price=0)],
    [dict(line("a", 1), quantity=True)], [dict(line("a", 1), quantity=10001)],
])
def test_invalid_inputs(items):
    with pytest.raises(ValidationError):
        plan(items)


@pytest.mark.parametrize("seed", range(32))
def test_independent_exhaustive_reference(seed):
    rng = Random(seed)
    prices = [rng.randrange(1, 2000) for _ in range(6)]
    products = catalog(prices, stock=2)
    budget = rng.randrange(0, 8500)
    lines = [line(i, *rng.sample(range(6), 3), required=i != 2)
             for i in range(3)]
    signals = {}
    for item in lines:
        item["quantity"] = rng.randint(1, 2)
        for candidate in item["candidates"]:
            candidate["action"] = rng.choice(["neutral", "neutral", "prefer", "exclude"])
            signals[item["item_id"], candidate["product_id"], candidate["sku_id"]] = (rng.randrange(41), ["match"])
        if rng.random() < .3:
            rng.choice(item["candidates"])["action"] = "keep"
    # 独立递归，不使用生产报价、组合筛选或排序函数。0 和 5 互斥。
    alternatives = []

    def visit(index, ids, units, cost, score):
        if index == len(lines):
            if not {0, 5}.issubset(ids):
                alternatives.append((ids, cost + 120, score))
            return
        item = lines[index]
        mandatory = any(c["action"] == "keep" for c in item["candidates"])
        if not item["required"] and not mandatory:
            visit(index + 1, ids, units, cost, score)
        for candidate in item["candidates"]:
            action = candidate["action"]
            if action == "exclude" or (mandatory and action != "keep"):
                continue
            n = int(candidate["sku_id"])
            demand = units.copy()
            demand[n] += item["quantity"]
            if demand[n] <= 2:
                points = signals[str(index), pid(n), str(n)][0]
                if action == "keep":
                    points = 100
                elif action == "prefer":
                    points += 60
                visit(index + 1, ids + [n], demand, cost + prices[n] * item["quantity"],
                      score + points)

    visit(0, [], [0] * 6, 0, 0)
    result = solve_bundle(plan(lines, budget), products, signals=signals, merchants=merchant_map(products),
                          fee_lookup=lambda *_: (100, 20),
                          compatible=lambda rows: not {"0", "5"}.issubset(x["sku_id"] for x in rows))
    if not alternatives:
        assert result["status"] == "conflict"
        return
    feasible = [x for x in alternatives if x[1] <= budget]
    assert result["status"] == ("within_budget" if feasible else "over_budget")
    if feasible:
        expected = max(feasible, key=lambda x: (len(x[0]), x[2], -x[1]))
    else:
        expected = min(alternatives, key=lambda x: (x[1], -len(x[0]), -x[2]))
    assert result["total_minor"] == expected[1]
    assert [int(row["sku_id"]) for row in result["rows"]] == expected[0]
