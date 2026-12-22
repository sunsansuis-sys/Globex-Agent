"""受控的 RSI 写入口。浏览器只能提交服务端生成的标识和指纹。"""
import asyncio
import os
import sqlite3
from typing import Literal

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.infrastructure.capability_registry import CapabilityRegistry
from app.infrastructure.rsi_jobs import WebJobs, Rejected, catalog
from app.presentation.admin_access import require_admin
from app.presentation.identity import identity_policy


class AuditPlan(BaseModel, extra="forbid", strict=True):
    mode: Literal["next", "latest", "stop"]
    count: int = Field(default=1, ge=1, le=10)
    locale: str = Field(default="zh-CN",max_length=12)


class Case(BaseModel, extra="forbid", strict=True):
    id: str = Field(pattern="^[a-f0-9]{64}$")
    revision: int = Field(ge=0)


class Distill(BaseModel, extra="forbid", strict=True):
    cases: list[Case] = Field(min_length=1, max_length=50)


class Evaluate(BaseModel, extra="forbid", strict=True):
    id: str = Field(pattern="^([a-f0-9]{32}|[a-f0-9]{64}-[1-5])$")
    content_hash: str = Field(pattern="^[a-f0-9]{64}$")
    baseline: str = Field(pattern="^[a-f0-9]{64}$")
    profile: Literal["smoke","dev"]


class Proof(BaseModel, extra="forbid", strict=True):
    id: str = Field(pattern="^[a-f0-9]{32}$")
    archive: str = Field(pattern="^[a-f0-9]{64}$")
    content_hash: str = Field(pattern="^[a-f0-9]{64}$")


class Review(Proof):
    decision: Literal["accept","reject"]


class Publish(Proof):
    expires_at: str | None = Field(max_length=64)


class Revoke(BaseModel, extra="forbid", strict=True):
    kind: Literal["skill","strategy"]
    id: str = Field(max_length=64)
    version: str = Field(max_length=40)
    reason: str = Field(min_length=1, max_length=256)


def publisher(request, actor):
    return identity_policy(request).mode == "hmac" and actor in {
        x.strip() for x in os.getenv("CAPABILITY_PUBLISHER_BUYERS","").split(",") if x.strip()}


def register_control(api, store, authorized, journal, preview):
    lock = asyncio.Lock()
    tasks = set()

    async def writer(request, release=False):
        actor = await require_admin(request)
        origin = request.headers.get("origin")
        if (preview or getattr(api.state, "pilot_read_only", False)
                or request.headers.get("x-globex-client") != "rsi"
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
                or origin != f"{request.url.scheme}://{request.url.netloc}"
                or not (publisher(request, actor) if release else authorized(actor))):
            raise HTTPException(403, "请使用有权限的同源管理账号")
        return actor

    async def call(fn):
        try:
            return await asyncio.to_thread(fn)
        except Rejected as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, OSError, TypeError, KeyError, IndexError, sqlite3.Error):
            raise HTTPException(409, "操作未通过，请核对版本、有效期、签名报告及服务配置。") from None

    async def start(request, body, kind):
        actor = await writer(request)
        if lock.locked():
            raise HTTPException(409, "已有任务正在执行。")
        source = journal(request) if kind == "distill" else None
        loop = asyncio.get_running_loop()
        started = loop.create_future()

        async def work():
            async with lock:
                try:
                    await call(lambda: WebJobs(store()).execute(kind, actor, body, source,
                               lambda key: loop.call_soon_threadsafe(started.set_result, key)))
                except Exception as exc:
                    if not started.done():
                        started.set_exception(exc if isinstance(exc, HTTPException) else HTTPException(503, "启动失败"))

        task = asyncio.create_task(work())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return {"id":await asyncio.shield(started)}

    def check_audit(request, actor):
        if (preview or identity_policy(request).mode != "hmac" or not authorized(actor)
                or getattr(api.state, "pilot_read_only", False)):
            raise HTTPException(403, "独立审查需要签名预审权限")

    @api.get("/commerce/rsi/ai-review")
    async def audit_status(request: Request, response: Response):
        from app.application import rsi_ai_review as audit
        actor = await require_admin(request)
        check_audit(request, actor)
        response.headers["Cache-Control"] = "no-store"
        source = journal(request)
        await audit.ensure(source)
        return await audit.status(source, actor)

    @api.post("/commerce/rsi/ai-review")
    async def audit_plan(request: Request, body: AuditPlan, response: Response):
        from app.application import rsi_ai_review as audit
        actor = await writer(request)
        check_audit(request, actor)
        source = journal(request)
        await audit.ensure(source)
        try:
            await audit.configure(source, actor, body.mode, body.count, body.locale)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        response.headers["Cache-Control"] = "no-store"
        return await audit.status(source, actor)

    @api.get("/commerce/rsi/jobs")
    async def jobs(request: Request, response: Response):
        await require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        return await call(lambda: WebJobs(store()).listing())

    @api.post("/commerce/rsi/jobs/distill", status_code=202)
    async def distill(body: Distill, request: Request):
        return await start(request, body, "distill")

    @api.post("/commerce/rsi/jobs/evaluate", status_code=202)
    async def evaluate(body: Evaluate, request: Request):
        return await start(request, body, body.profile)

    @api.post("/commerce/rsi/jobs/review")
    async def review(body: Review, request: Request):
        actor = await writer(request)
        await call(lambda: WebJobs(store()).decide(body, actor))
        return {"ok": True}

    @api.get("/commerce/rsi/capabilities")
    async def capabilities(request: Request, response: Response):
        actor = await require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        return dict(items=await call(lambda: catalog(store().data)), canPublish=publisher(request, actor)
                    and not preview and not getattr(api.state, "pilot_read_only", False))

    @api.post("/commerce/rsi/capabilities/publish")
    async def publish(body: Publish, request: Request):
        actor = await writer(request, True)
        await call(lambda: WebJobs(store()).decide(body, actor, True))
        return {"ok": True}

    @api.post("/commerce/rsi/capabilities/revoke")
    async def revoke(body: Revoke, request: Request):
        actor = await writer(request, True)
        await call(lambda: CapabilityRegistry(store().data/"capabilities.db").revoke(
            body.kind, body.id, body.version, actor=actor, reason=body.reason))
        return {"ok": True}
