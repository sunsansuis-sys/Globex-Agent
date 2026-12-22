"""同条件重报后再形成比较快照，所有差价按整数分计算。"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import combinations
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from app.domain.catalog.exchange_rate import ExchangeRateTable
from app.domain.catalog.facts import can_compare, clean, model_code, signature, variant_specification
from app.domain.catalog.ports.read_supply import Conditions
from app.domain.catalog.sku_quote import estimate
from app.domain.shipping.tariff_schedule import TariffSchedule

Label = Annotated[str, Field(min_length=1, max_length=64)]


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(pattern="^P[0-9]{4,}$", max_length=64)
    sku_id: str = Field(min_length=1, max_length=128)


class Comparison(Conditions):
    items: list[Candidate] = Field(min_length=2, max_length=3)
    same_model: StrictBool
    priority: Literal["price", "match"] = "price"
    conditions_version: str = Field(default="", max_length=128)
    preferences: list[Label] = Field(default_factory=list, max_length=10)
    size: Label | None = None
    color: Label | None = None
    required_material_tags: list[Label] = Field(default_factory=list, max_length=5)
    excluded_material_tags: list[Label] = Field(default_factory=list, max_length=5)
    budget_minor: StrictInt | None = Field(default=None, ge=0, le=100_000_000_000)
    price_scope: Literal["unit", "subtotal", "landed"] = "landed"

    @model_validator(mode="after")
    def distinct_products(self):
        if len({x.product_id for x in self.items}) != len(self.items):
            raise ValueError("请选不同商品")
        return self


def _version(*values):
    return sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def catalog_quote(product, query):
    sku = product.find_sku(query.sku_id)
    if query.ship_to not in product.ships_to:
        return dict(source="catalog", deliverable=False, stock=sku.stock)
    quote = estimate(TariffSchedule(ExchangeRateTable()), product, sku, quantity=query.quantity,
                     ship_to=query.ship_to, target_currency=query.currency, price_scope="landed")
    now = datetime.now(timezone.utc)
    return dict(source="catalog", stock=sku.stock, deliverable=True, evidence_ref=quote["quote_id"],
                quoted_at=now, expires_at=now + timedelta(minutes=1),
                **{key + "_minor": round(quote[field] * 100) if field in quote else None
                   for key, field in (("unit", "unit_major"), ("subtotal", "subtotal_major"),
                                      ("shipping", "freight_major"), ("tax", "tariff_major"),
                                      ("total", "landed_total_major"))})


def _row(body, item, product, quote, error, now):
    reasons = []
    row = dict(**item.model_dump(), source=quote.get("source", ""), total_minor=None,
               quoted_at=quote.get("quoted_at"), expires_at=quote.get("expires_at"),
               spec="", matched=[], reasons=reasons, fields={})
    if error:
        reasons.append(error)
        return row
    sku = product.find_sku(item.sku_id)
    row["spec"] = sku.spec
    if product.mapping_conflict or not variant_specification(sku):
        reasons.append("款式或规格待核实")
    parts = {clean(x) for x in re.split(r"[/,，、\s]+", sku.spec)}
    # 只归一化完整的服装尺码词，避免将 M 匹配到 MM、型号或其他尺码。
    def size_token(value):
        return re.sub(r"^(xxs|xs|s|m|l|xl|xxl)\s*[码碼]$", r"\1", clean(value))

    if body.size and size_token(body.size) not in {size_token(part) for part in parts}:
        reasons.append("尺码不符或未知")
    if body.color and clean(body.color) not in parts:
        reasons.append("颜色不符或未知")
    tags = set(product.material_tags)
    if ((not tags and body.excluded_material_tags) or tags.intersection(body.excluded_material_tags)
            or not tags.issuperset(body.required_material_tags)):
        reasons.append("材质不符或未知")
    fields = dict(brand=[product.brand], origin_country=[product.origin_country],
                  material_tags=product.material_tags, spec=[sku.spec], model_code=[model_code(product)],
                  product_type=[product.effective_product_type])
    for preference in dict.fromkeys(body.preferences):
        for field, values in fields.items():
            if clean(preference) in {clean(v) for v in values if v and clean(v)}:
                row["matched"].append(preference)
                row["fields"][preference] = field
                break
    if quote["source"] not in ("catalog", "merchant"):
        reasons.append("参考或模拟报价未核实")
    if quote.get("expires_at") and quote["expires_at"] <= now:
        reasons.append("报价已过期")
    if quote.get("deliverable") is not True:
        reasons.append("不可配送或配送待核实")
    if quote.get("stock") is None or quote["stock"] < body.quantity:
        reasons.append("库存不足或未知")
    if quote.get("shipping_minor") is None or quote.get("tax_minor") is None:
        reasons.append("运费或税费待核实")
    if not reasons:
        total = quote.get("total_minor")
        if total is None or total > 2**53 - 1 or not quote.get("expires_at"):
            reasons.append("到手价待核实")
        else:
            row["total_minor"] = total
            basis = {"unit": quote["unit_minor"], "landed": total,
                     "subtotal": quote.get("subtotal_minor", quote["unit_minor"] * body.quantity)}
            if body.budget_minor is not None and basis[body.price_scope] > body.budget_minor:
                reasons.append("超过预算")
    return row


def _delta(a, b):
    amount = b["total_minor"] - a["total_minor"]
    gains = [x for x in b["matched"] if x not in a["matched"]]
    losses = [x for x in a["matched"] if x not in b["matched"]]
    if not amount:
        advice = "总价相同，可按偏好选择。"
    elif gains:
        advice = "若新增匹配项值得这笔差价且能接受取舍，可选较贵款，否则选便宜款。"
    else:
        advice = "未核实额外偏好收益，优先选便宜款。"
    return dict(from_id=a["product_id"], to_id=b["product_id"], amount_minor=amount,
                gains=gains, losses=losses, advice=advice)


def _version_fields(product):
    spec = product.model_spec
    if not isinstance(spec, dict):
        return ()
    return tuple(clean(spec.get(key, "")) for key in ("version", "edition", "size", "style"))


def decide(body, loaded):
    now = datetime.now(timezone.utc)
    rows = [_row(body, item, *entry, now) for item, entry in zip(body.items, loaded, strict=True)]
    products = [p for p, _, _ in loaded if p]
    reasons = list(dict.fromkeys(reason for row in rows for reason in row["reasons"]))
    # 不允许通过更换比较入口绕过同款规格核对。
    for a, b in combinations(products, 2):
        if body.same_model or (a.identity and a.identity == b.identity):
            if not (a.identity == b.identity and can_compare(a) and can_compare(b)
                    and signature(a) == signature(b) and _version_fields(a) == _version_fields(b)):
                reasons.append("同款映射、型号或单位待核实")
            if len({clean(r["spec"]) for r in rows if r["product_id"] in (a.product_id, b.product_id)}) > 1:
                reasons.append("同款规格或版本不同")
        elif not a.effective_product_type or a.effective_product_type != b.effective_product_type:
            reasons.append("商品类型不同或未知")

    def rank(row):
        preferences = tuple(x not in row["matched"] for x in body.preferences)
        price = row["total_minor"]
        return (preferences, price) if body.priority == "match" else (price, preferences)

    winners, delta = [], []
    if not reasons:
        best = min(map(rank, rows))
        winners = [r["product_id"] for r in rows if rank(r) == best]
        delta = [_delta(a, b) for a, b in combinations(sorted(rows, key=lambda r: r["total_minor"]), 2)]
    offers = [_version(item.model_dump(), *(q.get(k) for k in (
        "source", "platform", "merchant", "external_product_id", "external_sku_id")))
        for item, (_, q, _) in zip(body.items, loaded, strict=True)]
    quotes = [_version(q) for _, q, _ in loaded]
    refs = [_version(signature(p), p.identity, p.updated_at, p.model_spec, q.get("evidence_ref"))
            if p else "" for p, q, _ in loaded]
    expires = min((q["expires_at"] for _, q, _ in loaded if q.get("expires_at")), default=None)
    conditions = _version(body.model_dump(exclude={"items"}))
    return dict(status="ok", rows=rows, comparable=not reasons, reasons=list(dict.fromkeys(reasons)),
                currency=body.currency, quantity=body.quantity, ship_to=body.ship_to,
                winner_ids=winners, delta=delta, offer_ids=offers, quote_versions=quotes,
                reason_refs=refs, expires_at=expires, conditions_version=conditions,
                decision_id=_version("comparison-v1", offers, conditions, quotes, refs, rows, reasons))
