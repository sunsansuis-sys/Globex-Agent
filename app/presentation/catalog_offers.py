"""只读同款查询，逐平台按当前可售规格计价。"""
from collections.abc import Callable

from fastapi import FastAPI, Query, Request
from pydantic import Field, StrictInt

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.presentation.confirmations import BudgetTerms, confirmation_error
from app.presentation.identity import require_buyer


class OfferRequest(BudgetTerms):
    product_id: str = Field(pattern="^P[0-9]{4,}$", max_length=64)
    quantity: StrictInt
    ship_to: str = Field(pattern="^[A-Z]{2}$")
    target_currency: str = Field(pattern="^[A-Z]{3}$")


def register_catalog_offer_routes(api: FastAPI, repository: Callable) -> None:
    @api.post("/commerce/catalog/offers")
    async def offers(request: Request, body: OfferRequest, buyer_id: str = Query(min_length=1)) -> dict:
        await require_buyer(request, buyer_id)
        try:
            spec = ProductSearchSpec(compare_platforms=True, **body.model_dump())
            return await CatalogSearchUseCase(repository()).execute(spec)
        except ValueError as err:
            raise confirmation_error(err) from err
