"""按内部目录标识查询，只返回结构化证据，不向交易、模型或会话写入。"""
import os
from collections.abc import Callable

import httpx
from fastapi import FastAPI, Query, Request, Response

from app.application.usecases.read_supply import read_quotes
from app.domain.catalog.ports.read_supply import SupplyFailure, SupplySearch, SupplyVerify
from app.infrastructure.supply.read_only import configured_supply
from app.presentation.identity import require_buyer


def register_supply_routes(api: FastAPI, repository: Callable) -> None:
    async def run(request: Request, response: Response, buyer_id: str, body: SupplySearch):
        await require_buyer(request, buyer_id)
        response.headers["Cache-Control"] = "no-store"
        mode = os.getenv("GLOBEX_SUPPLY_READ_MODE", "off")
        if mode not in ("simulation", "http"):
            return "disabled", []
        product = await repository().find_by_id(body.product_id)
        if not product:
            return "unmapped", []
        try:
            bindings, port = await configured_supply(mode, product, body)
            return "ok", await read_quotes(product, body, bindings, port)
        except SupplyFailure as exc:
            return exc.status, []
        except (OSError, ValueError, KeyError, httpx.InvalidURL):
            return "invalid", []

    @api.post("/commerce/catalog/supply/search")
    async def search(request: Request, response: Response, body: SupplySearch,
                     buyer_id: str = Query(min_length=1)) -> dict:
        status, quotes = await run(request, response, buyer_id, body)
        return {"status": status, "quotes": quotes}

    @api.post("/commerce/catalog/supply/verify")
    async def verify(request: Request, response: Response, body: SupplyVerify,
                     buyer_id: str = Query(min_length=1)) -> dict:
        status, quotes = await run(request, response, buyer_id, body)
        return {"status": status, "quote": quotes[0] if quotes else None}
