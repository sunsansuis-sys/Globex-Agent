# -*- coding: utf-8 -*-
"""CatalogSearchUseCase

商品检索核心 UseCase，对齐参考实现五步流程：
    1. EmbeddingClient 把 normalized_query 向量化
    2. ProductVectorIndex.search(top_n) 拿候选 product_id（Qdrant，COSINE）
    3. ProductRepository.find_by_ids 还原 Product 聚合
    4. Reranker 精排取 top_k；失败/未配置降级按向量分排序（rerank_applied=false）
    5. 组装商品卡 JSON；命中 ship_to 时内联到手价（小计+运费+关税，统一目标币种）

降级链（recall_strategy 如实标注）：
    embedding_rerank → embedding_only → keyword_2gram（embedding 服务异常时兜底）

计价收敛设计：到手价在检索链路内联计算（TariffSchedule 规则内核），
不给 Agent 单独暴露比价/运费工具，减少不必要的工具调用轮次。

过滤可观测：被 ship_to / price_max_major 硬约束挡掉的候选以 filtered_out 摘要回传，
让模型能区分"库里没有这个商品"与"有但不满足约束"，不致于给出误导性结论。
"""
from __future__ import annotations

import asyncio
import os
from copy import copy

from app.application.usecases.recommendation import Ranking, apparel_terms, incomplete_spec, quote_gap
import logging
import re
import math
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

from app.application.harness.search_governance import SearchRun
from app.application.usecases.search_recovery import explain
from app.application.usecases.joint_selection import joint_eligible, joint_search
from app.application.usecases.catalog_negotiation import Feedback, propose
from app.domain.catalog.exchange_rate import ExchangeRateTable
from app.domain.catalog.ports.product_repository import ProductRepository
from app.domain.catalog.ports.retrieval_ports import (
    EmbeddingClient,
    ProductVectorIndex,
    Reranker,
)
from app.domain.catalog.product import Product
from app.domain.catalog.requirements import check as check_requirements
from app.domain.catalog.product_attributes import (
    is_accessory, allows_profile_match, KNOWN_PRODUCT_TYPES, product_type_aliases, normalize_product_type,
)
from app.domain.catalog.facts import can_compare, evidence, known_dimensions, signature
from app.infrastructure.retrieval.bm25 import terms
from app.domain.catalog.sku import Sku
from app.domain.catalog.sku_quote import estimate
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.shipping.tariff_schedule import TariffSchedule
from app.application.usecases.product_media import product_media
from app.infrastructure.latency_budget import LatencyBudgetExpired, timed
from app.infrastructure.loop_health import read_only
from app.infrastructure.parallel_reads import enabled as parallel_enabled, observe_catalog, read_pair
from app.infrastructure.retrieval.bm25 import bm25_rank, field_weighted_bm25_rank, reciprocal_rank_fusion

logger = logging.getLogger(__name__)

# 一阶段召回候选数（> top_k，给精排留空间）
_RECALL_TOP_N = 8

# 被硬约束挡掉的候选回传条数上限（只回摘要，避免上下文膨胀）
_FILTERED_OUT_LIMIT = 3


@dataclass(frozen=True)
class ProductCard:
    product_id: str
    title: str
    brand: str
    category: str
    origin_country: str
    price_major: float
    currency: str
    source_price_major: float
    source_currency: str
    highlights: list[str]
    skus: list[dict]
    score: float
    landed_price: Optional[dict]  # ship_to 命中时的到手价明细，未命中为 None
    source_platform: str
    canonical_product_id: str
    material_tags: list[str]
    weight_kg: float
    # 仅扩展展示投影，已有检索与报价字段保持兼容。
    description: str = ""
    rating_summary: dict[str, float | int] | None = None
    rating_is_live: bool = False  # 当前目录是评测快照，评分不来自实时平台查询。
    ships_to: list[str] = field(default_factory=list)
    dimensions_cm: dict[str, float] = field(default_factory=dict)
    updated_at: str = ""
    default_sku_id: str = ""
    image_url: str | None = None
    image_kind: str = "placeholder"
    image_alt: str = "暂无商品图片"
    source_language: str = ""
    source_locale: str = ""
    data_provenance: str = ""
    product_type: str | None = None
    known_weight_kg: float | None = None
    eligible_sku_ids: list[str] = field(default_factory=list)
    pricing: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        card = {
            "product_id": self.product_id,
            "title": self.title,
            "brand": self.brand,
            "category": self.category,
            "origin_country": self.origin_country,
            "price_major": self.price_major,
            "currency": self.currency,
            "source_price_major": self.source_price_major,
            "source_currency": self.source_currency,
            "highlights": self.highlights,
            "skus": self.skus,
            "score": round(self.score, 4),
            "source_platform": self.source_platform,
            "canonical_product_id": self.canonical_product_id,
            "material_tags": self.material_tags,
            "weight_kg": self.weight_kg,
            "description": self.description,
            "rating_summary": self.rating_summary,
            "rating_is_live": self.rating_is_live,
            "ships_to": self.ships_to,
            "dimensions_cm": self.dimensions_cm,
            "updated_at": self.updated_at,
            "default_sku_id": self.default_sku_id,
            "image_url": self.image_url,
            "image_kind": self.image_kind,
            "image_alt": self.image_alt,
            "product_type": self.product_type,
            "known_weight_kg": self.known_weight_kg,
            "eligible_sku_ids": self.eligible_sku_ids,
            "pricing": self.pricing,
            "evidence": self.evidence,
        }
        if self.landed_price is not None:
            card["landed_price"] = self.landed_price
        if self.source_language:
            card.update(source_language=self.source_language, source_locale=self.source_locale)
        if self.data_provenance:
            card["data_provenance"] = self.data_provenance
        return card


def tokenize(text: str) -> set[str]:
    """极简分词：空格切词 + 中文连续段落的 2-gram（关键词降级召回用）。"""
    terms: set[str] = set()
    for chunk in text.lower().split():
        terms.add(chunk)
        # 对含 CJK 的 chunk 补 2-gram，缓解中文无空格问题
        if any("\u4e00" <= ch <= "\u9fff" for ch in chunk) and len(chunk) >= 2:
            terms.update(chunk[i : i + 2] for i in range(len(chunk) - 1))
    return terms


class CatalogSearchUseCase:
    def __init__(
        self,
        product_repo: ProductRepository,
        embedder: Optional[EmbeddingClient] = None,
        vector_index: Optional[ProductVectorIndex] = None,
        reranker: Optional[Reranker] = None,
        tariff_schedule: Optional[TariffSchedule] = None,
        hybrid_enabled: bool = False,
        hybrid_lexical_weight: float = 1.0,
        hybrid_vector_weight: float = 1.0,
        recall_candidates: int = 32,
        capture_retrieval_stages: bool = False,
        field_lexical_enabled: bool = False,
        field_weights: dict[str, float] | None = None,
        min_relevance_score: float | None = None,
        relevance_score_kind: str | None = None,
        catalog_profiles_enabled: bool = True,
        feedback: Feedback | None = None,
    ) -> None:
        # 仅评测主动开启；记录混合检索的实际阶段，不改变排序或向模型增加字段。
        self.feedback = feedback
        self._ranking = None
        self._capture_retrieval_stages = capture_retrieval_stages
        self._catalog_profiles_enabled = catalog_profiles_enabled
        self._hybrid_enabled = hybrid_enabled or field_lexical_enabled
        self._field_lexical_enabled = field_lexical_enabled
        self._field_weights = field_weights
        if field_lexical_enabled:
            field_weighted_bm25_rank("", [], field_weights=field_weights)
        if min_relevance_score is not None:
            if type(min_relevance_score) not in (int, float) or not math.isfinite(min_relevance_score):
                raise ValueError("相关性阈值必须是有限数")
            if relevance_score_kind not in {"embedding", "reranker", "keyword", "bm25", "field_bm25"}:
                raise ValueError("相关性阈值必须绑定实际评分类型，不能跨模型或 RRF 分数复用")
        self._min_relevance_score = min_relevance_score
        self._relevance_score_kind = relevance_score_kind
        self._fusion_weights = (hybrid_lexical_weight, hybrid_vector_weight)
        reciprocal_rank_fusion([], [], weights=self._fusion_weights)
        if type(recall_candidates) is not int or not 8 <= recall_candidates <= 256:
            raise ValueError("recall_candidates 须为 8 到 256 的整数")
        self._recall_candidates = recall_candidates
        self._product_repo = product_repo
        self._embedder = embedder
        self._vector_index = vector_index
        self._reranker = reranker
        self._tariff = tariff_schedule or TariffSchedule(rates=ExchangeRateTable())

    async def _profile(self, spec, diagnostics):
        ranking = None
        dense = getattr(self._product_repo, "dense_catalog", None)
        # 已明确传入品类和额外用途时，只在该品类内精排，不让模型修改指定品类。
        within_type = (spec.product_type and getattr(dense, "item_vectors", None) is not None
                       and not normalize_product_type(spec.normalized_query)
                       and not spec.intent.accessory and not spec.intent.excluded
                       and not spec.sku_spec and not any(self._selection(spec)))
        if (not self._catalog_profiles_enabled or self._min_relevance_score is not None
                or (not within_type and (spec.intent.kind or spec.intent.excluded or spec.product_type
                    or spec.category or spec.preferred_product_type or spec.sku_spec
                    or not allows_profile_match(spec.normalized_query) or any(self._selection(spec))))):
            return None, ranking
        # 相似度与领先差不作概率或商品事实。
        if dense is not None:
            try:
                with timed("search", "embedding"):
                    async with asyncio.timeout(5):
                        prediction = await dense.match(spec.normalized_query)
                if within_type:
                    diagnostics["semantic_recall"] = "within_type"
                    return spec.product_type, prediction.ranking
                diagnostics["semantic_recall"] = "matched" if prediction.kind else "abstained"
                diagnostics["semantic_score"] = round(prediction.score, 4)
                diagnostics["semantic_gap"] = round(prediction.gap, 4)
                ranking = prediction.ranking
                if prediction.kind:
                    diagnostics["semantic_kind"] = prediction.kind
                    diagnostics["catalog_profile"] = "semantic"
                    return prediction.kind, ranking
            except LatencyBudgetExpired:
                raise
            except Exception as err:
                logger.warning("本地语义召回不可用：%s", type(err).__name__)
                diagnostics["semantic_recall"] = "unavailable"
                if within_type:
                    return None, None
        index = getattr(self._product_repo, "catalog_profiles", None)
        if index is None:
            return None, ranking
        try:
            match = await read_only("keyword", lambda: index.match(spec.normalized_query), size=index.size)
            diagnostics["catalog_profile"] = match.status
            if match.kind:
                diagnostics["profile_support"] = match.support
            return match.kind, ranking
        except LatencyBudgetExpired:
            raise
        except Exception as err:
            logger.warning("目录用途索引不可用：%s", type(err).__name__)
            diagnostics["catalog_profile"] = "unavailable"
            return None, ranking

    @staticmethod
    def _rank_items(scored, profile, ranking, diagnostics):
        if ranking is None or not scored:
            return scored
        ranked = ranking.rank(scored, profile)
        diagnostics.update(item_ranker=getattr(ranking, "provider", "bge_m3"), score_kind="item_similarity",
                           rerank_status="success", item_candidates=len(scored),
                           item_rejected=len(scored) - len(ranked))
        diagnostics["low_relevance_removed"] += len(scored) - len(ranked)
        return ranked

    @staticmethod
    def _profile_evidence(result, kind):
        status = result["retrieval_diagnostics"].get("catalog_profile")
        for card in result["hits"]:
            if result["retrieval_diagnostics"].get("item_ranker"):
                card["evidence"]["item_ranking"] = ("api_semantic" if result["retrieval_diagnostics"]["item_ranker"] == "embedding_api" else "local_semantic")
            if card["evidence"]["basis"] != "candidate":
                continue
            if kind and card["product_type"] == kind:
                card["evidence"]["catalog_profile"] = "semantic" if status == "semantic" else "matched"
            elif status in {"ambiguous", "insufficient"}:
                card["evidence"]["catalog_profile"] = status

    async def execute(self, spec: ProductSearchSpec, *, reuse: SearchRun | None = None,
                      proposals=None, flexible_spec=False, selected_kind=None) -> dict:
        engine = self
        if os.getenv("GLOBEX_RECOMMENDATION_EVIDENCE") == "1":
            engine = copy(self)
            engine._ranking = Ranking()
            spec = apparel_terms(spec)
        result = await engine._search(spec, reuse, proposals, flexible_spec, selected_kind)
        return engine._ranking.finish(engine, result, spec) if engine._ranking else result

    async def _search(self, spec, reuse, proposals, flexible_spec, selected_kind):
        # 稳定实体 ID 直接核对权威目录，不能用向量 top-N 判断商品是否存在。
        # 结构化标识优先；旧查询文字中的 ID 仍兼容，显式 ID 未命中不能退回模糊检索。
        if selected_kind and (spec.exact_identifiers() or spec.compare_platforms):
            raise ValueError("精确编号检索不能沿用品类选择")
        if spec.price_scope == "landed" and not spec.ship_to:
            raise ValueError("核算含运税到手价需要配送地区，请先向买家确认")
        if spec.compare_platforms:
            return explain(await self._platform_offers(spec))
        identifiers = spec.exact_identifiers()
        if identifiers:
            return explain(await self._execute_exact_ids(spec, identifiers))
        from app.domain.catalog.apparel_language import apparel_query
        localized = apparel_query(spec.normalized_query)
        if localized != spec.normalized_query:
            from dataclasses import replace
            spec = replace(spec, normalized_query=localized)
        kind = spec.product_type or spec.intent.named_kind
        if spec.intent.named_kind == "笔记本电脑" and not spec.product_type:
            from dataclasses import replace
            spec = replace(spec, product_type=spec.intent.named_kind)
        label = spec.normalized_query.strip()
        # 明确且独立的品名不应混入只在描述中提及它的其他商品。仅作用于本地精排通道。
        dense = getattr(self._product_repo, "dense_catalog", None)
        if (getattr(dense, "item_vectors", None) is not None and not spec.product_type
                and self._catalog_profiles_enabled and self._min_relevance_score is None
                and spec.intent.named_kind and normalize_product_type(label) == spec.intent.named_kind
                and not spec.intent.accessory and not any(self._selection(spec))):
            from dataclasses import replace
            spec = replace(spec, product_type=spec.intent.named_kind)
        if not kind and label in KNOWN_PRODUCT_TYPES and product_type_aliases(label):
            # 标准名可能有多义（如纸质笔记本和电脑），先确认用途，不用相邻词命中凑结果。
            example = product_type_aliases(label)[0]
            return dict(hits=[], total_candidates=0, recall_strategy="clarify_type",
                        rerank_applied=False, retrieval_diagnostics={},
                        recovery=dict(status="needs_input", field="query", reasons=["ambiguous_type"],
                                      message=f"请确认要找的是「{example}」吗？可输入具体品名或补充用途。"))
        if spec.product_type and (spec.product_type in spec.intent.excluded or
                                  spec.intent.named_kind and spec.intent.named_kind != spec.product_type):
            return explain(dict(hits=[], total_candidates=0, recall_strategy="constraint_conflict",
                                rerank_applied=False, retrieval_diagnostics={}), ["type_conflict"])
        from app.domain.catalog.product_attributes import APPAREL, browse_apparel
        if kind in APPAREL - {"外套", "连帽卫衣"} and not spec.intent.accessory and not selected_kind and self._min_relevance_score is None:
            return await self._check_catalog(dict(hits=[], total_candidates=0, recall_strategy="apparel_type",
                rerank_applied=False, retrieval_diagnostics={}), spec, kind, proposals, flexible_spec)
        if not kind and not selected_kind and self._min_relevance_score is None and (browse_apparel(label) or (not label and spec.category == "服装鞋帽")):
            products = await self._product_repo.list_all()
            def browse():
                eligible = [(0., item) for item in products if item.category == "服装鞋帽"
                            and item.effective_product_type in APPAREL and not self._check_candidate(item, spec)]
                return self._rank_preferences_and_deduplicate(eligible, spec)
            matches = await read_only("keyword", browse, size=len(products))
            distinct = {}
            for _, item in matches:
                distinct.setdefault(item.effective_product_type, item)
            cards = [self._to_card(0., item, spec).to_dict() for item in list(distinct.values())[:spec.top_k]]
            return explain(dict(hits=cards, total_candidates=len(matches), recall_strategy="apparel_browse",
                                rerank_applied=False, retrieval_diagnostics={"distinct_types": len(distinct)}), checked=True)
        if joint_eligible(self, spec):
            result = await joint_search(self, spec, reuse, selected_kind)
            if result.get("recovery") or selected_kind:
                return result if result["hits"] or result.get("recovery") else explain(result, ["unconfirmed_use"])
        else:
            if selected_kind:
                raise ValueError("原品类选择已失效，请重新检索")
            result = (await self._execute_hybrid(spec, reuse) if self._hybrid_enabled
                      else await self._execute_standard(spec, reuse))
        diagnostics = result["retrieval_diagnostics"]
        diagnostics.setdefault("decision", "explicit" if spec.product_type else
                               diagnostics.get("semantic_recall", "lexical"))
        if diagnostics.get("semantic_recall") == "matched" and not spec.intent.kind:
            from app.application.usecases.joint_selection import incompatible_object
            recovery = incompatible_object(spec, diagnostics.get("semantic_kind"),
                                           [p["title"] for p in result["hits"]])
            if recovery:
                diagnostics.update(decision="clarify", withheld=len(result["hits"]))
                return dict(result, hits=[], total_candidates=0, recovery=recovery)
        if (diagnostics.get("semantic_recall") == "abstained" and not spec.intent.kind
                and not spec.product_type and diagnostics.get("item_ranker") and diagnostics.get("catalog_profile") == "insufficient"
                and result["hits"] and not any(self._selection(spec))):
            diagnostics.update(decision="clarify", withheld=len(result["hits"]))
            result.update(hits=[], total_candidates=0, recovery=dict(status="confirm_intent", field="query",
                          reasons=["low_relevance"], message="目前无法确定你要找的商品类型，请补充品名或用途。"))
            self._explain_shortfall(result, spec, diagnostics)
            return result
        if result["hits"]:
            # 模型弃权时仍允许词法证据，但不能把弱候选当作已核实的推荐。
            if (diagnostics.get("semantic_recall") == "abstained"
                    and not any(card["evidence"].get("catalog_profile") == "matched" for card in result["hits"])):
                result["recovery"] = dict(status="confirm_intent", field="query", reasons=["low_relevance"],
                                          message="用途匹配依据不足，以下仅为文字候选。请补充品名或型号再确认。")
            return result
        # 完整品牌商品名可以定位目录条目，但标题不能充当型号或 SKU 参数证据。
        # 只在参数缺证时回显原条目，不放行冲突、额外要求或其他硬约束。
        if not self._ranking and spec.requirements and any(r["reason"] == "requirement_unknown" and r["title"] == label
                                     for r in result.get("filtered_out", [])):
            reference = await self._title_reference(spec, label)
            if reference:
                return reference
        # 仅跨目录复核明确的品类，不能绕过已校准的评分门槛，也不对精确编号或配件扩搜。
        if diagnostics.get("item_rejected"):
            return explain(result, ["unconfirmed_use"])
        if not kind or self._min_relevance_score is not None or spec.intent.accessory:
            return explain(result)
        return await self._check_catalog(result, spec, kind, proposals, flexible_spec)

    async def _title_reference(self, spec, label):
        from dataclasses import replace

        matches = [p for p in await self._product_repo.list_all()
                   if p.title == label and p.brand.strip() and label.startswith(p.brand.strip() + " ")]
        if len(matches) != 1:
            return None
        product = matches[0]
        if product.mapping_conflict or any(
                check_requirements(product, sku, spec.requirements) != "requirement_unknown"
                for sku in product.skus if sku.stock > 0):
            return None
        # 只替换用来定位商品的完整标题，继续按显式槽位筛查同一 SKU。
        lookup = replace(spec, normalized_query=product.product_id)
        result = await self._execute_exact_ids(lookup, [product.product_id])
        if not result["hits"]:
            return None
        card = result["hits"][0]
        card["evidence"].update(basis="candidate", title_only=True, verified_requirements=[])
        result.update(recall_strategy="exact_title_lookup",
                      recovery=dict(status="confirm_intent", field="query", reasons=["requirement_unknown"],
                                    message="已按完整名称找到商品。标题中的功能或参数尚无规格证据，请先核对型号。"))
        return result

    async def _check_catalog(self, result, spec, kind, proposals, flexible_spec):
        """最多补查一次，跨语种和平台按结构化品类取证，不改写原始规格。"""
        products = await self._product_repo.list_all()
        def check():
            eligible, reasons = [], set()
            for product in products:
                if product.effective_product_type != kind:
                    continue
                reason = self._check_candidate(product, spec)
                if reason:
                    reasons.add(reason)
                else:
                    eligible.append((0.0, product))
            return self._rank_preferences_and_deduplicate(eligible, spec), reasons

        matches, reasons = await read_only("keyword", check, size=len(products))
        if not matches:
            explain(result, reasons, checked=True)
            if (normalize_product_type(spec.normalized_query) == kind or
                    (spec.intent.named_kind == kind and spec.requirements)):
                offers = await read_only("keyword", lambda: propose(
                    self, products, spec, kind, flexible_spec and proposals is not None), size=len(products))
                if proposals is not None:
                    proposals.extend(offers)
                for offer in offers:
                    if offer.change == "budget":
                        recovery = result["recovery"]
                        recovery["budget_advice"] = offer.summary
                        scope = {"unit":"单价","subtotal":"商品合计","landed":"含运税到手价"}[spec.price_scope]
                        recovery["field"] = "budget"
                        recovery["message"] = (f"候选超出预算。保留其他条件，已核对的{scope}最低为 "
                                                f"{offer.summary['amount']} {spec.target_currency}。"
                                                "可保留原条件，或明确新预算后再查。")
            return result
        diagnostics = result["retrieval_diagnostics"]
        diagnostics.update(initial_strategy=result["recall_strategy"], score_kind="catalog_type")
        result.update(hits=[self._to_card(score, p, spec).to_dict() for score, p in matches[:spec.top_k]],
                      total_candidates=len(matches), recall_strategy="catalog_type", rerank_applied=False,
                      recovery=dict(status="recovered", catalog_checked=True, reasons=[],
                                    message="已按指定品类补查当前目录，保留原筛选条件，请核对具体用途。"))
        result.pop("shortfall", None)
        self._explain_shortfall(result, spec, diagnostics)
        if "retrieval_stages" in result:
            ids = [p.product_id for _, p in matches]
            result["retrieval_stages"].update(catalog_candidates=ids, ranked_candidates=ids)
        return result

    @staticmethod
    def _check_lexical_support(scored, spec, diagnostics, profile):
        """仅在模型与目录画像都没确认用途时，排除仅靠短碎片命中的文字候选。"""
        if profile or diagnostics.get("semantic_recall") != "abstained" or not scored:
            return scored
        query = set(terms(spec.intent.lexical_query))
        anchors = {t for t in query if len(t) >= 4 or (len(t) >= 2 and not t.isascii())}
        def supported(product):
            title = set(terms(product.title))
            return bool(query and (query <= title or anchors.intersection(title)
                                   or anchors.intersection(terms(product.description))))
        kept = [(s, p) for s, p in scored if supported(p)]
        diagnostics["unsupported_removed"] = len(scored) - len(kept)
        return kept

    @staticmethod
    def _category_supported(product, spec):
        # 在截断前剔除错类，不能把相关性淘汰伪装成不可配送、价格或库存错误。
        name = spec.intent.named_kind
        if not name or spec.product_type:
            return True
        kind = product.effective_product_type
        return kind == name or (not kind and normalize_product_type(product.description) == name)

    async def _execute_standard(self, spec, reuse):
        scored: list[tuple[float, Product]] = []
        profile = ranking = None
        recall_strategy = "keyword_2gram"
        rerank_applied = False
        diagnostics = {"rerank_status": "not_configured" if self._reranker is None else "not_attempted"}

        if self._embedder is not None and self._vector_index is not None:
            try:
                scored = await self._vector_recall(spec, adaptive=True, reuse=reuse)
                recall_strategy = "embedding_only"
            except LatencyBudgetExpired:
                raise
            except Exception as err:  # noqa: BLE001 —— 召回基建异常必须降级而非失败
                diagnostics["vector_failed"] = True
                logger.warning("向量召回不可用，降级关键词召回：%s", type(err).__name__)
                scored = []

        had_vector_candidates = bool(scored)
        if self._ranking and scored:
            # 同一轮仅改变预算等条件时可复用已完成的文档分数，仍逐件重核当前硬约束。
            # 缓存未命中时只向外部精排发送本次合格的文档。
            if reuse and self._reranker is not None:
                cached = reuse.cached_stage("rerank", (spec.normalized_query, [p.searchable_text() for _, p in scored]))
                if cached is not None:
                    scored = sorted(((score, p) for score, (_, p) in zip(cached, scored, strict=True)),
                                    key=lambda row: -row[0])
                    recall_strategy = "embedding_rerank"
                    rerank_applied = True
                    diagnostics["rerank_status"] = "success"
            scored = [(score, p) for score, p in scored if not self._check_candidate(p, spec)]
        if recall_strategy == "embedding_only" and scored and self._reranker is not None:
            # 二阶段精排；失败降级按向量分排序
            try:
                scored = await self._rerank(spec, scored, reuse)
                recall_strategy = "embedding_rerank"
                rerank_applied = True
                diagnostics["rerank_status"] = "success"
            except Exception as err:  # noqa: BLE001
                diagnostics.update(rerank_status="failed", reranker_error=getattr(err, "code", type(err).__name__))
                logger.warning("rerank 不可用，按向量分排序：%s", diagnostics["reranker_error"])
        elif not had_vector_candidates:
            # 有召回但不符合硬条件时，缓存命中与否均不得改变检索路径。
            profile, ranking = await self._profile(spec, diagnostics)
            scored = await self._keyword_recall(spec, reuse, profile)
            recall_strategy = "keyword_2gram"

        # 评分阈值仅作用于其绑定的真实评分，不能把 RRF 或另一模型分数当概率。
        score_kind = "reranker" if rerank_applied else ("embedding" if recall_strategy == "embedding_only" else "keyword")
        raw_ids = [p.product_id for _, p in scored]
        if self._ranking:
            for _, product in scored:
                self._ranking.record(product, None)
        scored = self._apply_relevance(scored, score_kind, diagnostics)
        # 硬约束、软偏好、同款去重统一在最终截断之前执行。
        filtered: list[tuple[float, Product]] = []
        filtered_out: list[dict] = []
        for score, product in scored:
            reason = self._check_candidate(product, spec)
            if reason is None:
                if self._category_supported(product, spec):
                    filtered.append((score, product))
                else:
                    diagnostics["category_removed"] = diagnostics.get("category_removed", 0) + 1
            elif len(filtered_out) < _FILTERED_OUT_LIMIT:
                filtered_out.append(self._to_rejected(product, spec, reason))

        filtered = self._check_lexical_support(filtered, spec, diagnostics, profile)
        filtered = self._rank_items(filtered, profile, ranking, diagnostics)
        if (filtered and recall_strategy == "keyword_2gram" and self._reranker is not None
                and self._min_relevance_score is None):
            try:
                filtered = await self._rerank(spec, filtered[:max(self._recall_candidates, spec.top_k)], reuse)
                rerank_applied = True
                diagnostics.update(rerank_status="success", score_kind="reranker")
            except LatencyBudgetExpired:
                raise
            except Exception as err:
                diagnostics.update(rerank_status="failed", reranker_error=type(err).__name__)
        rerank_applied = rerank_applied or "item_ranker" in diagnostics
        filtered = self._rank_preferences_and_deduplicate(filtered, spec)
        hits = [self._to_card(score, product, spec) for score, product in filtered[: spec.top_k]]
        result = {
            "hits": [card.to_dict() for card in hits],
            "total_candidates": len(filtered),
            "recall_strategy": recall_strategy,
            "rerank_applied": rerank_applied,
            "retrieval_diagnostics": diagnostics,
        }
        self._profile_evidence(result, profile)
        self._explain_shortfall(result, spec, diagnostics)
        if self._capture_retrieval_stages:
            result["retrieval_stages"] = {"merged_candidates": raw_ids, "fused_candidates": raw_ids,
                                          "ranked_candidates": [p.product_id for _, p in filtered]}
        if filtered_out:
            # 如实告知"召回到了但被硬约束挡掉"，否则模型分不清"库里没有"与"被过滤"，
            # 会把超预算商品答成"没有这个商品"
            result["filtered_out"] = filtered_out
        return result

    async def visual_candidates(self, spec: ProductSearchSpec, identifiers: list[str],
                                asset: str, kind: str | None, query: str) -> dict | None:
        """媒体编号只缩小候选范围。文字冲突返回 None，调用方保留完整文字回退。"""
        from app.application.usecases.visual_catalog import media_family

        products = await self._product_repo.find_by_ids(identifiers)
        dedicated = kind is None
        if dedicated:
            products = [p for p in products if p.product_id == asset and product_media(asset, p.title).image_url]
            kind = products[0].effective_product_type if products else None
        else:
            products = [p for p in products if media_family(p) == asset]
        intent = spec.intent
        if (not products or not kind or intent.accessory or kind in intent.excluded
                or (intent.named_kind and intent.named_kind != kind)):
            if query:
                return None
            return dict(hits=[], total_candidates=0, mode="need_text", reason="no_reference")
        # 与全文检索共用硬约束，只有图片范围不足时才扩大检索范围。
        words = tokenize(intent.lexical_query) | set(terms(intent.lexical_query))
        ranked, reasons = [], set()
        for product in products:
            reason = self._check_candidate(product, spec)
            if reason:
                reasons.add(reason)
                continue
            score = self._keyword_score(words, product, spec) if query else 0
            ranked.append((score, product))
        if not ranked and query and any(self._selection(spec)):
            return None
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        ranked = self._rank_preferences_and_deduplicate(ranked, spec)
        hits = [self._to_card(score, p, spec).to_dict() for score, p in ranked[:spec.top_k]]
        return explain(dict(hits=hits, total_candidates=len(ranked), mode="joint" if query else "image",
                    reason="dedicated" if dedicated else "family", visual_type=kind, asset=asset,
                    recall_strategy="illustration_keyword", rerank_applied=False), reasons)

    async def _platform_offers(self, spec: ProductSearchSpec) -> dict:
        """仅比较有同款映射的目录报价。每个平台保留一条可售记录，优先保留所选商品。"""
        anchor = await self._product_repo.find_by_id(spec.product_id)
        result = dict(hits=[], total_candidates=0, recall_strategy="platform_offers",
                      rerank_applied=False, anchor_product_id=spec.product_id)
        if not anchor or not can_compare(anchor):
            result["comparison_status"] = "mapping_conflict" if anchor and anchor.mapping_conflict else "unverified"
            return result
        by_platform = {}
        for product in await self._product_repo.find_by_identity(anchor.identity):
            if product.identity != anchor.identity:
                continue
            if signature(product) != signature(anchor):
                result["comparison_status"] = "mapping_conflict"
                return result
            if not can_compare(product) or self._check_candidate(product, spec):
                continue
            priority = (product.product_id != anchor.product_id, product.source_language != anchor.source_language,
                        product.product_id)
            previous = by_platform.get(product.source_platform)
            if not previous or priority < previous[0]:
                by_platform[product.source_platform] = priority, product
        offers = sorted(by_platform.values(), key=lambda x: x[0])
        result["total_candidates"] = len(offers)
        result["hits"] = [self._to_card(1.0, p, spec).to_dict() for _, p in offers[:spec.top_k]]
        result["comparison_status"] = "comparable" if len(result["hits"]) > 1 else "insufficient_offers"
        return result

    async def _execute_exact_ids(self, spec: ProductSearchSpec, identifiers: list[str]) -> dict:
        product_ids = list(dict.fromkeys(identifier.split("-S", 1)[0] for identifier in identifiers))
        products = {p.product_id: p for p in await self._product_repo.find_by_ids(product_ids)}
        hits, rejected, missing = [], [], []
        for product_id in product_ids:
            product = products.get(product_id)
            requested = [identifier for identifier in identifiers if identifier.split("-S", 1)[0] == product_id]
            if product is None:
                missing.extend(requested)
                continue
            specific = [identifier for identifier in requested if "-S" in identifier]
            # 同一商品出现明确规格后，不能再因泛商品 ID 而回退默认规格。
            selected = specific or [sku.sku_id for sku in self._eligible_skus(product, spec)]
            if not selected and not specific:
                reason = self._check_candidate(product, spec)
                rejected.append(self._to_rejected(product, spec, reason or "no_eligible_sku"))
                continue
            eligible_skus = []
            for sku_id in selected:
                sku = product.find_sku(sku_id)
                if sku is None:
                    missing.append(sku_id)
                    continue
                reason = self._check_candidate(product, spec, primary=sku)
                if reason:
                    rejected.append({**self._to_rejected(product, spec, reason, primary=sku), "sku_id": sku_id})
                else:
                    eligible_skus.append(sku)
            if eligible_skus:
                card = self._to_card(1.0, product, spec, primary=eligible_skus[0]).to_dict()
                card["eligible_sku_ids"] = [sku.sku_id for sku in eligible_skus]
                if specific:
                    accepted = {sku.sku_id for sku in eligible_skus}
                    card["skus"] = [sku for sku in card["skus"] if sku["sku_id"] in accepted]
                hits.append(card)
        result = {"hits": hits[:spec.top_k], "total_candidates": len(hits),
                "recall_strategy": "exact_id_lookup", "rerank_applied": False,
                "requested_identifiers": identifiers, "missing_identifiers": missing,
                "filtered_out": rejected[:_FILTERED_OUT_LIMIT], "existence_checked": True}
        if self._capture_retrieval_stages:
            ids = [hit["product_id"] for hit in hits]
            result["retrieval_stages"] = {"merged_candidates": ids, "fused_candidates": ids, "ranked_candidates": ids}
        return result

    async def _execute_hybrid(self, spec: ProductSearchSpec, reuse=None) -> dict:
        # 两路共享同一份权威目录快照；过滤资格不依赖向量库的陈旧价格或库存。
        prefetch = parallel_enabled() and self._embedder is not None and self._vector_index is not None
        if prefetch:
            products, prepared = await read_pair("catalog", self._product_repo.list_all,
                lambda: self._embed(spec.normalized_query, reuse))
        else:
            if self._embedder is not None and self._vector_index is not None:
                observe_catalog()
            with timed("search", "catalog_read"):
                products = await self._product_repo.list_all()
        permitted = [p.product_id for p in products if self._reject_reason(p, spec) is None]
        diagnostics = {"filter_mode": "adaptive_post_filter", "eligible_products": len(permitted),
                       "lexical_weight": self._fusion_weights[0], "vector_weight": self._fusion_weights[1],
                       "candidate_limit": max(self._recall_candidates, spec.top_k * 4),
                       "rerank_status": "not_configured" if self._reranker is None else "not_attempted",
                       "field_lexical_enabled": self._field_lexical_enabled}
        lexical_query = spec.intent.lexical_query
        def rank():
            if self._field_lexical_enabled:
                return field_weighted_bm25_rank(lexical_query, products, field_weights=self._field_weights)
            return bm25_rank(lexical_query, products)
        async def lexical():
            if not reuse:
                return await read_only("bm25", rank, size=len(products))
            docs = [(p.product_id, p.searchable_fields() if self._field_lexical_enabled else p.searchable_text())
                    for p in products]
            key = (lexical_query, self._field_lexical_enabled, self._field_weights, docs)
            return await reuse.rank("bm25", key, products, rank, run_read=read_only)
        async def vector():
            if self._embedder is None or self._vector_index is None:
                return None
            try:
                if prefetch:
                    if prepared is None:
                        return None
                    embedding = prepared
                else:
                    with timed("search", "embedding"):
                        embedding = await self._embed(spec.normalized_query, reuse)
                filtered_search = getattr(self._vector_index, "search_filtered", None)
                if filtered_search is not None:
                    top_n = diagnostics["candidate_limit"]
                    by_id = {p.product_id: p for p in products}
                    while True:
                        hits = await self._search_index(spec, embedding, top_n, reuse, permitted)
                        if hits is None:
                            break
                        diagnostics["filter_mode"] = "authoritative_ids"
                        ranked = sorted(((h.score, by_id[h.product_id]) for h in hits if h.product_id in by_id),
                                        key=lambda pair: (-pair[0], pair[1].product_id))
                        unique = {p.identity or p.product_id for _, p in ranked if self._reject_reason(p, spec) is None}
                        if len(unique) >= spec.top_k or len(hits) < top_n or top_n >= 256:
                            return ranked
                        top_n = min(256, top_n * 2)
                return await self._vector_recall(spec, adaptive=True, embedding=embedding, reuse=reuse)
            except LatencyBudgetExpired:
                raise
            except Exception as err:
                diagnostics["vector_failed"] = True
                logger.warning("Hybrid 向量侧不可用：%s", type(err).__name__)
                return None
        if self._embedder is None or self._vector_index is None or (prefetch and prepared is None):
            with timed("search", "lexical"):
                lexical_hits, vector_hits = await lexical(), None
        else:
            lexical_hits, vector_hits = await read_pair("hybrid", lexical, vector)
        # 类型属于独立召回线索，不抬高 BM25 原分。启用已校准阈值时保持原评分候选集。
        profile, ranking = await self._profile(spec, diagnostics)
        kind = spec.intent.kind or profile
        if kind and self._min_relevance_score is None:
            seen = {p.product_id for _, p in lexical_hits}
            extra = [(0.0, p) for p in products if p.product_id not in seen and p.effective_product_type == kind]
            lexical_hits = sorted([*lexical_hits, *extra], key=lambda pair: pair[1].effective_product_type != kind)
            diagnostics["type_supplement"] = len(extra)
        # 硬约束先于候选截断，BM25会扫描当前小目录的全部词项命中。
        rejected = []
        def eligible(ranking):
            result = []
            for score, product in ranking:
                reason = self._check_candidate(product, spec)
                if reason is None:
                    if self._category_supported(product, spec):
                        result.append((score, product))
                    else:
                        diagnostics["category_removed"] = diagnostics.get("category_removed", 0) + 1
                elif len(rejected) < _FILTERED_OUT_LIMIT:
                    rejected.append(self._to_rejected(product, spec, reason))
            return result
        lexical_hits = eligible(lexical_hits)[:diagnostics["candidate_limit"]]
        vector_eligible = eligible(vector_hits or [])
        # 单路故障时保留健康侧，不让零权重把降级结果清空。
        weights = self._fusion_weights if vector_hits is not None else (1.0, 0.0)
        scored = reciprocal_rank_fusion(lexical_hits, vector_eligible, weights=weights)
        stages = None
        if self._capture_retrieval_stages:
            stages = {
                "lexical_candidates": [p.product_id for _, p in lexical_hits],
                "vector_candidates": [p.product_id for _, p in vector_eligible],
                # 零权重的路不参与融合；向量故障时以实际降级权重为准。
                "merged_candidates": list(dict.fromkeys(
                    p.product_id for ranking, weight in zip((lexical_hits, vector_eligible), weights)
                    if weight > 0 for _, p in ranking)),
                "fused_candidates": [p.product_id for _, p in scored],
            }
        strategy = "hybrid_only" if vector_hits is not None else "bm25"
        rerank_applied = False
        if scored and self._reranker is not None:
            try:
                scored = await self._rerank(spec, scored, reuse)
                strategy, rerank_applied = ("hybrid_rerank" if vector_hits is not None else "bm25_rerank"), True
                diagnostics["rerank_status"] = "success"
            except Exception as err:
                diagnostics["rerank_status"] = "failed"
                diagnostics["reranker_error"] = getattr(err, "code", type(err).__name__)
                logger.warning("Hybrid 重排不可用：%s", diagnostics["reranker_error"])
        # 无向量时保留 BM25 原始分数，便于使用开发集校准的词法阈值。
        score_kind = "reranker" if rerank_applied else "rrf"
        if vector_hits is None and not rerank_applied:
            scored = lexical_hits
            score_kind = "field_bm25" if self._field_lexical_enabled else "bm25"
        scored = self._apply_relevance(scored, score_kind, diagnostics)
        if vector_hits is None and not rerank_applied:
            scored = self._check_lexical_support(scored, spec, diagnostics, profile)
            scored = self._rank_items(scored, profile, ranking, diagnostics)
            rerank_applied = "item_ranker" in diagnostics
        deduped = self._rank_preferences_and_deduplicate(scored, spec)
        result = {"hits": [self._to_card(score, p, spec).to_dict() for score, p in deduped[:spec.top_k]],
                "total_candidates": len(deduped), "recall_strategy": strategy, "rerank_applied": rerank_applied,
                "retrieval_variant": "field_bm25_vector_rrf_v2" if self._field_lexical_enabled else "bm25_vector_rrf_v1", "vector_available": vector_hits is not None,
                "filtered_out": rejected, "retrieval_diagnostics": diagnostics}
        self._profile_evidence(result, profile)
        self._explain_shortfall(result, spec, diagnostics)
        if stages is not None:
            stages["ranked_candidates"] = [p.product_id for _, p in deduped]
            result["retrieval_stages"] = stages
        return result

    def _selection(self, spec):
        return spec.selection_for(getattr(self._product_repo, 'catalog_brands', frozenset()))

    def _check_candidate(self, product, spec, primary=None):
        reason = (self._reject_reason(product, spec) if primary is None
                  else self._reject_reason(product, spec, primary=primary))
        if self._ranking:
            self._ranking.record(product, reason)
        return reason

    def _reject_reason(self, product: Product, spec: ProductSearchSpec, primary=None) -> Optional[str]:
        """返回硬约束拒绝原因，None 表示通过。"""
        if self.feedback and self.feedback.excludes(product):
            return "buyer_skipped"
        choice = self._selection(spec)
        mismatch = choice.reject(product)
        if mismatch:
            return mismatch
        if (choice.brands or choice.models) and spec.intent.named_kind and (
                product.effective_product_type != spec.intent.named_kind):
            return "product_type_mismatch"
        if primary is not None and primary.stock <= 0:
            return "requested_sku_out_of_stock"
        if not product.has_available_sku():
            return "out_of_stock"
        if self._ranking and not self._category_supported(product, spec) and not spec.exact_identifiers():
            return "product_type_mismatch"
        if spec.category and product.category != spec.category:
            return "category_mismatch"
        if spec.intent.excluded and product.effective_product_type in spec.intent.excluded:
            return "product_type_excluded"
        if spec.intent.accessory and not spec.exact_identifiers() and not is_accessory(product.title):
            return "accessory_not_verified"
        if spec.product_type and product.effective_product_type != spec.product_type:
            return "product_type_unknown" if product.effective_product_type is None else "product_type_mismatch"
        # 已知禁材、配送和库存冲突优先于其他缺证原因。
        if self._ranking:
            if set(product.material_tags) & set(spec.excluded_material_tags):
                return "material_excluded"
            if spec.ship_to and spec.ship_to not in product.ships_to:
                return "ship_to_unavailable"
            if not any(s.stock >= spec.quantity for s in ([primary] if primary else product.skus)):
                return "insufficient_quantity"
        if spec.max_weight_kg is not None:
            if product.known_weight_kg is None:
                return "weight_unknown"
            if product.known_weight_kg > spec.max_weight_kg:
                return "over_weight_limit"
        if spec.excluded_material_tags or (self._ranking and spec.required_material_tags):
            if not any(tag.strip() for tag in product.material_tags):
                return "material_unknown"
            if self._ranking and any(tag.strip().casefold() in {"未知", "unknown", "n/a", "-"}
                                     for tag in product.material_tags):
                return "material_unknown"
        if set(product.material_tags) & set(spec.excluded_material_tags):
            return "material_excluded"
        if set(spec.required_material_tags) - set(product.material_tags):
            return "material_required_missing"
        if spec.ship_to and spec.ship_to not in product.ships_to:
            return "ship_to_unavailable"
        if spec.requirements and not self._matching_skus(product, spec, primary):
            reasons = {check_requirements(product, sku, spec.requirements)
                       for sku in ([primary] if primary else product.skus) if sku.stock > 0}
            if None not in reasons:
                return next(reason for reason in ("requirement_conflict","requirement_unknown","requirement_mismatch")
                            if reason in reasons)
        if spec.sku_spec and not self._matching_skus(product, spec, primary):
            if self._ranking and any(incomplete_spec(spec.sku_spec, s.spec)
                                     for s in ([primary] if primary else product.skus) if s.stock >= spec.quantity):
                return "spec_unknown"
            return "sku_spec_unavailable"
        if spec.quantity > 1 and not any(
            sku.stock >= spec.quantity for sku in self._matching_skus(product, spec, primary)
        ):
            return "insufficient_quantity"
        if spec.price_scope == "landed" and spec.ship_to not in self._tariff.supported_destinations():
            return "quote_unavailable"
        if self._ranking and spec.price_scope == "landed":
            gaps = [quote_gap(self._pricing(product, sku, spec))
                    for sku in self._matching_skus(product, spec, primary) if sku.stock >= spec.quantity]
            if any(gaps) and not self._eligible_skus(product, spec, primary):
                return next(g for g in gaps if g)
        if not self._within_price_cap(product, spec, primary=primary):
            return "over_price_cap"
        return None

    def _to_rejected(self, product: Product, spec: ProductSearchSpec, reason: str, primary=None) -> dict:
        primary_in_target = self._tariff.rates.convert((primary or product.primary_available_sku()).price, spec.target_currency)
        return {
            "product_id": product.product_id,
            "title": product.title,
            "category": product.category,
            "price_major": round(primary_in_target.to_major_units(), 2),
            "currency": spec.target_currency,
            "reason": reason,
            "price_scope": spec.price_scope,
            "quantity": spec.quantity,
        }

    def _within_price_cap(self, product: Product, spec: ProductSearchSpec, primary=None) -> bool:
        if spec.price_max_major is None:
            return True
        return bool(self._eligible_skus(product, spec, primary))

    @staticmethod
    def _matching_skus(product: Product, spec: ProductSearchSpec, primary: Sku | None = None) -> list[Sku]:
        candidates = [primary] if primary is not None else product.skus
        requested = unicodedata.normalize("NFKC", spec.sku_spec or "").casefold()
        requested_terms = re.findall(r"[a-z0-9]+(?:[-.][a-z0-9]+)*|[\u3400-\u9fff]+", requested)
        if requested and not requested_terms:
            return []
        def matches(sku: Sku) -> bool:
            if spec.requirements and check_requirements(product, sku, spec.requirements):
                return False
            value = unicodedata.normalize("NFKC", sku.spec).casefold()
            return all((term in value if re.search(r"[\u3400-\u9fff]", term)
                        else re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", value))
                       for term in requested_terms)
        return [sku for sku in candidates if sku.stock > 0 and matches(sku)]

    def _pricing(self, product, sku, spec):
        return estimate(self._tariff, product, sku, quantity=spec.quantity, ship_to=spec.ship_to,
                        target_currency=spec.target_currency, price_scope=spec.price_scope,
                        price_max_major=spec.price_max_major)

    def _eligible_skus(self, product: Product, spec: ProductSearchSpec, primary: Sku | None = None) -> list[Sku]:
        def allowed(sku):
            if sku.stock < spec.quantity or (spec.ship_to and spec.ship_to not in product.ships_to):
                return False
            if self._ranking and spec.price_scope == "landed":
                quote = self._pricing(product, sku, spec)
                return not quote_gap(quote) and (spec.price_max_major is None or quote["within_budget"] is True)
            if spec.price_max_major is None:
                return True
            if spec.price_scope == "landed":
                return self._pricing(product, sku, spec)["within_budget"] is True
            amount = sku.price.multiply(spec.quantity) if spec.price_scope == "subtotal" else sku.price
            return self._tariff.rates.convert(amount, spec.target_currency).to_major_units() <= spec.price_max_major

        return [sku for sku in self._matching_skus(product, spec, primary) if allowed(sku)]

    def _rank_preferences_and_deduplicate(self, scored: list[tuple[float, Product]], spec: ProductSearchSpec) -> list[tuple[float, Product]]:
        if self._ranking:
            scored = self._ranking.rank(self, scored, spec)
        elif spec.preferred_product_type or spec.prefer_lightweight:
            scored = sorted(scored, key=lambda pair: (
                bool(spec.preferred_product_type) and pair[1].effective_product_type != spec.preferred_product_type,
                bool(spec.prefer_lightweight) and pair[1].known_weight_kg is None,
                pair[1].known_weight_kg if spec.prefer_lightweight and pair[1].known_weight_kg is not None else 0,
            ))
        deduped, seen = [], set()
        for score, product in scored:
            key = product.identity or product.product_id
            if key not in seen:
                seen.add(key)
                deduped.append((score, product))
            elif self._ranking:
                self._ranking.removed[product.product_id] = "duplicate"
        return deduped

    def _apply_relevance(self, scored: list[tuple[float, Product]], score_kind: str, diagnostics: dict) -> list[tuple[float, Product]]:
        diagnostics.update(score_kind=score_kind, relevance_filter_applied=False, low_relevance_removed=0)
        if self._min_relevance_score is None:
            return scored
        if score_kind != self._relevance_score_kind:
            diagnostics["relevance_filter_skipped"] = "score_kind_mismatch"
            return scored
        kept = [(score, product) for score, product in scored if score >= self._min_relevance_score]
        diagnostics.update(relevance_filter_applied=True, low_relevance_removed=len(scored) - len(kept))
        return kept

    @staticmethod
    def _explain_shortfall(result: dict, spec: ProductSearchSpec, diagnostics: dict) -> None:
        if len(result["hits"]) < spec.top_k:
            result["shortfall"] = {"requested": spec.top_k, "returned": len(result["hits"]),
                                   "reason": "low_relevance" if diagnostics.get("low_relevance_removed") or diagnostics.get("unsupported_removed") else "insufficient_eligible_unique_products"}

    # ---- 一阶段：向量召回 ----

    async def _embed(self, query, reuse):
        async def fetch():
            values = await self._embedder.embed(query)
            if reuse and (not values or not all(math.isfinite(value) for value in values)):
                raise ValueError("无效的查询向量")
            return values
        return await reuse.stage("embedding", query, fetch) if reuse else await fetch()

    async def _search_index(self, spec, embedding, top_n, reuse, permitted=None):
        async def fetch():
            if permitted is None:
                hits = await self._vector_index.search(embedding, top_n=top_n)
            else:
                hits = await self._vector_index.search_filtered(embedding, top_n=top_n, product_ids=permitted)
            if reuse and hits and any(not h.product_id or not math.isfinite(h.score) for h in hits):
                raise ValueError("向量召回返回无效标识或分数")
            return hits

        if not reuse:
            return await fetch()
        stage = "vector" if permitted is None else "filtered_vector"
        # 自适应扩召和库内预过滤都会改变候选池，不能复用更小的池或另一份许可集合。
        return await reuse.stage(stage, (spec.normalized_query, embedding, top_n, permitted), fetch)

    async def _vector_recall(self, spec: ProductSearchSpec, adaptive: bool = False, embedding=None, reuse=None) -> list[tuple[float, Product]]:
        if embedding is None:
            embedding = await self._embed(spec.normalized_query, reuse)
        top_n = max(self._recall_candidates, spec.top_k*4) if adaptive else _RECALL_TOP_N
        while True:
            vector_hits = await self._search_index(spec, embedding, top_n, reuse)
            products = await self._product_repo.find_by_ids([hit.product_id for hit in vector_hits])
            by_id = {product.product_id: product for product in products}
            scored = sorted(((hit.score, by_id[hit.product_id]) for hit in vector_hits if hit.product_id in by_id),
                            key=lambda pair: (-pair[0], pair[1].product_id))
            eligible_unique = {p.identity or p.product_id for _, p in scored if self._reject_reason(p, spec) is None}
            if not adaptive or len(vector_hits) < top_n or top_n >= 256 or len(eligible_unique) >= spec.top_k:
                return scored
            top_n = min(256, top_n*2)

    # ---- 二阶段：精排 ----

    async def _rerank(
        self,
        spec: ProductSearchSpec,
        scored: list[tuple[float, Product]],
        reuse=None,
    ) -> list[tuple[float, Product]]:
        if self._reranker is None:
            raise RuntimeError("Reranker 未配置")
        documents = [product.searchable_text() for _, product in scored]
        async def fetch():
            scores = await self._reranker.rerank(spec.normalized_query, documents)
            if len(scores) != len(scored) or not all(type(score) in (int, float) and math.isfinite(score) for score in scores):
                raise ValueError("重排分数必须等长且有限")
            return scores
        rerank_scores = (await reuse.stage("rerank", (spec.normalized_query, documents), fetch)
                         if reuse else await fetch())
        reranked = [
            (rerank_scores[i], product)
            for i, (_, product) in enumerate(scored)
        ]
        reranked.sort(key=lambda pair: pair[0], reverse=True)
        return reranked

    # ---- 兜底：关键词召回 ----

    async def _keyword_recall(self, spec: ProductSearchSpec, reuse=None, profile=None) -> list[tuple[float, Product]]:
        query = spec.intent.lexical_query
        query_terms = (tokenize(query) | set(terms(query))) - {
            "the", "to", "a", "an", "of", "with", "in", "for", "and", "i", "want", "de", "la", "el", "le", "un", "une",
            "的", "有", "我", "要", "和", "或",
        }
        choice = self._selection(spec)
        query_terms.update(choice.brands | choice.models)
        kind = spec.intent.kind or profile
        prefer_kind = bool(kind and (spec.intent.contextual or profile) and self._min_relevance_score is None
                           and not (choice.brands or choice.models or spec.product_type or spec.category))
        products = await self._product_repo.list_all()
        def rank():
            candidates = []
            for product in products:
                score = self._keyword_score(query_terms, product, spec)
                if kind and product.effective_product_type == kind:
                    # 同一品类的多语别名可补召回；可售性、规格和材料仍由原有硬过滤判断。
                    score += 2 if self._min_relevance_score is None else 1
                if score > 0:
                    candidates.append((score, product))
            # 类型是软线索。明确的型号或描述命中不能被仅仅同类型的结果挤掉。
            candidates.sort(key=lambda pair: (pair[0], bool(kind and pair[1].effective_product_type == kind)), reverse=True)
            # 仅在无分数门槛、无明确品牌型号时，优先在同用途品类内按词项相关性排序。
            if prefer_kind:
                candidates.sort(key=lambda pair: pair[1].effective_product_type != kind)
            return candidates
        if not reuse:
            return await read_only("keyword", rank, size=len(products))
        # 关键词计分只依赖词项集合与品类。换序、重复词可复用，语义向量仍按原文区分。
        docs = [(p.product_id, p.category, p.searchable_text(), p.effective_product_type if kind else None) for p in products]
        return await reuse.rank("keyword", (sorted(query_terms), kind, prefer_kind, spec.category, self._min_relevance_score is None, docs), products, rank, run_read=read_only)

    @staticmethod
    def _keyword_score(query_terms: set[str], product: Product, spec: ProductSearchSpec) -> float:
        text = product.searchable_text()
        doc_terms = tokenize(text) | set(terms(text))
        matched = query_terms & doc_terms
        if not matched:
            return 0.0
        score = float(len(matched))
        # 品类槽位命中加权，让"槽位过滤"优于全文命中
        if spec.category and spec.category in product.category:
            score += 3.0
        return score

    # ---- 商品卡组装（含到手价内联）----

    def _to_card(self, score: float, product: Product, spec: ProductSearchSpec, primary=None) -> ProductCard:
        eligible_skus = self._eligible_skus(product, spec, primary)
        primary = primary or (eligible_skus[0] if eligible_skus else product.primary_available_sku())
        media = product_media(product.product_id, product.title)
        primary_in_target = self._tariff.rates.convert(primary.price, spec.target_currency)
        pricing = self._pricing(product, primary, spec)
        landed_price = None
        if spec.ship_to:
            landed_price = {k: pricing[k] for k in (
                "ship_to", "subtotal_major", "freight_major", "tariff_major", "tariff_rate",
                "de_minimis_applied", "landed_total_major", "currency", "unavailable_reason",
                "sku_id", "quantity",
            ) if k in pricing}
        return ProductCard(
            product_id=product.product_id,
            title=product.title,
            brand=product.brand,
            category=product.category,
            origin_country=product.origin_country,
            # 商品卡价格必须与预算过滤使用同一目标币种；原始报价单独保留，
            # SKU 详情继续维持平台原币种，方便后续下单时选择具体规格。
            price_major=primary_in_target.to_major_units(),
            currency=spec.target_currency,
            source_price_major=primary.price.to_major_units(),
            source_currency=primary.price.currency,
            highlights=[f"{h.label}：{h.detail}" if h.detail else h.label for h in product.highlights
                        if not (product.weight_conflict and h.label.strip().casefold() in {"重量", "净重", "自重", "weight"})],
            skus=[
                {
                    "sku_id": sku.sku_id,
                    "spec": sku.spec,
                    "price_major": sku.price.to_major_units(),
                    "currency": sku.price.currency,
                    "stock": sku.stock,
                }
                for sku in product.skus if not spec.requirements or sku in eligible_skus
            ],
            score=score,
            landed_price=landed_price,
            pricing=pricing,
            evidence=evidence(product, primary, spec),
            source_platform=product.source_platform,
            canonical_product_id=product.identity,
            material_tags=product.material_tags,
            weight_kg=product.known_weight_kg or 0,
            description=product.description,
            rating_summary=dict(product.rating_summary) if product.rating_summary is not None else None,
            ships_to=list(product.ships_to),
            dimensions_cm=known_dimensions(product),
            updated_at=product.updated_at,
            source_language=product.source_language,
            source_locale=product.source_locale,
            data_provenance=product.data_provenance,
            product_type=product.effective_product_type,
            known_weight_kg=product.known_weight_kg,
            eligible_sku_ids=[sku.sku_id for sku in eligible_skus],
            default_sku_id=primary.sku_id,
            image_url=media.image_url,
            image_kind=media.image_kind,
            image_alt=media.image_alt,
        )
