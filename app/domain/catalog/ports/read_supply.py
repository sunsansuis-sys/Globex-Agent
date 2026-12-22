"""只读供给合同。供应商只接收已审核的外部标识、规格与计价条件。"""
from typing import Annotated, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt

Identifier = Annotated[str, Field(pattern=r"^[\w.:-]{1,128}$")]
Amount = Annotated[StrictInt, Field(ge=0, le=100_000_000_000)]


class Conditions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    ship_to: str = Field(pattern="^[A-Z]{2}$")
    currency: str = Field(pattern="^[A-Z]{3}$")
    quantity: StrictInt = Field(ge=1, le=10000)


class SupplySearch(Conditions):
    product_id: str = Field(pattern="^P[0-9]{4,}$", max_length=64)


class SupplyVerify(SupplySearch):
    sku_id: str = Field(min_length=1, max_length=128)


class Listing(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    platform: Identifier
    merchant: Identifier
    external_product_id: Identifier
    external_sku_id: Identifier
    spec: str = Field(min_length=1, max_length=512)
    model_spec: str | dict[str, object] | None


class Offer(Listing, Conditions):
    # 与项目 Money 口径保持一致，含 JPY 均按 100 倍。
    minor_scale: Literal[100]
    unit_minor: Amount
    shipping_minor: Amount | None = None
    tax_minor: Amount | None = None
    stock: Amount | None = None
    deliverable: StrictBool | None = None
    quoted_at: AwareDatetime
    expires_at: AwareDatetime
    evidence_ref: Identifier


class SupplyFailure(Exception):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


class ReadSupply(Protocol):
    source: Literal["merchant", "reference", "simulation"]

    async def search(self, listings: list[Listing], terms: Conditions) -> list[Offer]: ...

    async def verify(self, listing: Listing, terms: Conditions) -> Offer: ...
