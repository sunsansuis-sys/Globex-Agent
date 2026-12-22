"""独立回环工作台，无模型、真实账号、外部支付入口或通用商家地址。"""
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
import httpx

from app.infrastructure.commerce.sandbox_desk import SandboxDesk


Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["withdraw", "reconcile"]


class Sync(Command):
    action: Literal["sync"]
    snapshot: Fingerprint


class Quote(Command):
    action: Literal["quote"]
    snapshot: Fingerprint
    items: list[Identifier] = Field(min_length=1, max_length=20)
    key: Identifier


class BuyerAction(Command):
    action: Literal["buyer_confirm", "buyer_reverse"]
    approval: Identifier
    snapshot_hash: Fingerprint


class Decision(Command):
    action: Literal["decide"]
    approval: Identifier
    snapshot_hash: Fingerprint
    approved: bool


class Callback(Command):
    action: Literal["ship", "deliver", "return", "receive", "refund", "cancel"]
    event: Identifier
    approval: Identifier
    order: Identifier
    version: int = Field(ge=1)


def workspace(directory: Path, dist: Path | None = None):
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    desk = api.state.desk = SandboxDesk(directory)

    @api.middleware("http")
    async def local_only(request: Request, call_next):
        if (request.headers.get("origin") not in (None, "http://" + request.headers.get("host", ""))
                or request.url.path.startswith("/simulation") and request.headers.get("X-Globex-Sandbox") != "local"):
            return JSONResponse({"detail": "只接受本机同源沙箱请求"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
        return response

    @api.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"detail": "只接受沙箱操作参数"}, status_code=422)

    @api.get("/simulation")
    async def preview():
        async with desk.lock:
            return desk.overview()

    @api.post("/simulation")
    async def command(body: Annotated[Command | Sync | Quote | BuyerAction | Decision | Callback, Field(discriminator="action")]):
        async with desk.lock:
            try:
                if isinstance(body, Sync):
                    desk.sync(body.snapshot)
                elif isinstance(body, Quote):
                    await desk.prepare(body.items, body.key, body.snapshot)
                elif isinstance(body, BuyerAction):
                    await desk.buyer_action(body.approval, body.snapshot_hash, body.action == "buyer_reverse")
                elif isinstance(body, Decision):
                    await desk.resolve(body.approval, body.snapshot_hash, body.approved)
                elif isinstance(body, Callback):
                    desk.apply(body.approval, body.order, body.version, body.action, body.event)
                elif body.action == "withdraw":
                    desk.withdraw()
                else:
                    return await desk.reconcile()
                return desk.overview()
            except (LookupError, ValueError) as exc:
                raise HTTPException(409, str(exc)) from exc
            except (httpx.HTTPError, sqlite3.Error) as exc:
                raise HTTPException(503, "沙箱状态待核，请查单对账，勿重复提交") from exc

    if dist:
        @api.get("/")
        async def home():
            return RedirectResponse("/index.html?view=sandbox")

        api.mount("/", StaticFiles(directory=dist))
    return api
