"""仅在本批候选中规划采购，不预留库存。目录报价与商家整单报价分开。"""
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from itertools import product
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from app.domain.catalog.exchange_rate import ExchangeRateTable
from app.domain.catalog.money import SUPPORTED_CURRENCIES
from app.domain.catalog.product import Product
from app.domain.catalog.sku_quote import estimate
from app.domain.shipping.tariff_schedule import TariffSchedule

Label = Annotated[str, Field(min_length=1, max_length=64)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class BundleCandidate(_Input):
    product_id: str = Field(pattern="^P[0-9]{4,}$", max_length=64)
    sku_id: str = Field(min_length=1, max_length=128)
    action: Literal["neutral", "prefer", "keep", "exclude"] = "neutral"


class BundleItem(_Input):
    item_id: Label
    purpose: Label
    quantity: StrictInt = Field(ge=1, le=10000)
    required: StrictBool = True
    owned: StrictBool = False
    candidates: list[BundleCandidate] = Field(min_length=1, max_length=5)

    @field_validator("candidates")
    @classmethod
    def distinct_candidates(cls, values):
        if len({(x.product_id, x.sku_id) for x in values}) != len(values):
            raise ValueError("同一分项不能重复添加同款规格")
        if sum(x.action == "keep" for x in values) > 1:
            raise ValueError("同一分项最多保留一个规格")
        return values


class Bundle(_Input):
    ship_to: str = Field(pattern="^[A-Z]{2}$")
    currency: str
    budget_minor: StrictInt = Field(ge=0, le=100_000_000_000)
    items: list[BundleItem] = Field(max_length=5)

    @model_validator(mode="after")
    def validate_plan(self):
        if self.currency not in SUPPORTED_CURRENCIES:
            raise ValueError("不支持该币种")
        if len({x.item_id for x in self.items}) != len(self.items):
            raise ValueError("分项 ID 必须唯一")
        return self


def _offer(body, item, candidate, products, schedule):
    entry = products.get(candidate.product_id)
    sku = entry.find_sku(candidate.sku_id) if entry else None
    row = dict(item_id=item.item_id, quantity=item.quantity, **candidate.model_dump(),
               title="", spec="", quote_id=None, subtotal_minor=None,
               shipping_minor=None, tax_minor=None, error="")
    if not sku or entry.product_id != candidate.product_id:
        return dict(row, error="unavailable")
    row.update(title=entry.title, spec=sku.spec)
    if entry.mapping_conflict:
        return dict(row, error="mapping_conflict")
    if not sku.has_stock(item.quantity):
        return dict(row, error="out_of_stock")
    if body.ship_to not in entry.ships_to:
        return dict(row, error="undeliverable")
    quote = estimate(schedule, entry, sku, quantity=item.quantity, ship_to=body.ship_to,
                     target_currency=body.currency, price_scope="landed")
    row["quote_id"] = quote["quote_id"]
    for key, name in (("subtotal", "subtotal"), ("shipping", "freight"), ("tax", "tariff")):
        if name + "_major" in quote:
            row[key + "_minor"] = round(quote[name + "_major"] * 100)
    return row


Rows = tuple[dict, ...]
# 只查询预先取得的商家报价，禁止在枚举内发网络请求。返回目标币种的运费和税费（分）。
FeeLookup = Callable[[str, Rows, str, str], tuple[int, int] | None]


def _fees(body, rows, merchants, lookup):
    if not rows:
        return 0, 0
    if not lookup or not merchants:
        return None
    groups = defaultdict(list)
    for row in rows:
        merchant = merchants.get((row["product_id"], row["sku_id"]))
        if not merchant:
            return None
        groups[merchant].append(row)
    shipping = tax = 0
    for merchant, lines in groups.items():
        pair = lookup(merchant, tuple(lines), body.ship_to, body.currency)
        if not pair or len(pair) != 2 or any(type(v) is not int or v < 0 for v in pair):
            return None
        shipping += pair[0]
        tax += pair[1]
    return shipping, tax


def _price(body, rows, merchants, lookup):
    subtotal = sum(x["subtotal_minor"] for x in rows)
    fees = _fees(body, rows, merchants, lookup)
    if fees is not None:
        shipping, tax = fees
        total = subtotal + shipping + tax
        return dict(status="within_budget" if total <= body.budget_minor else "over_budget",
                    subtotal_minor=subtotal, shipping_minor=shipping, tax_minor=tax,
                    total_minor=total, remaining_minor=body.budget_minor - total,
                    estimated_total_minor=None)
    estimate_total = None
    if all(x["shipping_minor"] is not None and x["tax_minor"] is not None for x in rows):
        estimate_total = subtotal + sum(x["shipping_minor"] + x["tax_minor"] for x in rows)
    return dict(status="estimated" if estimate_total is not None else "unknown",
                subtotal_minor=subtotal, shipping_minor=None, tax_minor=None,
                total_minor=None, remaining_minor=None, estimated_total_minor=estimate_total)


def _rank(body, rows, price):
    # 确认达标优先，其次估算达标。未达标时优先降低超支，不能据估算判定无解。
    exact = price["total_minor"]
    cost = exact if exact is not None else price["estimated_total_minor"]
    preference = sum(x["preference"] for x in rows)
    if not rows:
        # 全可选清单不能仅因空方案金额确定，就丢弃估算可负担的商品。
        return (2, 0, 0, 0)
    if cost is None:
        subtotal = price["subtotal_minor"]
        if subtotal <= body.budget_minor:
            return (2, -len(rows), -preference, subtotal)
        return (3, subtotal, -len(rows), -preference)
    if cost > body.budget_minor:
        return (3, cost, -len(rows), -preference)
    return (int(exact is None), -len(rows), -preference, cost)


def _annotate(batch, signals):
    # 只比较本分项可买且未排除的商品小计，整单运税仍由组合核价决定。
    costs = {r["subtotal_minor"] for r in batch if not r["error"] and r["action"] != "exclude"}
    for row in batch:
        action = row["action"]
        if action == "exclude":
            row.update(preference=0, reasons=["exclude"])
            continue
        key = row["item_id"], row["product_id"], row["sku_id"]
        score, codes = signals.get(key, (0, []))
        reasons = [] if action == "neutral" else [action]
        reasons.extend(codes)
        if not reasons:
            reasons.append("fallback")
        if len(costs) > 1 and row["subtotal_minor"] == min(costs):
            reasons.append("lower_cost")
        score = max(0, min(40, score))
        row.update(preference=100 if action == "keep" else score + (60 if action == "prefer" else 0),
                   reasons=reasons)


def solve_bundle(body: Bundle, products: Mapping[str, Product], *,
                 signals: Mapping[tuple[str, str, str], tuple[int, list[str]]] | None = None,
                 merchants: Mapping[tuple[str, str], str] | None = None,
                 fee_lookup: FeeLookup | None = None,
                 compatible: Callable[[Rows], bool] | None = None) -> dict:
    """已拥有不采购，其余分项强制保留 keep。相同 SKU 的数量跨分项累加。"""
    schedule = TariffSchedule(ExchangeRateTable())
    offers, choices, conflicts = [], [], []
    stocks = {}
    for item in body.items:
        batch = [_offer(body, item, x, products, schedule) for x in item.candidates]
        _annotate(batch, signals or {})
        offers.extend(batch)
        if item.owned:
            continue
        valid = []
        kept = [row for row in batch if row["action"] == "keep"]
        for row in kept or batch:
            if not row["error"] and row["action"] != "exclude":
                pid, sid = row["product_id"], row["sku_id"]
                stocks[pid, sid] = products[pid].find_sku(sid).stock
                valid.append(row)
        if not item.required and not kept:
            valid.append(None)
        if not valid:
            conflicts.append(item.item_id)
        choices.append(valid)

    best = best_rank = None
    for combination in product(*choices):
        rows = tuple(row for row in combination if row is not None)
        demand = Counter()
        for row in rows:
            demand[row["product_id"], row["sku_id"]] += row["quantity"]
        if any(count > stocks[key] for key, count in demand.items()):
            continue
        if compatible and not compatible(rows):
            continue
        price = _price(body, rows, merchants, fee_lookup)
        rank = _rank(body, rows, price)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = dict(rows=list(rows), conflicts=[], **price)
    if best is None:
        best = dict(status="conflict", rows=[], subtotal_minor=None, shipping_minor=None,
                    tax_minor=None, total_minor=None, remaining_minor=None, estimated_total_minor=None,
                    conflicts=conflicts or [i.item_id for i in body.items if not i.owned])
    for row in best["rows"]:
        row["reasons"].append("selected")
    return dict(currency=body.currency, offers=offers, **best)
