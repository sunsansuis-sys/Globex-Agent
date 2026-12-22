"""模拟目录和授权 HTTPS 只读适配器。凭据与交易网关隔离。"""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.domain.catalog.exchange_rate import ExchangeRateTable
from app.domain.catalog.money import SUPPORTED_CURRENCIES
from app.domain.catalog.ports.read_supply import (
    Conditions, Listing, Offer, SupplyFailure, SupplySearch,
)
from app.domain.catalog.product import Product


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SupplyFailure("invalid")
    return result


def _checked_json(data: bytes) -> bytes:
    # JSON 重复键可能令映射审核工具和运行时读取不同价格或商品身份。
    try:
        json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except RecursionError as exc:
        raise SupplyFailure("invalid") from exc
    return data


class Simulation:
    source = "simulation"

    def __init__(self, product: Product):
        self.product = product

    async def search(self, listings: list[Listing], terms: Conditions) -> list[Offer]:
        return [await self.verify(item, terms) for item in listings]

    async def verify(self, listing: Listing, terms: Conditions) -> Offer:
        sku = self.product.find_sku(listing.external_sku_id.removeprefix("demo-"))
        now = datetime.now(timezone.utc)
        return Offer(
            **listing.model_dump(), **terms.model_dump(), minor_scale=100,
            unit_minor=ExchangeRateTable().convert(sku.price, terms.currency).amount_in_minor_units,
            deliverable=terms.ship_to in self.product.ships_to if self.product.ships_to else None,
            stock=sku.stock, quoted_at=now, expires_at=now + timedelta(minutes=1),
            evidence_ref="demo-" + sku.sku_id,
        )


class AuthorizedMap(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["reference", "merchant"]
    ship_to: str = Field(pattern="^[A-Z]{2}$")
    currency: str = Field(pattern="^[A-Z]{3}$")
    products: dict[str, dict[str, Listing]]


class HttpReadSupply:
    def __init__(self, url: str, token: str, source: Literal["reference", "merchant"]):
        parsed = httpx.URL(url)
        if (parsed.scheme != "https" or not parsed.host or parsed.userinfo or parsed.query
                or parsed.fragment or not token or not token.isascii() or not token.isprintable()):
            raise SupplyFailure("invalid")
        self._url = url.rstrip("/")
        self._token = token
        self.source = source

    async def _post(self, action: str, payload: dict) -> bytes:
        headers = {"Authorization": "Bearer " + self._token, "Accept-Encoding": "identity"}
        try:
            async with asyncio.timeout(5), httpx.AsyncClient(timeout=4, trust_env=False) as client:
                async with client.stream("POST", self._url + "/" + action, headers=headers, json=payload) as r:
                    if r.status_code == 429:
                        raise SupplyFailure("rate_limited")
                    r.raise_for_status()
                    if r.headers.get("Content-Encoding", "identity") != "identity":
                        raise SupplyFailure("invalid")
                    data = bytearray()
                    async for chunk in r.aiter_bytes():
                        if len(data) + len(chunk) > 512_000:
                            raise SupplyFailure("invalid")
                        data.extend(chunk)
                    return _checked_json(bytes(data))
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise SupplyFailure("timeout") from exc
        except httpx.HTTPError as exc:
            raise SupplyFailure("unavailable") from exc

    async def search(self, listings: list[Listing], terms: Conditions) -> list[Offer]:
        data = await self._post("search", {
            **terms.model_dump(), "listings": [item.model_dump() for item in listings],
        })
        return TypeAdapter(list[Offer]).validate_json(data, strict=True)

    async def verify(self, listing: Listing, terms: Conditions) -> Offer:
        data = await self._post("verify", {**terms.model_dump(), **listing.model_dump()})
        return Offer.model_validate_json(data, strict=True)


async def configured_supply(mode: str, product: Product, query: SupplySearch):
    if query.currency not in SUPPORTED_CURRENCIES:
        raise SupplyFailure("unsupported")
    if mode == "simulation":
        bindings = {
            sku.sku_id: Listing(
                platform="demo", merchant="demo", external_product_id="demo-" + product.product_id,
                external_sku_id="demo-" + sku.sku_id, spec=sku.spec, model_spec=product.model_spec,
            ) for sku in product.skus
        }
        return bindings, Simulation(product)
    if mode != "http":
        raise SupplyFailure("disabled")
    path = Path(os.environ["GLOBEX_SUPPLY_READ_MAP"])
    config = AuthorizedMap.model_validate_json(_checked_json(await asyncio.to_thread(path.read_bytes)))
    if (query.ship_to, query.currency) != (config.ship_to, config.currency):
        raise SupplyFailure("unsupported")
    seen = set()
    for group in config.products.values():
        for item in group.values():
            key = (item.platform, item.merchant, item.external_product_id, item.external_sku_id)
            if key in seen:
                raise SupplyFailure("invalid")
            seen.add(key)
    return config.products.get(product.product_id, {}), HttpReadSupply(
        os.environ["GLOBEX_SUPPLY_READ_URL"], os.environ["GLOBEX_SUPPLY_READ_TOKEN"], config.source,
    )
