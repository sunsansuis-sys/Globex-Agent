"""供应链边界。试点由交易事务统一扣减和回补库存。"""
import asyncio
import os
from dataclasses import asdict

import httpx

from app.domain.catalog.ports.supply_gateway import SupplyChainGateway, SupplyQuoteResult
from app.infrastructure.resilience import CircuitBreakerRegistry


class LocalCatalogSupplyAdapter(SupplyChainGateway):
    def __init__(self, products, trade):
        self.products, self.trade = products, trade

    async def pull_products(self, cursor=None, limit=200):
        products = await self.products.list_all()
        start = int(cursor or 0)
        end = start + max(1, min(limit, 200))
        return products[start:end], str(end) if end < len(products) else None

    async def verify_quote_and_stock(self, items, ship_to, currency):
        stock = await self.trade.get_inventory([i.sku_id for i in items])
        prices = {}
        for item in items:
            product = await self.products.find_by_id(item.product_id)
            sku = product.find_sku(item.sku_id) if product else None
            if sku:
                prices[item.sku_id] = sku.price.amount_in_minor_units
        return SupplyQuoteResult(all(i.sku_id in prices and stock.get(i.sku_id, 0) >= i.quantity
                                     for i in items), prices, stock)

    async def reserve_inventory(self, reservation_id, items, ttl_seconds=900):
        raise NotImplementedError("本地锁库仅允许在订单事务内执行")

    async def release_inventory(self, reservation_id, reason):
        raise NotImplementedError("本地释放仅允许在取消事务内执行")


class ExternalErpSupplyAdapter(SupplyChainGateway):
    def __init__(self, decode_product=None):
        self.base = os.getenv("SUPPLY_API_BASE_URL", "").rstrip("/")
        self.key = os.getenv("SUPPLY_API_KEY")
        self.breaker = CircuitBreakerRegistry()
        self.decode = decode_product

    async def _request(self, path, payload, key=None):
        if not self.key or not self.base.startswith("https://") or not self.breaker.allow(path):
            raise ValueError("供应链接口未配置或暂不可用")
        headers = {"Authorization": "Bearer " + self.key}
        if key:
            headers["Idempotency-Key"] = key
        async with httpx.AsyncClient(timeout=5) as client:
            for attempt in range(3):
                try:
                    resp = await client.post(self.base + path, json=payload, headers=headers)
                    resp.raise_for_status()
                    result = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    if attempt == 2 or isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                        self.breaker.record_failure(path)
                        raise ValueError("供应链未确认请求") from None
                    await asyncio.sleep(.25 * (attempt + 1))
                else:
                    self.breaker.record_success(path)
                    return result

    async def pull_products(self, cursor=None, limit=200):
        if not self.decode:
            raise ValueError("尚未配置 ERP 商品字段映射")
        data = await self._request("/products", dict(cursor=cursor, limit=limit))
        return [self.decode(item) for item in data["items"]], data.get("cursor")

    async def verify_quote_and_stock(self, items, ship_to, currency):
        data = await self._request("/quote", dict(items=[asdict(i) for i in items], ship_to=ship_to, currency=currency))
        return SupplyQuoteResult(**data)

    async def reserve_inventory(self, reservation_id, items, ttl_seconds=900):
        return (await self._request("/reserve", dict(items=[asdict(i) for i in items], ttl_seconds=ttl_seconds),
                                    reservation_id))["reference"]

    async def release_inventory(self, reservation_id, reason):
        await self._request("/release", dict(reservation_id=reservation_id, reason=reason), reservation_id + "-release")


def supply_gateway(products, trade):
    provider = os.getenv("SUPPLY_PROVIDER", "local")
    if provider == "local":
        return LocalCatalogSupplyAdapter(products, trade)
    if provider == "external_http":
        return ExternalErpSupplyAdapter()
    raise ValueError("未知供应链通道")
