"""同一规格的一次目录估价。小计用原币种乘数量再换汇，避免逐件换算累积误差。"""
import hashlib
import json
import math

from app.domain.catalog.money import SUPPORTED_CURRENCIES
from app.domain.shipping.tariff_schedule import TariffSchedule

SCOPES = {"unit": "unit_major", "subtotal": "subtotal_major", "landed": "landed_total_major"}


def validate_terms(quantity, price_scope, target_currency, price_max_major):
    if type(quantity) is not int or not 1 <= quantity <= 10000:
        raise ValueError("quantity 必须是 1 至 10000 的整数")
    if not isinstance(price_scope, str) or price_scope not in SCOPES:
        raise ValueError("请确认预算按单价、商品合计还是含运税到手价计算")
    if target_currency not in SUPPORTED_CURRENCIES:
        raise ValueError("不支持该报价币种")
    if price_max_major is not None and (
        type(price_max_major) not in (float, int) or not math.isfinite(price_max_major) or price_max_major < 0
    ):
        raise ValueError("price_max_major 必须是有限的非负金额")


def estimate(schedule: TariffSchedule, product, sku, *, quantity, ship_to, target_currency,
             price_scope="unit", price_max_major=None):
    """缺少有效运税规则时不提供到手价，也不判定满足到手预算。"""
    validate_terms(quantity, price_scope, target_currency, price_max_major)
    if ship_to and ship_to not in product.ships_to:
        raise ValueError("该商品无法配送至所选地区")
    subtotal = sku.price.multiply(quantity)
    amounts = dict(
        unit_major=schedule.rates.convert(sku.price, target_currency).to_major_units(),
        subtotal_major=schedule.rates.convert(subtotal, target_currency).to_major_units(),
        currency=target_currency, ship_to=ship_to, quantity=quantity,
        price_scope=price_scope, price_max_major=float(price_max_major) if price_max_major is not None else None,
        sku_id=sku.sku_id, spec=sku.spec, product_id=product.product_id,
        canonical_product_id=product.identity,
        source_unit_minor=sku.price.amount_in_minor_units, source_currency=sku.price.currency,
        catalog_updated_at=product.updated_at,
    )
    if ship_to:
        try:
            amounts.update(schedule.quote(subtotal, product.category, ship_to, quantity, target_currency).to_dict())
        except ValueError as err:
            amounts["unavailable_reason"] = str(err)
    basis = amounts.get(SCOPES[price_scope])
    amounts["within_budget"] = None if price_max_major is None or basis is None else basis <= price_max_major
    # 不含时钟与即时库存，等价重试的标识稳定。可售数在读取、准备和提交时另行核对。
    encoded = json.dumps([product.title, amounts], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    amounts["quote_id"] = hashlib.sha256(encoded.encode()).hexdigest()
    return amounts
