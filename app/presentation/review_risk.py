"""评价异常只隐藏风险卡，不影响报价。"""
import os
from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import FastAPI, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from app.application.usecases.review_risk import summarize_reviews
from app.domain.catalog.ports.review_risk import ReviewScope
from app.domain.catalog.product_attributes import APPAREL
from app.infrastructure.supply.simulated_reviews import SPECS, SimulatedReviews
from app.presentation.identity import require_buyer


class ReviewQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1, str_max_length=128, strict=True)
    product_id: str
    product_version: str
    sku_id: str


def register_review_risk_routes(api: FastAPI, repository: Callable) -> None:
    @api.post("/commerce/catalog/review-risk")
    async def review_risk(request: Request, response: Response, body: ReviewQuery,
                          buyer_id: str = Query(min_length=1)) -> dict:
        await require_buyer(request, buyer_id)
        response.headers["Cache-Control"] = "no-store"
        hidden = {"summary": None}
        if os.getenv("GLOBEX_REVIEW_RISK") != "1":
            return hidden
        try:
            scope = ReviewScope(**body.model_dump())
            if scope not in SPECS:
                return hidden
            product = await repository().find_by_id(body.product_id)
            if (not product or product.mapping_conflict or product.product_id != body.product_id
                    or product.source_platform != "demo" or product.data_provenance != "synthetic"
                    or product.updated_at or product.model_spec != body.product_version
                    or [s.spec for s in product.skus if s.sku_id == body.sku_id] != [SPECS[scope]]
                    or product.effective_product_type not in APPAREL):
                return hidden
            return {"summary": await summarize_reviews(SimulatedReviews(), scope, datetime.now(timezone.utc))}
        except (ValueError, TypeError, OSError, RuntimeError):
            return hidden
