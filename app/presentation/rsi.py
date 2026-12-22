"""RSI 管理页。运维读取与人工预审分权，不接受外部路径、HTML 或模型指令。"""
from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.infrastructure.rsi_store import RSIStore
from app.presentation.admin_access import require_admin
from app.presentation.identity import identity_policy, require_buyer, require_metrics_reader

ROOT = Path(__file__).resolve().parents[2]


class PracticeInput(BaseModel, extra="forbid"):
    revision: int = Field(ge=0, strict=True)
    action: Literal["start", "diagnose", "draft", "retest", "repeat_fault",
                    "approve", "return_coverage", "return_quality"]
    candidate: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")


class BusinessFeedback(BaseModel, extra="forbid"):
    run: str = Field(min_length=1, max_length=256)
    vote: Literal["helpful","wrong","repeated","unmet","price",""]


class BusinessReview(BaseModel, extra="forbid"):
    job: str = Field(pattern="^[a-f0-9]{64}$")
    revision: int = Field(ge=0, strict=True)
    action: Literal["investigate","fixed","passed","failed","dismiss"]
    evidence: str = Field(pattern="^[a-f0-9]{64}$")


class CanaryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    experiment: str = Field(pattern="^[a-z0-9][a-z0-9_-]{2,47}$")
    contract: str = Field(pattern="^[a-f0-9]{64}$")
    revision: int = Field(ge=0)
    action: Literal["start","advance","pause","resume","rollback"]


class RollbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ticket: str = Field(pattern="^[0-9a-f]{32}$")


class DraftPairInput(BaseModel, extra="forbid", strict=True):
    run: str = Field(pattern="^[0-9a-f]{64}$")
    number: int = Field(ge=1)
    baseline: str = Field(pattern="^[0-9a-f]{64}$")
    candidate: str = Field(pattern="^[0-9a-f]{64}$")


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run: str = Field(pattern="^[0-9a-f]{64}$")
    candidate: str = Field(pattern="^[0-9a-f]{64}$")
    reason: Literal["verified", "coverage", "quality", "cost", "safety"]


def register_rsi_routes(api: FastAPI, *, root=None, data_dir=None, preview=False):
    def store():
        return RSIStore(root or ROOT/"eval/verification",
                        data_dir or getattr(api.state, "rsi_data_dir", None) or ROOT/"data")

    def authorized(actor):
        return actor in {name.strip() for name in os.getenv("RSI_REVIEWER_BUYERS", "").split(",") if name.strip()}

    def can_rollback(actor):
        return actor in {name.strip() for name in os.getenv("POLICY_ROLLBACK_BUYERS", "").split(",") if name.strip()}

    def can_operate(actor):
        return actor in {v.strip() for v in os.getenv("POLICY_CANARY_OPERATORS","").split(",") if v.strip()}

    def business_journal(request):
        journal = getattr(request.app.state, "delivery_journal", None)
        if not journal:
            raise HTTPException(503, "运行日志不可用")
        return journal

    from app.presentation.rsi_control import register_control
    register_control(api, store, authorized, business_journal, preview)

    @api.get("/commerce/rsi/access")
    async def access(request: Request, response: Response):
        actor = await require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        return {"canReview": authorized(actor), "canOperate": identity_policy(request).mode == "hmac" and can_operate(actor),
                "canRollback": identity_policy(request).mode == "hmac" and can_rollback(actor)}

    async def practice(request, response, scenario, body=None):
        actor = await require_admin(request)
        if not authorized(actor) or (preview and identity_policy(request).mode != "hmac"):
            raise HTTPException(403, "仅有预审权限的管理员可操作实训。")
        from app.application.rsi_practice import CASES, Conflict, run
        if scenario not in CASES:
            raise HTTPException(404, "未找到该实训案例。")
        response.headers["Cache-Control"] = "no-store"
        try:
            return await asyncio.to_thread(run, store().data, actor, scenario,
                                           **(body.model_dump() if body else {}))
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError, sqlite3.Error, AssertionError) as exc:
            raise HTTPException(503, "实训证据未能核验，请重新加载后再试。") from exc

    @api.get("/commerce/rsi/practice/{scenario}")
    async def practice_status(scenario: str, request: Request, response: Response):
        return await practice(request, response, scenario)

    @api.post("/commerce/rsi/practice/{scenario}")
    async def practice_step(scenario: str, body: PracticeInput, request: Request, response: Response):
        return await practice(request, response, scenario, body)

    @api.get("/commerce/rsi/traces")
    async def traces(request: Request, response: Response, offset: int = Query(0, ge=0),
                     status: Literal["all","completed","running","error","interrupted","stopped","cancelled"]="all"):
        await require_admin(request)
        response.headers["Cache-Control"] = "no-store"
        from app.application.shopping_traces import page
        return await page(business_journal(request), offset, status)

    @api.get("/commerce/rsi/feedback")
    async def votes(request: Request, response: Response, session_id: str = Query(min_length=1),
                    buyer_id: str = Query(min_length=1)):
        buyer = await require_buyer(request, buyer_id)
        journal = business_journal(request)
        response.headers["Cache-Control"] = "no-store"
        async with journal._db() as db:
            async with db.execute("""SELECT b.run_id,b.vote FROM business_runs b JOIN agui_runs r USING(run_id)
                WHERE r.session_id=? AND r.buyer_id=? AND b.vote<>''""", (session_id,buyer)) as cursor:
                return {"enabled":journal.business_enabled,"votes":{r[0]:r[1] for r in await cursor.fetchall()}}

    @api.post("/commerce/rsi/feedback")
    async def vote(body: BusinessFeedback, request: Request, buyer_id: str = Query(min_length=1)):
        from app.application.business_rsi import feedback
        from app.infrastructure.ag_ui_journal import JournalForbidden, JournalNotFound
        buyer = await require_buyer(request, buyer_id)
        journal = business_journal(request)
        if not journal.business_enabled:
            raise HTTPException(409, "尚未启用业务反馈采集")
        try:
            await feedback(journal,buyer,body.run,body.vote)
        except (JournalForbidden, JournalNotFound) as error:
            raise HTTPException(404, "未找到该轮对话") from error
        except ValueError as error:
            raise HTTPException(409, "本轮尚不可评价") from error
        return {"vote":body.vote}

    @api.get("/commerce/rsi/business")
    async def cases(request: Request, response: Response, buyer_id: str = Query(default="admin", min_length=1),
                    job: str | None = Query(None,pattern="^[a-f0-9]{64}$"),
                    offset: int = Query(0,ge=0)):
        from app.application.business_rsi import dashboard
        actor, buyer = None, None
        if not preview or identity_policy(request).mode == "hmac":
            actor = await require_admin(request)
        else:
            buyer = await require_buyer(request,buyer_id)
        response.headers["Cache-Control"] = "no-store"
        report = await dashboard(business_journal(request),buyer,offset,job)
        return {**report, "canReview":bool(actor and authorized(actor))}

    @api.post("/commerce/rsi/business/review")
    async def case_review(body: BusinessReview, request: Request):
        from app.application.business_rsi import review
        if preview and identity_policy(request).mode != "hmac":
            raise HTTPException(403, "演示只读")
        actor = await require_admin(request)
        if not authorized(actor):
            raise HTTPException(403, "需要签名预审权限")
        try:
            await review(business_journal(request),actor,body.job,body.revision,body.action,body.evidence)
        except ValueError as exc:
            raise HTTPException(409, "请刷新案例状态") from exc
        return {"recorded":True}

    @api.post("/commerce/rsi/canary")
    async def canary_action(body: CanaryInput, request: Request, response: Response):
        from hashlib import sha256
        from app.infrastructure.policy_canary import Conflict
        actor = await require_metrics_reader(request)
        if not can_operate(actor):
            raise HTTPException(403, "没有灰度操作权限")
        controller = getattr(request.app.state, "canary", None)
        if (not controller or body.experiment != controller.store.experiment
                or body.contract != controller.store.contract):
            raise HTTPException(409, "实验版本不匹配")
        if controller.failed and body.action not in ("pause","rollback"):
            raise HTTPException(409, "灰度状态异常，仅可暂停或撤回")
        response.headers["Cache-Control"] = "no-store"
        try:
            new = await asyncio.to_thread(controller.store.action, body.revision, body.action,
                                          sha256(actor.encode()).hexdigest())
        except Conflict as exc:
            raise HTTPException(409, "版本已变化或阶段门禁未通过") from exc
        except sqlite3.Error as exc:
            raise HTTPException(503, "灰度存储暂不可用") from exc
        return {"revision":new}

    @api.get("/commerce/rsi/latency")
    async def latency(request: Request, response: Response):
        # 与内部指标端点相同的签名鉴权，不能用本地买家身份读取全进程信息。
        actor = await require_admin(request)
        from app.infrastructure.operational_metrics import registry
        response.headers["Cache-Control"] = "no-store"
        report = registry.latency_report(10, include_slowest=False)
        data = {k: report[k] for k in ("scope", "success", "all", "slow_count", "critical_path", "parallel_load", "loop_health", "gc_pressure")}
        journal = getattr(request.app.state, "delivery_journal", None)
        if journal is not None:
            from app.infrastructure.delivery_metrics import report as delivery_report
            try:
                async with asyncio.timeout(2):
                    data["delivery"] = await delivery_report(journal)
            except (TimeoutError, sqlite3.Error):
                data["delivery"] = {"error":"unavailable"}
        resources = getattr(request.app.state, "resources", None)
        canary = getattr(request.app.state, "canary", None)
        if canary:
            try:
                snapshot = await asyncio.to_thread(canary.store.snapshot)
                if canary.failed:
                    # 本实例已停分配，不能继续展示可执行的扩流建议。
                    snapshot["inference"] = None
                data["canary"] = dict(snapshot, can_operate=identity_policy(request).mode == "hmac" and can_operate(actor), failed=canary.failed)
            except (sqlite3.Error, ValueError):
                data["canary"] = {"error":"unavailable"}
        elif getattr(request.app.state, "canary_blocked", False):
            data["canary"] = {"error":"blocked"}
        if "policy_drift" in report:
            data["policy_drift"] = report["policy_drift"]
        if resources is not None:
            data["resource_lifecycle"] = resources.snapshot()
            cycle = data["resource_lifecycle"].get("memory", {}).get("retraining")
            if cycle is not None and (identity_policy(request).mode != "hmac" or not can_rollback(actor)):
                cycle.pop("ticket", None)
        return data

    @api.post("/commerce/rsi/retraining/rollback")
    async def rollback(body: RollbackInput, request: Request, response: Response):
        actor = await require_metrics_reader(request)
        if not can_rollback(actor):
            raise HTTPException(403, "缺少影子策略回滚权限")
        resources = getattr(request.app.state, "resources", None)
        memory = getattr(resources, "memory", None)
        if memory is None or not memory.rollback(body.ticket):
            raise HTTPException(409, "影子版本已变化，请刷新后复核")
        response.headers["Cache-Control"] = "no-store"
        return {"rolled_back": True, "published": False}

    @api.get("/commerce/rsi/experiments")
    async def experiments(request: Request, response: Response,
                          buyer_id: str = Query(default="pao-coder", min_length=1, max_length=128)):
        if not preview or identity_policy(request).mode == "hmac":
            await require_admin(request)
        else:
            await require_buyer(request, buyer_id)
        response.headers["Cache-Control"] = "no-store"
        def load():
            from app.application.harness.degradation_archive import latest
            from app.application.rsi_experiment import catalog
            archive = store().root
            result = asyncio.run(catalog(archive))
            from scripts.rsi_benchmark import latest as latest_benchmark
            benchmark = latest_benchmark(archive)
            if benchmark:
                result["benchmark"] = benchmark
            degradation = latest(archive)
            if degradation:
                result["degradation"] = degradation
            return result
        try:
            return await asyncio.to_thread(load)
        except (OSError, sqlite3.Error, ImportError) as exc:
            raise HTTPException(503, "长期实验暂时不可用") from exc

    @api.get("/commerce/rsi")
    async def dashboard(request: Request, response: Response,
                        buyer_id: str = Query(default="pao-coder", min_length=1, max_length=128)):
        can_review = False
        if not preview or identity_policy(request).mode == "hmac":
            can_review = authorized(await require_admin(request))
        else:
            await require_buyer(request, buyer_id)
        response.headers["Cache-Control"] = "no-store"
        try:
            result = await asyncio.to_thread(store().dashboard)
        except (OSError, sqlite3.Error, ImportError) as exc:
            raise HTTPException(503, "元优化报告暂时不可用") from exc
        return {**result, "canReview": can_review}

    @api.post("/commerce/rsi/draft-pair")
    async def draft_pair(body: DraftPairInput, request: Request, response: Response):
        actor = await require_admin(request)
        if not authorized(actor) or (preview and identity_policy(request).mode != "hmac"):
            raise HTTPException(403, "需要预审权限")
        response.headers["Cache-Control"] = "no-store"
        try:
            return await asyncio.to_thread(store().compare_draft, **body.model_dump())
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            raise HTTPException(409, "草稿已变化或缺少适用的对比任务") from exc
        except (OSError, sqlite3.Error, ImportError) as exc:
            raise HTTPException(503, "暂时无法读取对比材料") from exc

    @api.post("/commerce/rsi/reviews", status_code=201)
    async def review(body: ReviewInput, request: Request, response: Response):
        if preview and identity_policy(request).mode != "hmac":
            raise HTTPException(403, "本机演示模式只允许查看")
        actor = await require_admin(request)
        if not authorized(actor):
            raise HTTPException(403, "当前账号没有预审权限")
        response.headers["Cache-Control"] = "no-store"
        try:
            return await asyncio.to_thread(store().review, body.run, body.candidate, body.reason, actor)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, sqlite3.IntegrityError) as exc:
            raise HTTPException(409, "版本或预审状态已变化，请刷新后核对") from exc
        except (OSError, sqlite3.Error, ImportError) as exc:
            raise HTTPException(503, "预审存储暂时不可用") from exc
