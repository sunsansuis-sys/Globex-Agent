# -*- coding: utf-8 -*-
"""权威交易确认：工具准备快照，用户 HTTP 决议才可进入原子交易底座。"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable

from app.domain.catalog.ports.product_repository import ProductRepository
from app.domain.catalog.exchange_rate import ExchangeRateTable
from app.domain.catalog.sku_quote import estimate
from app.domain.catalog.ports.supply_gateway import SupplyChainGateway, SkuReservationItem
from app.domain.shipping.tariff_schedule import TariffSchedule
from app.domain.order.ports.trade_store import TradeStoreError
from app.domain.order.address import Address
from app.application.usecases.order_usecases import OrderItemInput

if TYPE_CHECKING:
    from app.domain.order.ports.trade_store import TradeStore
    from app.infrastructure.eventbus import TradeEventBus

logger = logging.getLogger(__name__)


def _required_text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}不能为空")
    return value


class ConfirmationService:
    def __init__(
        self, product_repo: ProductRepository, trade_store: TradeStore, bus: TradeEventBus | None = None,
        ttl_seconds: int = 300, *, supply: SupplyChainGateway | None = None, clock: Callable[[], datetime] | None = None,
    ) -> None:
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("确认有效期必须为正整数秒")
        from app.infrastructure.supply import supply_gateway
        self.supply = supply or supply_gateway(product_repo, trade_store)
        self.selection_journal = None
        self._product_repo = product_repo
        self._schedule = TariffSchedule(ExchangeRateTable())
        self._trade_store = trade_store
        self._bus = bus
        self._ttl = timedelta(seconds=ttl_seconds)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _identity(buyer_id: str, session_id: str) -> None:
        _required_text(buyer_id, "买家身份")
        _required_text(session_id, "会话标识")

    @staticmethod
    def _envelope(confirmation: dict) -> dict:
        result = {"confirmation_required": confirmation["status"] == "pending", "confirmation": confirmation}
        if confirmation.get("result") is not None:
            result["order"] = confirmation["result"]
        return result

    def _publish(self, session_id: str, event_type: str, confirmation: dict) -> None:
        if self._bus is None:
            return
        try:
            self._bus.publish(session_id, event_type, {"confirmation": confirmation})
        except Exception as err:  # noqa: BLE001
            # 记录已持久化；事件失败不能把已完成事务误报成失败，HTTP/刷新仍可恢复。
            logger.warning("确认事件投递失败（可从持久存储恢复）：%s", err)

    async def quote(self, product_id, sku_id, quantity, ship_to, target_currency,
                    price_scope="unit", price_max_major=None) -> dict:
        product = await self._product_repo.find_by_id(product_id)
        sku = product.find_sku(sku_id) if product else None
        if not sku:
            raise ValueError("未找到该商品规格")
        offer = await self.supply.verify_quote_and_stock(
            [SkuReservationItem(product_id, sku_id, quantity)], ship_to, sku.price.currency)
        stock = offer.stock_map
        if offer.unit_prices_minor.get(sku_id) != sku.price.amount_in_minor_units:
            raise ValueError("供应商价格已变化，请刷新报价")
        if not offer.available or stock.get(sku_id, 0) < quantity:
            raise TradeStoreError("INSUFFICIENT_STOCK", "所选规格库存不足，请调整数量")
        return estimate(self._schedule, product, sku, quantity=quantity, ship_to=ship_to,
                        target_currency=target_currency, price_scope=price_scope,
                        price_max_major=price_max_major)

    def _check_quote(self, product, sku, quantity, country, binding):
        if not sku or country not in product.ships_to:
            raise TradeStoreError("PRODUCT_CHANGED", "规格或配送范围已变化，请重新核价")
        current = estimate(self._schedule, product, sku, quantity=quantity, ship_to=country,
                           target_currency=binding["currency"], price_scope=binding["price_scope"],
                           price_max_major=binding["price_max_major"])
        if current["quote_id"] != binding["quote_id"]:
            raise TradeStoreError("QUOTE_CHANGED", "商品或报价条件已变化，请重新核价")
        if current["price_max_major"] is not None and current["within_budget"] is not True:
            raise TradeStoreError("BUDGET_UNVERIFIED", "已超预算或无法核验预算，请重新选择")
        return current

    async def _selection(self, buyer, session, lines, country, pricing):
        if self.selection_journal is None:
            return None
        current = await self.selection_journal.selection(session, buyer)
        if not current:
            return None
        from app.application.dialog_negotiation import policy
        version, task = current
        terms = task["terms"]
        if task.get("questions") or task.get("modelSuggestion") or task.get("pendingFeedback") or task.get("categoryChoices"):
            raise TradeStoreError("TASK_PENDING", "请先回到原任务确认选购条件")
        limit = terms.get("price_max_major")
        if limit is not None and (
            not pricing or pricing.get("price_max_major") is None or pricing["price_max_major"] > limit
            or pricing["price_scope"] != terms.get("price_scope", "unit")
            or pricing["currency"] != terms.get("target_currency", "CNY")
        ):
            raise TradeStoreError("TASK_BUDGET", "请按当前选购预算重新核价")
        feedback = policy(task, buyer)
        for line in lines:
            product = await self._product_repo.find_by_id(line["product_id"])
            if not product or (feedback and feedback.excludes(product)):
                raise TradeStoreError("TASK_EXCLUDED", "商品已排除，请重新选择")
            selected = dict(product_id=line["product_id"], sku_id=line["sku_id"], ship_to=country,
                            quantity=line["quantity"], product_type=product.effective_product_type)
            if (any(k in terms and terms[k] != v for k, v in selected.items())
                    or not set(terms.get("required_material_tags", ())).issubset(product.material_tags)
                    or set(terms.get("excluded_material_tags", ())).intersection(product.material_tags)
                    or (("quantity" in terms or "product_id" in terms) and len(lines) != 1)):
                raise TradeStoreError("TASK_CHANGED", "商品、数量或配送条件与任务不一致")
            constraints = task.get("feedback") or {}
            if constraints.get("capacity") or constraints.get("capacityFloor"):
                size = task.get("references", {}).get(product.product_id, {}).get("capacity")
                if not size or size != constraints.get("capacity", size) or size < constraints.get("capacityFloor", 0):
                    raise TradeStoreError("TASK_CAPACITY", "请重新核实容量")
        return version

    async def prepare_order(
        self, buyer_id: str, session_id: str, items: list[OrderItemInput], shipping_address: Address,
        *, request_id: str | None = None, pricing: dict | None = None,
    ) -> dict:
        self._identity(buyer_id, session_id)
        if not isinstance(items, list) or not items:
            raise ValueError("PlaceOrder.items 不能为空")
        if not isinstance(shipping_address, Address):
            raise ValueError("收货地址格式无效")
        address = asdict(shipping_address)
        for key, value in address.items():
            if not isinstance(value, str):
                raise ValueError(f"收货地址字段 {key} 必须是文字")
            address[key] = value.strip()
        for key in ("recipient_name", "country", "city", "address_line"):
            _required_text(address[key], f"收货地址 {key}")

        quantities: dict[tuple[str, str], int] = {}
        for item in items:
            if not isinstance(item, OrderItemInput):
                raise ValueError("订单明细必须为 OrderItemInput")
            if type(item.quantity) is not int or item.quantity <= 0:
                raise ValueError("订单数量必须为正整数")
            key = (_required_text(item.product_id, "商品标识"), _required_text(item.sku_id, "规格标识"))
            quantities[key] = quantities.get(key, 0) + item.quantity

        # 仅网页同一提交的网络重送复用操作。新购买和模型发起的独立意向仍分配新编号。
        if request_id is None:
            operation_id = f"operation-{uuid.uuid4().hex}"
        else:
            _required_text(request_id, "请求编号")
            scope = json.dumps(["create", buyer_id, session_id, request_id], ensure_ascii=False)
            operation_id = "checkout-" + hashlib.sha256(scope.encode()).hexdigest()
        # 带请求号的重送必须先检查已有操作，即使上一笔批准后库存已耗尽。
        if pricing is not None and len(items) != 1:
            raise ValueError("单规格报价不能用于多个规格的合并运税核算")
        lines = []
        quote_fields = {}
        for (product_id, sku_id), quantity in quantities.items():
            product = await self._product_repo.find_by_id(product_id)
            if product is None:
                raise ValueError(f"商品不存在：{product_id}")
            sku = product.find_sku(sku_id)
            if sku is None:
                raise ValueError(f"Sku 不存在：{product_id}/{sku_id}")
            if pricing is not None:
                quote_fields["pricing"] = self._check_quote(product, sku, quantity, address["country"], pricing)
            if address["country"] not in product.ships_to:
                raise ValueError(f"商品暂不支持配送至 {address['country']}：{product.title}")
            lines.append({
                "product_id": product_id, "sku_id": sku_id, "title": f"{product.title}（{sku.spec}）",
                "unit_price_minor": sku.price.amount_in_minor_units, "currency": sku.price.currency,
                "quantity": quantity,
            })

        if request_id is None and lines:
            offer = await self.supply.verify_quote_and_stock(
                [SkuReservationItem(p, s, n) for (p, s), n in quantities.items()],
                address["country"], lines[0]["currency"])
            for line in lines:
                key = line["sku_id"]
                stock = offer.stock_map.get(key, 0)
                if stock < line["quantity"]:
                    raise ValueError(f"库存不足：{key}，剩余 {stock}，需要 {line['quantity']}")
                if not offer.available or offer.unit_prices_minor.get(key) != line["unit_price_minor"]:
                    raise ValueError("供应商报价或可售状态已变化")
        if any(line["quantity"] > 10000 for line in lines):
            raise ValueError("同一规格合计不能超过 10000 件")
        version = await self._selection(buyer_id, session_id, lines, address["country"], pricing)
        if version:
            quote_fields["selection_version"] = version
        confirmation = await self._trade_store.prepare_confirmation(
            operation_id=operation_id, buyer_id=buyer_id, session_id=session_id,
            action="create", payload={"items": lines, "shipping_address": address, **quote_fields,
                "amount_scope": "merchandise_only", "order_kind": "purchase_intent"},
            expires_at=self._clock() + self._ttl,
        )
        self._publish(session_id, "confirmation.required", confirmation)
        return self._envelope(confirmation)

    async def prepare_cancel(self, buyer_id: str, session_id: str, order_id: str, reason: str) -> dict:
        self._identity(buyer_id, session_id)
        _required_text(order_id, "订单号")
        _required_text(reason, "取消原因")
        await self._trade_store.get_order(order_id, buyer_id=buyer_id)
        confirmation = await self._trade_store.prepare_confirmation(
            operation_id=f"operation-{uuid.uuid4().hex}", buyer_id=buyer_id, session_id=session_id,
            action="cancel", payload={"order_id": order_id, "reason": reason.strip(),
                "amount_scope": "merchandise_only", "order_kind": "purchase_intent"},
            expires_at=self._clock() + self._ttl,
        )
        self._publish(session_id, "confirmation.required", confirmation)
        return self._envelope(confirmation)

    async def resolve(
        self, confirmation_id: str, buyer_id: str, session_id: str, snapshot_hash: str, approved: bool,
    ) -> dict:
        """仅供用户动作入口调用；不注册为模型工具。底座原子校验、幂等与扣补库存。"""
        self._identity(buyer_id, session_id)
        _required_text(confirmation_id, "确认凭证")
        _required_text(snapshot_hash, "快照校验值")
        if type(approved) is not bool:
            raise ValueError("确认决定必须为布尔值，不能使用模型文字或字符串")
        guard = nullcontext()
        if approved:
            card = await self._trade_store.get_confirmation(confirmation_id, buyer_id=buyer_id, session_id=session_id)
            # 已完成的决议必须能重放，即使此刻商品下架或汇率已更新。
            if card["action"] == "create" and card["status"] == "pending" and not card["expired"]:
                payload = card["payload"]
                if self.selection_journal is not None:
                    guard = self.selection_journal.guard_selection(session_id, buyer_id)
                version = await self._selection(buyer_id, session_id, payload["items"],
                                                payload["shipping_address"]["country"], payload.get("pricing"))
                if version != payload.get("selection_version"):
                    raise TradeStoreError("TASK_CHANGED", "选购任务已变化，请重新核价并确认")
                for line in payload["items"]:
                    product = await self._product_repo.find_by_id(line["product_id"])
                    sku = product.find_sku(line["sku_id"]) if product else None
                    country = payload["shipping_address"]["country"]
                    if not sku or country not in product.ships_to:
                        raise TradeStoreError("PRODUCT_CHANGED", "规格或配送范围已变化，请重新核价")
                    if payload.get("pricing"):
                        self._check_quote(product, sku, line["quantity"], country, payload["pricing"])
                    if (sku.price.currency != line["currency"]
                          or sku.price.amount_in_minor_units != line["unit_price_minor"]
                          or f"{product.title}（{sku.spec}）" != line["title"]):
                        raise TradeStoreError("PRODUCT_CHANGED", "规格或原币价格已变化，请重新核价")
        async with guard as latest:
            if approved and card["action"] == "create" and card["status"] == "pending" and not card["expired"]:
                if (latest[0] if latest else None) != version:
                    raise TradeStoreError("TASK_CHANGED", "确认期间任务已变化，请重新核价")
            confirmation = await self._trade_store.resolve_confirmation(
                confirmation_id, buyer_id=buyer_id, session_id=session_id,
                snapshot_hash=snapshot_hash, approved=approved,
            )
        self._publish(session_id, "confirmation.resolved", confirmation)
        return self._envelope(confirmation)

    async def get(self, confirmation_id: str, buyer_id: str, session_id: str) -> dict:
        self._identity(buyer_id, session_id)
        _required_text(confirmation_id, "确认凭证")
        confirmation = await self._trade_store.get_confirmation(
            confirmation_id, buyer_id=buyer_id, session_id=session_id,
        )
        return self._envelope(confirmation)

    async def list(self, buyer_id: str, session_id: str, limit: int = 20) -> dict:
        self._identity(buyer_id, session_id)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("确认列表数量必须为 1 至 20 的整数")
        return {"confirmations": await self._trade_store.list_confirmations(
            buyer_id=buyer_id, session_id=session_id, limit=limit,
        )}

    async def agent_state(self, buyer_id: str, session_id: str) -> dict:
        """向模型提供精简的权威交易状态，不重复注入收货地址或确认校验值。"""
        self._identity(buyer_id, session_id)
        confirmations = await self._trade_store.list_confirmations(buyer_id=buyer_id, session_id=session_id)
        order_ids = list(dict.fromkeys(
            item["result"]["order_id"] for item in confirmations if item.get("result")
        ))
        orders = [await self._trade_store.get_order(order_id, buyer_id=buyer_id) for order_id in order_ids]
        return {
            "pending_confirmations": [{
                "action": item["action"], "expired": item["expired"],
                "items": [{"product_id": line["product_id"], "sku_id": line["sku_id"], "quantity": line["quantity"]}
                          for line in item["payload"]["items"]],
                "order_id": item["payload"].get("order_id"),
            } for item in confirmations if item["status"] == "pending" and not item["expired"]
                and item.get("current_order_status") != "CANCELLED"],
            "orders": [{key: order.get(key) for key in (
                "order_id", "status", "currency", "total_amount_major", "lines", "cancel_reason",
            )} for order in orders],
        }
