# -*- coding: utf-8 -*-
"""product_search_tool

商品检索工具：结构化检索入参 → CatalogSearchUseCase → 商品卡 JSON。
MainAgent 单干与 SearchAgent 派发两条路径共用同一工具实例。
工厂模式注入 UseCase 与 EventBus，模型看到的只是工具入参与返回值结构。

注意：本模块不能用 `from __future__ import annotations`——
AgentScope 用 pydantic 从函数签名动态生成 JSON schema，字符串化注解会解析失败。
"""
import json
from typing import Optional

from agentscope.message import TextBlock, ToolResultState
from agentscope.tool import ToolChunk

from app.application.harness.loop_detector import DEFAULT_REPEAT_THRESHOLD
from app.application.harness.search_controller import Decision
from app.application.harness.agent_latency import observe_search
from app.application.harness.search_governance import begin_search
from app.application.harness.search_planner import plan_query
from copy import copy
from app.application.usecases.joint_selection import review_rewrite
from app.application.dialog_negotiation import policy
from app.application.shopping_task import bind_search
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.catalog.exchange_rate import ExchangeRateTable
from app.domain.shipping.tariff_schedule import TariffSchedule
from app.infrastructure.context import ShoppingContext
from app.infrastructure.context_usage import record_context_diagnostic
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.budget import remember_verified_result
from app.infrastructure.persistence.context_evidence import product_decision_view


_KNOWN_CATEGORIES = (
    "旅行装备",
    "户外运动",
    "数码配件",
    "家居生活",
    "美妆个护",
    "厨房餐饮",
    "办公学习",
    "母婴宠物",
)

_CATEGORY_ALIASES = {
    "旅行装备": ("行李箱", "旅行收纳", "颈枕", "眼罩", "旅行包"),
    "户外运动": ("露营灯", "登山杖", "露营凳", "户外"),
    "数码配件": ("耳机", "耳塞", "充电器", "扩展坞", "三脚架", "数码"),
    "家居生活": ("家居", "收纳盒", "收纳架", "茶具", "香器"),
    "美妆个护": ("美妆", "个护", "护肤", "化妆"),
    "厨房餐饮": ("厨房", "餐具", "餐盒", "厨具"),
    "办公学习": ("办公", "学习", "文具", "台灯"),
    "母婴宠物": ("母婴", "宠物", "婴儿"),
}


def _normalize_category(category: Optional[str], normalized_query: str) -> Optional[str]:
    """把模型给出的叶子类目收敛到目录一级类目；无法识别时不施加错误硬过滤。"""
    for known in _KNOWN_CATEGORIES:
        if category == known or (category and known in category):
            return known
    haystacks = [value for value in (category, normalized_query) if value]
    for known, aliases in _CATEGORY_ALIASES.items():
        if any(alias in value for value in haystacks for alias in aliases):
            return known
    return next((known for known in _KNOWN_CATEGORIES if known in normalized_query), None)


def build_product_search_tool(usecase: CatalogSearchUseCase, bus: TradeEventBus, evidence_store=None,
                              context_strategy="legacy", *, governance_enabled=False, planner_enabled=False,
                              controller_enabled=False, repeat_threshold=DEFAULT_REPEAT_THRESHOLD):
    planner_enabled = planner_enabled or controller_enabled

    async def product_search_tool(
        normalized_query: str = "",
        category: Optional[str] = None,
        ship_to: Optional[str] = None,
        top_k: int | str = 5,
        price_max_major: float | str | None = None,
        target_currency: str = "CNY",
        excluded_material_tags: list[str] | None = None,
        required_material_tags: list[str] | None = None,
        product_id: str | None = None,
        sku_id: str | None = None,
        sku_spec: str | None = None,
        product_type: str | None = None,
        max_weight_kg: float | str | None = None,
        preferred_product_type: str | None = None,
        prefer_lightweight: bool = False,
        price_scope: str = "unit",
        quantity: int | str = 1,
        compare_platforms: bool = False,
    ) -> ToolChunk:
        """检索跨境商品库（embedding+rerank 二阶段召回），返回 Top-K 商品卡 JSON。
        传入 ship_to 时商品卡自动内联 landed_price 到手价明细（小计+运费+关税，统一折算 target_currency），
        无需另行计算单件价格。已知商品或规格时直接传 product_id / sku_id，优先精确查询；
        两者同时传入时必须属于同一商品，未找到不能用相似商品替换。报价按同一规格的指定数量计算。

        Args:
            normalized_query (`str`):
                标准化检索词，保留品类词与关键属性词；精确 ID 查询时可以省略。
            category (`str | None`):
                品类槽位，可选，如"旅行装备"、"数码配件"。
            ship_to (`str | None`):
                收货国家二位码，可选，如 "CN"、"US"；传入后过滤不可送达商品并内联到手价。
            top_k (`int`):
                返回候选数量，默认 5。
            price_max_major (`float | None`):
                价格上限（target_currency 主单位），买家有预算硬约束时必传，由检索链路结构化过滤。
            price_scope (`str`):
                unit 为商品单价，subtotal 为同规格商品合计，landed 为含运费关税的估算到手总价（需要 ship_to）。
                预算口径有歧义时先询问买家，不得默认满足含运税预算。
            compare_platforms (`bool`):
                明确要同款跨平台报价时传 true、product_id 及 ship_to，按同一数量和币种独立核价。
                对应同一款式，不保证 SKU、保修或到货日相同。无可靠映射时不猜测。
            quantity (`int`):
                同规格购买件数，1 至 10000，默认 1。不同于推荐款数 top_k。
            target_currency (`str`):
                价格口径币种，默认 "CNY"。
            excluded_material_tags (`list[str] | None`):
                材质黑名单，如买家明确不要塑料时传 ["合成聚合物"]。
            required_material_tags (`list[str] | None`):
                材质白名单，如必须是金属时传 ["金属"]。
            product_id (`str | None`):
                精确商品 ID，如 "P1003"；与 sku_id 同时提供时必须匹配。
            sku_id (`str | None`):
                精确规格 ID，如 "P1003-S1"；优先于 product_id 和查询文字，保持当前规格。
            sku_spec (`str | None`):
                明确指定的规格文字，如“黑色 20L”；仅保留可售且同时满足规格和预算的 SKU。
            product_type (`str | None`):
                明确要购买的细分类型，如“背包”“颈枕”，作为硬过滤；与一级类目分开。
            max_weight_kg (`float | None`):
                明确重量上限，单位 kg；没有可靠重量的商品不能满足该硬约束。
            preferred_product_type (`str | None`):
                模糊类型偏好，仅调整排序，不排除其他类型。
            prefer_lightweight (`bool`):
                仅表达轻便偏好时为 true，优先已知较轻商品；不擅自指定重量上限。
        """
        # 模型有时会把数字参数当字符串传（实测 qwen3-max 传 "300"），
        # schema 层放宽为接受数字字符串，这里统一强转后再进检索链路。
        if isinstance(top_k, str):
            try:
                top_k = int(top_k)
            except ValueError:
                return ToolChunk(
                    content=[TextBlock(type="text", text=f"[error] top_k 非法：{top_k}")],
                    state=ToolResultState.ERROR,
                )
        if isinstance(price_max_major, str):
            try:
                price_max_major = float(price_max_major)
            except ValueError:
                return ToolChunk(
                    content=[TextBlock(type="text", text=f"[error] price_max_major 非法：{price_max_major}")],
                    state=ToolResultState.ERROR,
                )
        if isinstance(max_weight_kg, str):
            try:
                max_weight_kg = float(max_weight_kg)
            except ValueError:
                return ToolChunk(content=[TextBlock(type="text", text="[error] max_weight_kg 必须是数值")], state=ToolResultState.ERROR)
        snapshot_ctx = ShoppingContext.current()
        context_exclusions = list(snapshot_ctx.excluded_material_tags) if snapshot_ctx else []
        excluded_material_tags = list(
            dict.fromkeys([*context_exclusions, *(excluded_material_tags or [])]),
        )
        # ID 核验不能被查询文字中推测出的品类误过滤；显式品类约束仍保留。
        # 细分类型可以横跨一级类目，不能从“户外背包”等文字再推测错误的一级硬过滤。
        explicit_category = bool(category)
        category = _normalize_category(category, "" if product_id or sku_id or product_type else normalized_query)
        session_id = ShoppingContext.current_session_id()
        if isinstance(quantity, str) and quantity.isascii() and quantity.isdecimal() and len(quantity) <= 5:
            quantity = int(quantity)
        args = {
            "normalized_query": normalized_query,
            "quantity": quantity,
            "compare_platforms": compare_platforms,
            "price_scope": price_scope,
            "category": category,
            "ship_to": ship_to,
            "top_k": top_k,
            "price_max_major": price_max_major,
            "target_currency": target_currency,
            "excluded_material_tags": excluded_material_tags or [],
            "required_material_tags": required_material_tags or [],
            "product_id": product_id,
            "sku_id": sku_id,
            "sku_spec": sku_spec,
            "product_type": product_type,
            "max_weight_kg": max_weight_kg,
            "preferred_product_type": preferred_product_type,
            "prefer_lightweight": prefer_lightweight,
        }
        def reject(error, metadata):
            bus.publish(session_id, "tool.result", {"tool": "product_search_tool", "error": error, **metadata})
            return ToolChunk(content=[TextBlock(type="text", text=f"[error] {error}")], state=ToolResultState.ERROR)

        # 仅空白排序偏好等同未填，未知非空类型和所有硬约束仍交由规格校验。
        empty_preference = (controller_enabled and isinstance(preferred_product_type, str)
                            and not preferred_product_type.strip())
        try:
            # 即使未启用检索规划也执行当前买家明确指定的预算，不能因模型漏填而退回单价。
            active = begin_search(snapshot_ctx, usecase)
            if snapshot_ctx and snapshot_ctx.shopping_task:
                bind_search(snapshot_ctx.shopping_task, args, exclusions=context_exclusions)
            elif active and active.turn.planner.owner == active.scope[1:3]:
                args.update(active.turn.planner.price_conditions(args))
            if args["ship_to"] and args["ship_to"] not in TariffSchedule(ExchangeRateTable()).supported_destinations():
                raise ValueError(f"暂不支持的目的国：{ship_to}")
            spec = ProductSearchSpec(**({**args, "preferred_product_type": None} if empty_preference else args))
        except ValueError as err:
            bus.publish(session_id, "tool.invoke", {"tool": "product_search_tool", "args": args})
            return reject(str(err), {})

        run = begin_search(snapshot_ctx, usecase) if governance_enabled or planner_enabled else None
        controller = run.turn.controller if controller_enabled and run else None
        decision = None
        plan = None
        metadata = {}
        try:
            if controller_enabled:
                decision = (controller.reserve(run.scope, spec, empty_preference=empty_preference)
                            if controller else Decision(spec, "missing_scope"))
                spec = decision.spec
                args.update({name: getattr(spec, name) for name in decision.corrected})
                metadata["search_decision"] = decision.diagnostic()
                record_context_diagnostic({"type": "search_decision", **metadata["search_decision"]})
            bus.publish(session_id, "tool.invoke", {"tool": "product_search_tool", "args": args, **metadata})
            if decision and decision.error:
                if run:
                    observe_search(run.scope, spec, rejection=decision.reason)
                return reject(decision.error, metadata)
            planned = plan_query(spec) if run and planner_enabled else spec
            trusted = active.turn if active and active.turn.planner.owner == active.scope[1:3] else None
            checked = planned
            verify_kind = None
            try:
                if trusted and trusted.category_question:
                    result = dict(hits=[], total_candidates=0, recall_strategy="joint_selection",
                                  rerank_applied=False, recovery=trusted.category_question)
                    chunk, plan = await present(result, args, spec, planned, snapshot_ctx, session_id, run, metadata)
                    return chunk
                if trusted and trusted.original and isinstance(usecase, CatalogSearchUseCase):
                    checked, verify_kind, review = review_rewrite(
                        usecase, planned, trusted.original, snapshot_ctx.shopping_task or {}, explicit_category)
                    if review:
                        metadata["rewrite_review"] = review
                feedback = (policy(snapshot_ctx.shopping_task, snapshot_ctx.buyer_id)
                            if snapshot_ctx and snapshot_ctx.shopping_task else None)
                if feedback:
                    # 共享检索服务不能携带其他买家的反馈，也不能复用未经本轮过滤的结果。
                    scoped = copy(usecase)
                    scoped.feedback = feedback
                    result = await scoped.execute(checked)
                    if "filtered_out" in result:
                        result["filtered_out"] = [row for row in result["filtered_out"]
                                                  if row.get("reason") != "buyer_skipped"]
                else:
                    result = (await usecase.execute(checked, reuse=run)
                              if run and governance_enabled else await usecase.execute(checked))
                if verify_kind and any(h.get("product_type") != verify_kind for h in result["hits"]):
                    result = dict(hits=[], total_candidates=0, recall_strategy="rewrite_conflict",
                                  rerank_applied=False, recovery=dict(status="confirm_intent", field="query",
                                  reasons=["rewrite_conflict"], message="检索结果与原需求品类不一致，请核对品名。"))
                if trusted:
                    if trusted.category_question:
                        # 并行工具可能在另一请求要求澄清之后完成，不能覆盖待选方向。
                        result = dict(hits=[], total_candidates=0, recall_strategy="joint_selection",
                                      rerank_applied=False, recovery=trusted.category_question)
                    elif (result.get("recovery") or {}).get("status") == "choose_category":
                        trusted.category_question = result["recovery"]
            except ValueError as err:
                return reject(str(err), metadata)
            chunk, plan = await present(result, args, spec, planned, snapshot_ctx, session_id, run, metadata)
            from app.application.harness.graceful_degradation import current_reply
            graceful = current_reply()
            if graceful:
                graceful.accept(spec, result, plan)
            if run:
                observe_search(run.scope, spec, plan=plan, result=result)
            return chunk
        finally:
            if controller and decision:
                controller.finish(decision, plan)

    async def present(result, args, spec, planned, snapshot_ctx, session_id, run, metadata):
        task = getattr(snapshot_ctx, "shopping_task", None)
        if task and task.get("taskId"):
            result = {**result, "taskId": task["taskId"], "evidenceRevision": task["evidenceRevision"],
                      "preview": bool(task.get("preview"))}
        result["query_conditions"] = args
        result.update(metadata)
        if planned != spec:
            result["effective_query"] = planned.normalized_query
        from datetime import datetime, timezone
        result["observed_at"] = datetime.now(timezone.utc).isoformat()
        for card in [*result["hits"], *result.get("pending", [])]:
            if recommendation := card.get("recommendation"):
                recommendation.update(task_revision=result.get("evidenceRevision"), observed_at=result["observed_at"])
        remember_verified_result("products", result)
        if evidence_store is not None and snapshot_ctx is not None:
            result["result_ref"] = await evidence_store.save(snapshot_ctx.buyer_id, session_id, "products", result)
        stats = run.observe(spec, result, repeat_threshold) if run and governance_enabled else None
        if stats:
            record_context_diagnostic({"type": "search_governance", **stats})
        from app.infrastructure.context_products import business_view, product_page, token_estimate
        # 全量排名轨迹和待核实商品仅归档及展示，不能变成模型的可推荐编号。
        model_result = {k: v for k, v in result.items() if k not in {"pending", "rank_trace"}}
        # 分项解释与时间戳属于当前卡片，模型按原始规格、报价和排序判断，避免重复注入。
        if any("recommendation" in hit for hit in result["hits"]):
            model_result["hits"] = [{k: v for k, v in hit.items() if k != "recommendation"}
                                    for hit in result["hits"]]
        if result.get("pending"):
            model_result["pending_count"] = len(result["pending"])
        view = product_decision_view(model_result) if context_strategy == "legacy" else business_view(model_result)
        if context_strategy != "legacy" and token_estimate(view) > 12000:
            if not result.get("result_ref"):
                raise RuntimeError("大型商品结果未归档，不能安全分页")
            view = {**product_page(result, token_limit=12000), "query_conditions": args, "observed_at": result["observed_at"]}
        plan = None
        if planner_enabled and run and run.turn.active:
            plan = run.turn.planner.assess(run.scope, spec, result, view, expanded=planned != spec)
            view.setdefault("recall_strategy", result["recall_strategy"])
            view["search_plan"] = plan
            record_context_diagnostic({"type": "search_plan", **plan})
        bus.publish(
            session_id,
            "tool.result",
            {
                "tool": "product_search_tool",
                "hit_count": len(result["hits"]),
                "recall_strategy": result["recall_strategy"],
                "total_candidates": result["total_candidates"],
                "rerank_applied": result["rerank_applied"],
                # 商品卡随事件下发，前端无需再调接口即可渲染（含 landed_price 到手价）
                "hits": result["hits"],
                **{k: result[k] for k in ("pending", "relaxations") if k in result},
                "query_conditions": {"product_type": spec.product_type or spec.intent.named_kind or spec.intent.kind,
                                     "category": spec.category},
                **metadata,
                **({"search_governance": stats} if stats else {}),
                **({"search_plan": plan} if plan else {}),
                **({"result_ref": result["result_ref"]} if "result_ref" in result else {}),
                **({"recovery": result["recovery"]} if "recovery" in result else {}),
                **({"filtered_out": result["filtered_out"]} if "filtered_out" in result else {}),
            },
        )
        if stats and stats["relation"] != "verification":
            # 排名分数仅供诊断。移出模型视图后，已有分层上下文能共享换词后相同的业务字段。
            # 完整卡片仍按本次观测单独归档、下发，不跳过取证，不裁掉规格和报价。
            if "result_ref" in result:
                for hit in view["hits"]:
                    hit.pop("score", None)
                view.pop("retrieval_diagnostics", None)
            if not plan and stats["converge"]:
                view["search_guidance"] = (
                    "相同条件下多次检索未发现新结果。请停止同义改写，依据已有证据回答或澄清缺失条件。"
                    "不得放宽买家的硬约束，交易前仍需核验。"
                )
            elif not plan and len(view["hits"]) >= 3:
                view["search_guidance"] = (
                    "如已有至少三款满足买家要求，请直接比较，无需为凑满返回数量继续改写。"
                )
            encoded = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
        else:
            encoded = json.dumps(view, ensure_ascii=False)
        return ToolChunk(
            content=[TextBlock(type="text", text=encoded)],
            state=ToolResultState.SUCCESS,
        ), plan

    if planner_enabled:
        product_search_tool.__doc__ = product_search_tool.__doc__.replace(
            "Args:",
            "明确类型请传 product_type，纯类型词自动包含目录别名。按 search_plan 选择下一步，"
            "positions 为本批可比较款的序号（从1开始）。只在 expand 时同义补搜一次。"
            "买家硬约束、精确核验和交易确认优先。\n\n        Args:",
        )
    return product_search_tool
