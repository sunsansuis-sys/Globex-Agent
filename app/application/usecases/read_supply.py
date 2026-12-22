"""详情、比较及清单共用。逐次重核，不缓存外部报价。"""
from datetime import datetime, timezone
from hashlib import sha256

from app.domain.catalog.ports.read_supply import (
    Conditions, Listing, Offer, ReadSupply, SupplyFailure, SupplySearch, SupplyVerify,
)
from app.domain.catalog.product import Product


def _key(item: Listing) -> tuple[str, ...]:
    return item.platform, item.merchant, item.external_product_id, item.external_sku_id


def _project(row: Offer, source: str, product_id: str, sku_id: str, now: datetime) -> dict:
    if row.quoted_at > now or row.expires_at <= row.quoted_at:
        raise SupplyFailure("invalid")
    known = row.unit_minor * row.quantity + (row.shipping_minor or 0) + (row.tax_minor or 0)
    complete = None not in (row.shipping_minor, row.tax_minor, row.stock, row.deliverable)
    if row.expires_at <= now:
        state = "expired"
    elif source != "merchant":
        state = "unverified"
    else:
        state = "verified" if complete else "partial"
    purchasable = row.deliverable and row.stock is not None and row.stock >= row.quantity
    return {
        **row.model_dump(exclude={"model_spec", "evidence_ref"}), "product_id": product_id, "sku_id": sku_id,
        # 保留可复核索引，不透传上游自由文本或疑似凭据。
        "evidence_ref": "sha256:" + sha256(row.evidence_ref.encode()).hexdigest(),
        "source": source, "verification": state, "known_minor": known,
        "total_minor": known if state == "verified" and purchasable else None,
    }


async def read_quotes(product: Product, query: SupplySearch, bindings: dict[str, Listing],
                      gateway: ReadSupply) -> list[dict]:
    if product.mapping_conflict or product.product_id != query.product_id or not bindings:
        raise SupplyFailure("unmapped")
    for sku_id, item in bindings.items():
        sku = product.find_sku(sku_id)
        if not sku or sku.spec != item.spec or product.model_spec != item.model_spec:
            raise SupplyFailure("unmapped")
    terms = Conditions(**query.model_dump(include=set(Conditions.model_fields)))
    if isinstance(query, SupplyVerify):
        if query.sku_id not in bindings:
            raise SupplyFailure("unmapped")
        bindings = {query.sku_id: bindings[query.sku_id]}
        rows = [await gateway.verify(bindings[query.sku_id], terms)]
    else:
        rows = await gateway.search(list(bindings.values()), terms)

    # 允许乱序，遗漏、重复、错码、错市场或规格变化均整批拒绝。
    if len(rows) != len(bindings):
        raise SupplyFailure("invalid")
    expected = {_key(item): (sku_id, item) for sku_id, item in bindings.items()}
    now = datetime.now(timezone.utc)
    result = []
    for row in rows:
        match = expected.pop(_key(row), None)
        if not match or row.model_dump(include=set(Listing.model_fields)) != match[1].model_dump():
            raise SupplyFailure("invalid")
        if row.model_dump(include=set(Conditions.model_fields)) != terms.model_dump():
            raise SupplyFailure("invalid")
        result.append(_project(row, gateway.source, product.product_id, match[0], now))
    return result
