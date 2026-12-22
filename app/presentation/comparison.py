"""只读比较，授权后按统一条件重新核价。"""
import asyncio
import os
from collections.abc import Callable

import httpx
from fastapi import FastAPI, Query, Request, Response

from app.application.usecases.comparison import Comparison, decide, catalog_quote
from app.application.usecases.read_supply import read_quotes
from app.domain.catalog.ports.read_supply import SupplyFailure, SupplyVerify
from app.infrastructure.supply.read_only import configured_supply
from app.presentation.identity import require_buyer


async def _load(repo, mode, query):
    product = await repo.find_by_id(query.product_id)
    if not product or product.product_id != query.product_id or not product.find_sku(query.sku_id):
        return None, {}, "商品或规格不存在"
    try:
        if mode == "off":
            return product, catalog_quote(product, query), ""
        bindings, port = await configured_supply(mode, product, query)
        quotes = await read_quotes(product, query, bindings, port)
        return product, quotes[0], ""
    except SupplyFailure as exc:
        return product, {}, {
            "unsupported": "不支持该地区或币种",
            "unmapped": "商品与规格映射待核实",
            "timeout": "报价超时，请重试",
            "rate_limited": "报价限流，请稍后重试",
        }.get(exc.status, "报价或条件待核实")
    except (OSError, ValueError, KeyError, httpx.InvalidURL):
        return product, {}, "报价或条件待核实"


def register_comparison_routes(api: FastAPI, repository: Callable) -> None:
    @api.post("/commerce/catalog/compare")
    async def compare(request: Request, response: Response, body: Comparison,
                      buyer_id: str = Query(min_length=1)) -> dict:
        await require_buyer(request, buyer_id)
        response.headers["Cache-Control"] = "no-store"
        if os.getenv("GLOBEX_COMPARISON_DECISION") != "1":
            return {"status": "disabled"}
        mode = os.getenv("GLOBEX_SUPPLY_READ_MODE", "off")
        terms = body.model_dump(include={"ship_to", "currency", "quantity"})
        queries = [SupplyVerify(**terms, **item.model_dump()) for item in body.items]
        loaded = await asyncio.gather(*(_load(repository(), mode, query) for query in queries))
        return decide(body, loaded)
