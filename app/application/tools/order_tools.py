# -*- coding: utf-8 -*-
"""订单工具集：create_order_tool / query_order_tool / cancel_order_tool

MainAgent 单干与 TradeAgent 派发两条路径共用。写工具只准备确认凭证，不执行用户决议。

注意：本模块不能用 `from __future__ import annotations`（AgentScope schema 生成依赖运行时注解）。
"""
import json

from agentscope.message import TextBlock, ToolResultState
from agentscope.tool import ToolChunk

from app.application.usecases.order_usecases import (
    CancelOrderUseCase,
    OrderItemInput,
    PlaceOrderUseCase,
    QueryOrderUseCase,
)
from app.domain.order.address import Address
from app.infrastructure.context import ShoppingContext
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.budget import remember_verified_result


def _ok(payload: dict) -> ToolChunk:
    if payload.get("confirmation_required"):
        remember_verified_result("confirmation", {"pending": True})
    elif payload.get("order_id"):
        remember_verified_result("trade", {"orders": [payload]})
    return ToolChunk(
        content=[TextBlock(type="text", text=json.dumps(payload, ensure_ascii=False))],
        state=ToolResultState.SUCCESS,
    )


def _fail(message: str) -> ToolChunk:
    return ToolChunk(
        content=[TextBlock(type="text", text=f"[error] {message}")],
        state=ToolResultState.ERROR,
    )


def _identity():
    snapshot = ShoppingContext.current()
    if snapshot is None or not snapshot.buyer_id or not snapshot.shopping_session_id:
        raise ValueError("订单操作缺少已绑定的买家与会话身份")
    return snapshot.buyer_id, snapshot.shopping_session_id


def _check_task_order(snapshot, items, address):
    task = snapshot.shopping_task
    if not task:
        return
    if task["questions"]:
        raise ValueError("选购条件仍需澄清")
    if task["readOnly"]:
        raise ValueError("本轮仅恢复核对，不重放下单操作")
    terms = task["terms"]
    if terms.get("ship_to") and terms["ship_to"] != address.get("country"):
        raise ValueError("收货国家与当前选购条件不一致，请重新核价")
    if len(items) > 1 and any(k in terms for k in ("product_id", "quantity", "price_max_major")):
        raise ValueError("请先核对多商品的数量与合并预算，不能套用单品条件")


def _check_task_evidence(card, sku_id, item):
    snapshot = ShoppingContext.current()
    if not snapshot or not snapshot.shopping_task:
        return
    from app.application.dialog_negotiation import capacity, policy
    terms = snapshot.shopping_task["terms"]
    quote = card.get("pricing") or {}
    feedback = policy(snapshot.shopping_task, snapshot.buyer_id)
    constraints = snapshot.shopping_task.get("feedback", {})
    locked, floor = constraints.get("capacity"), constraints.get("capacityFloor")
    size = capacity(quote.get("spec")) if locked or floor else None
    # 有些商品的容量由型号证实，SKU 只标颜色。只接受同一条服务端商品卡
    # 上已经过检索核验的对应约束，不把下限当作实际容量。
    evidence = card.get("evidence") or {}
    verified = evidence.get("verified_requirements")
    confirmed = (size is None and isinstance(verified, list)
                 and evidence.get("source") == "catalog_snapshot" and evidence.get("mapping") != "conflict"
                 and evidence.get("product_id") == card.get("product_id") == quote.get("product_id")
                 and evidence.get("sku_id") == sku_id and bool(quote.get("quote_id"))
                 and (not floor or f"毫升≥{floor}" in verified)
                 and (not locked or f"毫升={locked}" in verified))
    if ((feedback and feedback.rejects(card.get("canonical_product_id"), card.get("product_id"), card.get("brand")))
            or ((locked or floor) and (quote.get("sku_id") != sku_id or (not size and not confirmed)))
            or (size and ((locked and size != locked) or (floor and size < floor)))):
        raise ValueError("该商品与协商条件不符，请重新检索核价")
    tags = set(card.get("material_tags") or [])
    excluded = set(snapshot.excluded_material_tags) | set(terms.get("excluded_material_tags", []))
    if (("sku_id" in terms and terms["sku_id"] != sku_id) or (excluded and not tags) or tags & excluded or set(terms.get("required_material_tags", [])) - tags
            or any(terms[k] != card.get(k) for k in ("product_id", "product_type") if k in terms)):
        raise ValueError("商品与当前选购条件不符，请重新核验")
    keys = ("ship_to", "quantity", "price_max_major", "price_scope")
    if any(k in terms for k in keys) and (
        any(quote.get(k) != terms[k] for k in keys if k in terms)
        or quote.get("sku_id") != sku_id or quote.get("quantity") != item.get("quantity", 1)
        or ("price_max_major" in terms and (quote.get("currency") != terms["target_currency"]
                                            or quote.get("within_budget") is not True))
    ):
        raise ValueError("当前规格、数量、地区或预算与商品证据不符，请先精确检索并重新核价")


async def _verified_order_items(evidence_store, buyer_id: str, session_id: str, items: list[dict]) -> tuple[list[OrderItemInput], dict | None]:
    """从会话原始工具证据核对来源，模型文字及当前目录不能替代检索记录。"""
    if evidence_store is None:
        raise ValueError("商品检索证据未接入，不能准备下单确认")
    verified = []
    binding = None
    for item in items:
        if set(item) - {"product_id", "sku_id", "quantity"}:
            raise ValueError("订单行只允许商品、规格和数量，预算必须来自检索报价")
        product_id, sku_id = item.get("product_id"), item.get("sku_id")
        if not isinstance(product_id, str) or not product_id.strip():
            raise ValueError("订单行必须提供 product_id")
        if sku_id is not None and (not isinstance(sku_id, str) or not sku_id.strip()):
            raise ValueError("sku_id 必须为非空文字")
        evidence = await evidence_store.find_product(buyer_id, session_id, product_id=product_id, sku_id=sku_id or "")
        if evidence is None:
            raise ValueError(f"当前会话未检索返回商品或规格：{sku_id or product_id}；请先用 product_search_tool 精确核验")
        card = next((hit for hit in evidence["data"].get("hits", []) if hit.get("product_id") == product_id), None)
        if card is None:
            raise ValueError("商品检索证据与请求不匹配")
        sku_ids = {sku["sku_id"] for sku in card.get("skus", []) if sku.get("sku_id")}
        if sku_id is None:
            # 单商品入口沿用返回卡片的默认规格，不猜测买家没有见过的 SKU。
            sku_id = card.get("default_sku_id") or (next(iter(sku_ids)) if len(sku_ids) == 1 else None)
        if sku_id not in sku_ids:
            raise ValueError(f"商品 {product_id} 缺少可核对的规格，请先检索并明确 sku_id")
        _check_task_evidence(card, sku_id, item)
        snapshot = ShoppingContext.current()
        task = snapshot.shopping_task if snapshot else None
        data = evidence["data"]
        if data.get("preview") or (task and task.get("taskId") and (
                data.get("taskId") != task["taskId"] or data.get("evidenceRevision") != task["evidenceRevision"]
                or (("size" in task["terms"] or "color" in task["terms"])
                    and (card.get("pricing") or {}).get("sku_id") != sku_id))):
            raise ValueError("选购条件已变更或仅有预览，请先重新核价")
        # 模型不能自行提供或重写预算。只绑定当前会话的原始报价，交由确认服务重新计算。
        quote = card.get("pricing") or {}
        if quote.get("price_max_major") is not None:
            if len(items) != 1:
                raise ValueError("单品预算不能用于合并下单，请分别核价")
            if (quote.get("sku_id") != sku_id or quote.get("product_id") != product_id
                    or quote.get("quantity") != item.get("quantity", 1)
                    or not quote.get("ship_to") or quote.get("within_budget") is not True
                    or not quote.get("quote_id")):
                raise ValueError("预算证据不完整或选择已变化，请按收货国家、规格和数量重新核价")
            binding = {k: quote[k] for k in ("quote_id", "currency", "price_scope", "price_max_major")}
        verified.append(OrderItemInput(product_id, sku_id, item.get("quantity", 1)))
    return verified, binding


def build_create_order_tool(usecase: PlaceOrderUseCase, bus: TradeEventBus, evidence_store=None):
    async def create_order_tool(
        items: list[dict] | None = None,
        shipping_address: dict | None = None,
        product_id: str | None = None,
        sku_id: str | None = None,
        quantity: int = 1,
    ) -> ToolChunk:
        """准备下单意向的权威确认卡，返回 confirmation_required，不创建订单或扣库存。

        即使买家在对话中说“同意”，也必须等待其点击页面确认卡；模型不能代为确认。
        金额仅含所选商品，不含运费和税费，不代表付款。买家身份由系统会话上下文注入。
        商品与规格必须来自当前买家、当前会话的检索结果；否则先精确检索。
        单商品可直接传 product_id；省略 sku_id 时沿用检索卡默认规格，确认卡仍展示具体规格。

        Args:
            items (`list[dict]`):
                多商品订单行列表，每项形如 {"product_id": "P1001", "sku_id": "P1001-S1", "quantity": 1}；与单商品参数互斥。
            shipping_address (`dict`):
                收货地址，形如 {"recipient_name": "...", "country": "CN", "state": "...",
                "city": "...", "address_line": "...", "postal_code": "...", "phone": "..."}。
            product_id (`str | None`):
                单商品入口，如 "P1001"；必须曾在当前会话检索返回。
            sku_id (`str | None`):
                单商品规格，缺省沿用检索卡中的默认规格，不更换商品。
            quantity (`int`):
                单商品购买数量，默认 1，必须为正整数；使用 items 时数量放在订单行内。
        """
        try:
            buyer_id, session_id = _identity()
        except ValueError as err:
            return _fail(str(err))
        bus.publish(session_id, "tool.invoke", {"tool": "create_order_tool", "args": {"buyer_id": buyer_id, "items": items}})
        try:
            if items is not None and (product_id is not None or sku_id is not None or type(quantity) is not int or quantity != 1):
                raise ValueError("items 与单商品 product_id / sku_id / quantity 参数不能混用")
            if items is None:
                items = [{"product_id": product_id, "sku_id": sku_id, "quantity": quantity}]
            if not isinstance(items, list) or not items or any(not isinstance(item, dict) for item in items):
                raise ValueError("items 必须是非空订单行对象列表")
            if not isinstance(shipping_address, dict):
                raise ValueError("shipping_address 必须是地址对象")
            _check_task_order(ShoppingContext.current(), items, shipping_address)
            order_items, binding = await _verified_order_items(evidence_store, buyer_id, session_id, items)
            address = Address(
                recipient_name=shipping_address.get("recipient_name", ""),
                country=shipping_address.get("country", ""),
                state=shipping_address.get("state", ""),
                city=shipping_address.get("city", ""),
                address_line=shipping_address.get("address_line", ""),
                postal_code=shipping_address.get("postal_code", ""),
                phone=shipping_address.get("phone", ""),
            )
            result = await usecase.execute(
                buyer_id=buyer_id, session_id=session_id, items=order_items, shipping_address=address,
                **({"pricing": binding} if binding is not None else {}),
            )
        except (ValueError, KeyError, TypeError) as err:
            bus.publish(session_id, "tool.result", {"tool": "create_order_tool", "error": str(err)})
            return _fail(str(err))
        bus.publish(session_id, "tool.result", {"tool": "create_order_tool", **result})
        return _ok(result)

    return create_order_tool


def build_query_order_tool(usecase: QueryOrderUseCase, bus: TradeEventBus):
    async def query_order_tool(order_id: str) -> ToolChunk:
        """查询当前买家的订单详情；订单号本身不构成读取权限。

        Args:
            order_id (`str`):
                订单号，如 "GBX-000001"。
        """
        try:
            buyer_id, session_id = _identity()
        except ValueError as err:
            return _fail(str(err))
        bus.publish(session_id, "tool.invoke", {"tool": "query_order_tool", "args": {"order_id": order_id}})
        try:
            snapshot = await usecase.execute(order_id, buyer_id=buyer_id)
        except ValueError as err:
            bus.publish(session_id, "tool.result", {"tool": "query_order_tool", "error": str(err)})
            return _fail(str(err))
        bus.publish(session_id, "tool.result", {"tool": "query_order_tool", "order": snapshot})
        return _ok(snapshot)

    return query_order_tool


def build_cancel_order_tool(usecase: CancelOrderUseCase, bus: TradeEventBus):
    async def cancel_order_tool(order_id: str, reason: str) -> ToolChunk:
        """准备当前买家的订单取消确认卡，不立即取消或回补库存。

        用户必须点击页面确认卡才能执行。自然语言同意不能代替该用户动作。

        Args:
            order_id (`str`):
                订单号，如 "GBX-000001"。
            reason (`str`):
                取消原因，必填。
        """
        try:
            buyer_id, session_id = _identity()
        except ValueError as err:
            return _fail(str(err))
        bus.publish(session_id, "tool.invoke", {"tool": "cancel_order_tool", "args": {"order_id": order_id, "reason": reason}})
        try:
            if (ShoppingContext.current().shopping_task or {}).get("readOnly"):
                raise ValueError("本轮仅恢复核对，不重放取消操作")
            result = await usecase.execute(order_id, reason, buyer_id=buyer_id, session_id=session_id)
        except ValueError as err:
            bus.publish(session_id, "tool.result", {"tool": "cancel_order_tool", "error": str(err)})
            return _fail(str(err))
        bus.publish(session_id, "tool.result", {"tool": "cancel_order_tool", **result})
        return _ok(result)

    return cancel_order_tool
