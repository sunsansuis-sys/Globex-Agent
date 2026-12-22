from abc import ABC, abstractmethod
from dataclasses import dataclass
from app.domain.catalog.product import Product

@dataclass(frozen=True)
class SkuReservationItem:
    product_id: str
    sku_id: str
    quantity: int

@dataclass(frozen=True)
class SupplyQuoteResult:
    available: bool
    unit_prices_minor: dict[str, int]   # sku_id -> 最新权威单价（最小货币单位）
    stock_map: dict[str, int]           # sku_id -> 可售库存
    supplier_quote_ref: str | None = None

class SupplyChainGateway(ABC):
    """外部 ERP / 跨境供应链标准扩展端口"""

    @abstractmethod
    async def pull_products(self, cursor: str | None = None, limit: int = 200) -> tuple[list[Product], str | None]:
        """增量同步外部商品主数据、规格、发货国与材质标签"""

    @abstractmethod
    async def verify_quote_and_stock(self, items: list[SkuReservationItem], ship_to: str, currency: str) -> SupplyQuoteResult:
        """生成确认单前向供应链实时询价与查库存"""

    @abstractmethod
    async def reserve_inventory(self, reservation_id: str, items: list[SkuReservationItem], ttl_seconds: int = 900) -> str:
        """下单锁库，返回外部预占凭证号"""

    @abstractmethod
    async def release_inventory(self, reservation_id: str, reason: str) -> None:
        """超时未支付或取消订单时释放外部锁库"""
