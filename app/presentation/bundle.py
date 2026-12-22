"""采购清单按购物会话归属隔离。保存只涉及用户输入，不信任客户端金额。"""
import asyncio
import json
import os
import sqlite3
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.application.usecases.bundle import Bundle, solve_bundle
from app.application.usecases.bundle_preferences import infer_preferences
from app.domain.session.ports.session_store import SessionNotFound
from app.infrastructure.bundle_store import BundleStore
from app.infrastructure.buyer_favorites import BuyerFavoriteStore
from app.presentation.identity import require_buyer, require_session


def _restore(raw: str) -> Bundle:
    """仅对服务端旧记录兼容首项锁定。旧手填分不参与计算，不在读取时改写数据库。"""
    plan = json.loads(raw)
    for item in plan["items"]:
        locked = item.pop("locked", False)
        for index, candidate in enumerate(item["candidates"]):
            candidate.pop("preference", None)
            if locked and index == 0:
                candidate["action"] = "keep"
    return Bundle.model_validate(plan)


def _favorites(plans: BundleStore, buyer: str) -> set[str]:
    path = plans.path.with_name("buyer_favorites.db")
    try:
        return BuyerFavoriteStore(path).product_ids(buyer) if path.exists() else set()
    except (OSError, sqlite3.Error):
        # 收藏是辅助信号，不阻止清单重新报价。
        return set()


class SavePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=0, lt=2**53)
    plan: Bundle


def register_bundle_routes(api: FastAPI, repository: Callable, store: Callable[[], BundleStore]):
    async def authorize(request, response, buyer_id, task_id, *, create=False):
        buyer = await require_buyer(request, buyer_id)
        response.headers["Cache-Control"] = "no-store"
        if os.getenv("GLOBEX_BUNDLE_PLANNER") != "1":
            raise HTTPException(404, "组合清单未启用")
        try:
            await require_session(request, buyer, task_id, create=create)
        except HTTPException as exc:
            # 新会话打开页面不会创建归属，也不会读取同名历史记录。
            if not create and isinstance(exc.__cause__, SessionNotFound):
                return None
            raise
        return buyer

    async def calculate(plan, buyer):
        repo = repository()
        ids = {c.product_id for item in plan.items for c in item.candidates}
        favorites = await asyncio.to_thread(_favorites, store(), buyer) if ids else set()
        ids.update(favorites)
        products = {p.product_id: p for p in await repo.find_by_ids(sorted(ids)) if p.product_id in ids}
        signals = infer_preferences(plan, products, favorites)
        return await asyncio.to_thread(solve_bundle, plan, products, signals=signals)

    async def snapshot(buyer, task):
        revision, raw = await asyncio.to_thread(store().load, buyer, task) if buyer else (0, None)
        plan = _restore(raw) if raw else None
        return dict(revision=revision, plan=plan, result=await calculate(plan, buyer) if plan else None)

    @api.get("/commerce/catalog/bundle")
    async def read(request: Request, response: Response, buyer_id: str = Query(min_length=1),
                   task_id: str = Query(min_length=1, max_length=128)):
        buyer = await authorize(request, response, buyer_id, task_id)
        return await snapshot(buyer, task_id)

    @api.put("/commerce/catalog/bundle")
    async def update(request: Request, response: Response, body: SavePlan,
                     buyer_id: str = Query(min_length=1), task_id: str = Query(min_length=1, max_length=128)):
        buyer = await authorize(request, response, buyer_id, task_id, create=True)
        result = await calculate(body.plan, buyer)
        saved = await asyncio.to_thread(store().save, buyer, task_id, body.revision, body.plan.model_dump_json())
        if not saved:
            response.status_code = 409
            return await snapshot(buyer, task_id)
        return dict(revision=body.revision + 1, plan=body.plan, result=result)

