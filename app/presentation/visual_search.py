"""仅接收本地匹配的示意图编号，不接收图片、像素、特征向量或 URL。"""
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictInt

from app.application.usecases.catalog_negotiation import Feedback

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.application.usecases.visual_catalog import FAMILIES
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.presentation.confirmations import BudgetTerms, confirmation_error
from app.presentation.identity import require_buyer, require_session
from app.application.dialog_negotiation import policy
from app.application.shopping_task import bind_search
from app.presentation.product_media import media_manifest


class SearchFeedback(BaseModel, extra="forbid"):
    skipped: list[Annotated[str, Field(pattern="^[0-9a-f]{64}$")]] = Field(default_factory=list, max_length=20)
    fixed_budget: bool = Field(default=False, strict=True)


class VisualRequest(BudgetTerms):
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    category_choice: str | None = Field(default=None, min_length=1, max_length=48)
    feedback: SearchFeedback | None = None
    query: str = Field(default="", max_length=180)
    flexible_spec: bool = Field(default=False, strict=True)
    choice: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    asset: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9-]{1,40}$")
    media_version: str | None = Field(default=None, max_length=40)
    ship_to: str | None = Field(default=None, pattern="^[A-Z]{2}$")
    quantity: StrictInt = Field(default=1, ge=1, le=10000)
    sku_spec: str | None = Field(default=None, min_length=1, max_length=80)
    price_scope: Literal["unit", "subtotal", "landed"] = "unit"


def register_visual_routes(api: FastAPI, repository):
    @api.post("/commerce/catalog/visual-search")
    async def search(request: Request, body: VisualRequest, buyer_id: str = Query(min_length=1)):
        await require_buyer(request, buyer_id)
        if body.price_scope == "landed" and not body.ship_to:
            raise confirmation_error(ValueError("核算含运税到手价需要配送地区，请先选择配送地区"))
        query = body.query.strip()
        asset = body.asset
        if body.category_choice and (asset or not query or body.choice or body.flexible_spec):
            raise confirmation_error(ValueError("请选择原文字检索中的品类"))
        if body.choice and (asset or not query):
            raise confirmation_error(ValueError("请重新发起文字检索后选择方案"))
        try:
            manifest = media_manifest() if asset else None
        except (OSError, ValueError):
            manifest = None
        current = bool(manifest and body.media_version == manifest.get("version")
                       and asset in manifest["assets"] and asset in manifest["products"].values())
        if not current and not query:
            return dict(hits=[], total_candidates=0, mode="need_text", reason="no_reference")
        feedback = None
        if body.feedback:
            if asset or not query:
                raise confirmation_error(ValueError("请仅在文字检索中提交选购反馈"))
            feedback = Feedback(buyer_id, frozenset(body.feedback.skipped), body.feedback.fixed_budget)
        task = None
        if body.session_id:
            await require_session(request, buyer_id, body.session_id)
            journal = getattr(request.app.state, "delivery_journal", None)
            if journal is None:
                raise HTTPException(503, "任务日志不可用")
            selection = await journal.selection(body.session_id, buyer_id)
            if selection:
                _, task = selection
                if body.choice or body.flexible_spec:
                    raise confirmation_error(ValueError("请在原任务中确认条件变更"))
                active = policy(task, buyer_id)
                if active:
                    feedback = Feedback(buyer_id, active.skipped | (feedback.skipped if feedback else frozenset()),
                                        True, active.brands, active.rejected_ids)
        repo = repository()
        engine = CatalogSearchUseCase(repo, feedback=feedback, reranker=getattr(repo, "catalog_reranker", None))

        def with_feedback(data):
            if feedback:
                data["skip_tokens"] = {
                    hit["product_id"]: feedback.token(hit.get("canonical_product_id"), hit["product_id"])
                    for hit in data["hits"]
                }
            return data

        try:
            terms = body.model_dump(exclude={"category_choice", "query", "asset", "media_version", "choice", "flexible_spec", "feedback", "session_id"})
            if task:
                terms.update(product_id=None, sku_id=None, normalized_query=query,
                             required_material_tags=[], excluded_material_tags=[])
                bind_search(task, terms)
                query = terms.pop("normalized_query")
                for key in ("ship_to", "price_scope", "quantity", "price_max_major"):
                    if key in body.model_fields_set and getattr(body, key) is not None and terms[key] != getattr(body, key):
                        raise ValueError("与当前选购条件冲突，请在聊天中修改或新建独立任务")
            if current:
                kind = FAMILIES.get(asset)
                ids = [pid for pid, name in manifest["products"].items() if name == asset]
                spec = ProductSearchSpec(normalized_query=query or kind or "图片参考", **terms)
                if not query or not spec.exact_identifiers():
                    result = await engine.visual_candidates(spec, ids, asset, kind, query)
                    if result is not None:
                        return result
                reason = "text_priority"
            else:
                reason = "no_reference" if asset else "text_only"
            original = ProductSearchSpec(normalized_query=query, **terms)
            if body.category_choice:
                return with_feedback(dict(await engine.execute(original, selected_kind=body.category_choice),
                                          mode="text", reason="category_choice"))
            if asset:
                return dict(await engine.execute(original), mode="text", reason=reason)
            if task:
                return with_feedback(dict(await engine.execute(original), mode="text", reason=reason))
            offers = []
            result = await engine.execute(original, proposals=offers, flexible_spec=body.flexible_spec)
            previews = [o.preview(buyer_id, original, body.flexible_spec, feedback) for o in offers]
            if body.choice:
                for preview, offer in zip(previews, offers, strict=True):
                    if preview["choice"] != body.choice:
                        continue
                    # 再走精确规格查询。任何价格、可售资格或商品变动都不能替换成别款。
                    fresh = await engine.execute(offer.query)
                    if (len(fresh["hits"]) == 1 and
                            fresh["hits"][0]["pricing"]["quote_id"] == offer.quote["quote_id"]):
                        return with_feedback(dict(fresh, mode="text", reason="negotiated", accepted=preview))
                return dict(hits=[], total_candidates=0, mode="text", reason="stale_choice",
                            recovery=dict(field="query", message="条件或报价已变化，请重新检索并选择。"))
            if previews:
                result["proposals"] = previews
            if feedback and not previews and not result["hits"] and (feedback.skipped or feedback.fixed_budget):
                recovery = result.setdefault("recovery", {})
                if recovery.get("catalog_checked"):
                    recovery.update(field="query", message="当前条件下没有其他合适商品。可补充需求或清除本轮反馈后再查。")
            return with_feedback(dict(result, mode="text", reason=reason))
        except ValueError as exc:
            raise confirmation_error(exc) from exc
