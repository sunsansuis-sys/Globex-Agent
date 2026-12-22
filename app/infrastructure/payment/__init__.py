"""试点仅启用本地账本。商户接入时显式注入 SDK 和验签函数。"""
import os

from app.domain.order.ports.payment_gateway import PaymentGateway, PaymentIntentResult, PaymentWebhookEvent


class LocalLedgerPaymentAdapter(PaymentGateway):
    channel = "local_ledger"

    async def create_intent(self, *, order_id, amount_minor, currency, subject, return_url, idempotency_key):
        return PaymentIntentResult(idempotency_key, self.channel, "succeeded", amount_minor, currency)

    async def parse_and_verify_webhook(self, **kwargs):
        raise ValueError("本地账本不接收外部通知")

    async def query_status(self, payment_id):
        raise ValueError("本地状态以订单事务中的流水为准")

    async def create_refund(self, **kwargs):
        raise ValueError("本地账本仅支持取消订单")


class MerchantAdapter(PaymentGateway):
    def __init__(self, sdk=None):
        self.sdk = sdk
        self.config = {k: os.getenv(k) for k in self.keys}

    def client(self):
        if not self.sdk or not all(self.config.values()):
            raise ValueError("商户通道尚未完成接入")
        return self.sdk

    async def create_intent(self, **kwargs):
        return await self.client().create_intent(self.operation, **kwargs)

    async def parse_and_verify_webhook(self, *, headers, raw_body):
        # SDK 必须使用原文、验签公钥/平台证书或 webhook 密钥校验，再解析事件。
        if self.signature and not headers.get(self.signature):
            raise ValueError("缺少签名")
        verify = getattr(self.client(), self.verifier)
        event = await verify(headers=headers, raw_body=raw_body)
        if not isinstance(event, PaymentWebhookEvent) or event.channel != self.channel or not event.event_id:
            raise ValueError("无效支付事件")
        return event

    async def query_status(self, payment_id):
        return await self.client().query_status(payment_id)

    async def create_refund(self, **kwargs):
        return await self.client().create_refund(**kwargs)


class WechatPayV3Adapter(MerchantAdapter):
    channel, operation = "wechat", "/v3/pay/transactions/native"
    signature, verifier = "wechatpay-signature", "verify_wechatpay_v3"
    keys = ("WECHAT_MCH_ID", "WECHAT_APP_ID", "WECHAT_API_V3_KEY", "WECHAT_SERIAL_NO", "WECHAT_PRIVATE_KEY_PATH")


class AlipayAdapter(MerchantAdapter):
    channel, operation = "alipay", "alipay.trade.page.pay"
    signature, verifier = None, "verify_alipay_rsa2"
    keys = ("ALIPAY_APP_ID", "ALIPAY_PRIVATE_KEY", "ALIPAY_PUBLIC_KEY")


class StripePaymentAdapter(MerchantAdapter):
    channel, operation = "stripe", "checkout.sessions.create"
    signature, verifier = "stripe-signature", "verify_stripe_hmac_sha256"
    keys = ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET")


class PaymentRouter:
    def __init__(self, merchants=None):
        self.default = os.getenv("PAYMENT_PROVIDER", "local_ledger")
        self.channels = {"local_ledger": LocalLedgerPaymentAdapter()} if self.default == "local_ledger" else {
            cls.channel: cls((merchants or {}).get(cls.channel))
            for cls in (WechatPayV3Adapter, AlipayAdapter, StripePaymentAdapter)}
        if self.default not in self.channels:
            raise ValueError("未知支付通道")

    def get(self, channel=None):
        gateway = self.channels.get(channel or self.default)
        if not gateway:
            raise ValueError("该支付通道未开放")
        return gateway
