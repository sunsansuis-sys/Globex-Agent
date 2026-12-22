"""收银台仅按已认证买家和服务器订单取价。"""
import hashlib
import hmac
import os

from fastapi import HTTPException, Request
from pydantic import BaseModel

from app.domain.order.ports.payment_gateway import PaymentChannel
from app.domain.order.ports.trade_store import TradeStoreError
from app.presentation.identity import require_buyer


class Checkout(BaseModel, extra="forbid"):
    channel: PaymentChannel


def register_payment_routes(api, store):
    async def lookup(request, buyer_id, order_id, channel=None):
        buyer = await require_buyer(request, buyer_id)
        try:
            return await store().payment_status(order_id, buyer, channel)
        except TradeStoreError:
            raise HTTPException(404, "未找到该订单") from None
        except ValueError:
            raise HTTPException(409, "支付流水或所选通道不可用") from None

    @api.get("/commerce/payments/{order_id}")
    async def status(order_id: str, request: Request, buyer_id: str):
        return await lookup(request, buyer_id, order_id)

    @api.post("/commerce/payments/{order_id}/checkout")
    async def checkout(order_id: str, body: Checkout, request: Request, buyer_id: str):
        if getattr(request.app.state, "pilot_read_only", False):
            raise HTTPException(403, "当前只读")
        return await lookup(request, buyer_id, order_id, body.channel)

    @api.post("/commerce/webhooks/payment/{channel}")
    async def payment(channel: PaymentChannel, request: Request):
        if getattr(request.app.state, "pilot_read_only", False):
            raise HTTPException(403, "当前只读")
        raw = await request.body()
        try:
            event = await store().payments.get(channel).parse_and_verify_webhook(
                headers=dict(request.headers), raw_body=raw)
            await store().payment_event(event)
        except ValueError:
            raise HTTPException(400, "支付通知验证失败") from None
        return {"ok": True}

    @api.post("/commerce/webhooks/supply/inventory")
    async def inventory(request: Request):
        secret = os.getenv("SUPPLY_WEBHOOK_SECRET")
        if (os.getenv("SUPPLY_PROVIDER") != "external_http" or not secret
                or getattr(request.app.state, "pilot_read_only", False)):
            raise HTTPException(403, "未开放供应链通知")
        raw = await request.body()
        signed = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signed.encode(), request.headers.get("x-supply-signature", "").encode()):
            raise HTTPException(403, "通知验签失败")
        sync = getattr(request.app.state, "sync_inventory", None)
        if not sync:
            raise HTTPException(501, "尚未接入库存与索引同步")
        await sync(raw)
        return {"ok": True}
