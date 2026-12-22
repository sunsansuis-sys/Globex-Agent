from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

PaymentChannel = Literal["local_ledger", "wechat", "alipay", "stripe"]

@dataclass(frozen=True)
class PaymentIntentResult:
    payment_id: str
    channel: PaymentChannel
    status: Literal["succeeded", "requires_action"]
    amount_minor: int
    currency: str
    # 三方支付前端拉起凭证（二维码链接 / 跳转收银台 URL / Stripe client_secret）
    pay_url: str | None = None
    qr_code: str | None = None
    client_secret: str | None = None
    expires_at: str | None = None

@dataclass(frozen=True)
class PaymentWebhookEvent:
    event_id: str
    payment_id: str
    order_id: str
    channel: PaymentChannel
    event_type: Literal["payment.succeeded", "payment.closed", "refund.succeeded", "refund.failed"]
    amount_minor: int
    currency: str
    raw_reference: str

class PaymentGateway(ABC):
    """统一支付网关端口：支持本地演示账本直通，以及微信支付、支付宝、Stripe 扩展"""

    @abstractmethod
    async def create_intent(
        self, *, order_id: str, buyer_id: str, amount_minor: int, currency: str,
        subject: str, return_url: str, idempotency_key: str,
    ) -> PaymentIntentResult: ...

    @abstractmethod
    async def parse_and_verify_webhook(
        self, *, headers: dict[str, str], raw_body: bytes,
    ) -> PaymentWebhookEvent: ...

    @abstractmethod
    async def query_status(self, payment_id: str) -> str: ...

    @abstractmethod
    async def create_refund(
        self, *, payment_id: str, refund_id: str, amount_minor: int, reason: str,
    ) -> dict: ...
