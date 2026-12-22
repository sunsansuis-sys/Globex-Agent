"""只读评价端口。输入是预标注标签，不接收买家身份、正文或外链。"""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class ReviewScope:
    product_id: str
    product_version: str
    sku_id: str


@dataclass(frozen=True)
class Observation:
    scope: ReviewScope
    ref: str
    duplicate_group: str
    observed_at: datetime
    labels: tuple[str, ...]
    relevant: bool = True
    withdrawn: bool = False


@dataclass(frozen=True)
class ReviewBatch:
    allow_summary: bool
    retain_until: datetime
    rows: tuple[Observation, ...]


class ReviewReader(Protocol):
    async def read(self, scope: ReviewScope, now: datetime) -> ReviewBatch: ...
