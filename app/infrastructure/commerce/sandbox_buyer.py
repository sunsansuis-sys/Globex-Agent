"""只连接本次演练的买家库。使用正式意向确认服务，绝不导入真实买家或地址。"""
from contextlib import asynccontextmanager

from app.application.usecases.confirmation_service import ConfirmationService
from app.application.usecases.order_usecases import OrderItemInput
from app.domain.catalog.money import Money
from app.domain.catalog.product import Product
from app.domain.catalog.sku import Sku
from app.domain.order.address import Address
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.persistence.sql.repositories import create_engine
from app.infrastructure.persistence.sql.trade_store import SqlTradeStore

BUYER = "sandbox-buyer"
SESSION = "sandbox-session"


@asynccontextmanager
async def buyer_service(path, prices, opening):
    products = [Product(product_id=sku, title=sku, brand="Globex", category="演练", origin_country="CN",
                        description="合成供给", ships_to=["CN"],
                        skus=[Sku(sku, "标准", Money.of(price, "CNY"), opening[sku])])
                for sku, price in prices.items()]
    engine = create_engine(f"sqlite+aiosqlite:///{path}")
    try:
        store = SqlTradeStore(engine)
        await store.initialize_inventory(products)
        yield ConfirmationService(InMemoryProductRepository(products), store), store
    finally:
        await engine.dispose()


async def confirm_intent(service, approval, prices):
    response = await service.prepare_order(
        BUYER, SESSION, [OrderItemInput(sku, sku, 1) for sku in prices],
        Address("模拟买家", "CN", "", "演练市", "模拟地址", "", ""), request_id=approval)
    card = response["confirmation"]
    if card["payload"]["total_amount_minor"] != sum(prices.values()):
        raise ValueError("两端报价不一致")
    result = await service.resolve(card["confirmation_id"], BUYER, SESSION, card["snapshot_hash"], True)
    return result["order"]["order_id"]


async def reverse_intent(service, store, order_id):
    order = await store.get_order(order_id, buyer_id=BUYER)
    if order["status"] == "CANCELLED":
        return
    response = await service.prepare_cancel(BUYER, SESSION, order_id, "模拟退款回补")
    card = response["confirmation"]
    await service.resolve(card["confirmation_id"], BUYER, SESSION, card["snapshot_hash"], True)
