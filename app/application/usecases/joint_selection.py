"""品类判别与逐项排序。分歧只产生待确认的品类，不能直接生成交易候选。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import logging

from app.domain.catalog.product_attributes import normalize_product_type
from app.infrastructure.latency_budget import LatencyBudgetExpired, timed
from app.infrastructure.parallel_reads import read_pair
from app.infrastructure.retrieval.bm25 import reciprocal_rank_fusion

logger = logging.getLogger(__name__)


def review_rewrite(engine, planned, original, task, explicit_category):
    """模型改写仅为检索线索，原句只在本地判别，不转发至外部精排。"""
    unchanged = (planned, None, None)
    if (planned.exact_identifiers() or planned.compare_platforms or len(original) > 512
            or original.startswith("沿用其他条件，改找")):
        return unchanged
    raw = replace(planned, normalized_query=original)
    if raw.exact_identifiers() or raw.intent.accessory:
        return unchanged
    kind = raw.intent.named_kind
    if kind == "笔记本电脑" and not raw.intent.excluded:
        if planned.product_type not in (None, kind) or planned.intent.named_kind not in (None, kind):
            return planned, kind, "type_checked"
        return replace(planned, product_type=kind,
                       category=planned.category if explicit_category else None), kind, "type_checked"
    rewritten = planned.product_type or planned.intent.named_kind
    if rewritten and rewritten in raw.intent.excluded:
        raise ValueError("改写包含买家排除的商品类型，请重新核对")
    if not kind or raw.intent.excluded:
        return unchanged
    # 只有同轮从场景描述抽取的类型可参与联合判别，不能撤销另行提出的硬条件。
    comparison = replace(raw, product_type=None, category=planned.category if explicit_category else None)
    if (not task.get("feedback") and not engine._reranker and not planned.intent.excluded
            and planned.product_type in (None, kind) and not any(engine._selection(planned))
            and not (planned.requirements and planned.requirements != raw.requirements)
            and joint_eligible(engine, comparison)):
        return comparison, None, "original_verified"
    if (rewritten not in (None, kind) or planned.intent.named_kind not in (None, kind)
            or kind in planned.intent.excluded):
        raise ValueError("改写改变了买家指定的商品类型，请按原品类检索或先澄清")
    if not rewritten:
        # 只收紧结果，不凭原句品类主动扩搜未知改写词。
        return planned, kind, "type_checked"
    return unchanged


def joint_eligible(engine, spec):
    dense = getattr(engine._product_repo, "dense_catalog", None)
    return (engine._catalog_profiles_enabled and getattr(dense, "item_vectors", None) is not None
            and engine._min_relevance_score is None and spec.intent.kind and not spec.product_type
            and engine._vector_index is None
            and not spec.intent.excluded and not spec.intent.accessory and not spec.category
            and not spec.sku_spec and not any(engine._selection(spec))
            and not normalize_product_type(spec.normalized_query)
            and len(spec.normalized_query) <= 512)


# 只对明确指向商品本体的词做核验，场景描述和配件意图不作强推断。
_OBJECTS = (
    ("喂粮机", "喂食器", "投食器", "喂食机", "pet feeder", "cat feeder", "automatic feeder",
     "distributeur de croquettes", "comedero automático", "futterautomat", "自動給餌器"),
    ("磨豆机", "磨豆器", "咖啡研磨机", "coffee grinder", "burr grinder", "kaffeemühle",
     "moulin à café", "molinillo de café", "コーヒーミル"),
)


def incompatible_object(spec, kind, titles):
    if spec.intent.accessory or not kind:
        return None
    query = spec.normalized_query.casefold()
    names = next((words for words in _OBJECTS if any(word in query for word in words)), ())
    if not names and spec.intent.named_kind:
        names = (spec.intent.named_kind.casefold(),)
    if not names or any(word in text.casefold() for text in [kind, *titles] for word in names):
        return None
    return dict(status="confirm_intent", field="query", reasons=["unconfirmed_use"],
                message=f"当前目录未找到该细分品类，是否查看相近的「{kind}」？")


async def joint_search(engine, spec, reuse, chosen):
    rule = spec.intent.kind
    diag = dict(rule_kind=rule, semantic_recall="unavailable", rerank_status="not_attempted",
                low_relevance_removed=0, relevance_filter_applied=False)

    async def semantic():
        try:
            with timed("search", "embedding"):
                async with asyncio.timeout(5):
                    return await engine._product_repo.dense_catalog.match(spec.normalized_query)
        except LatencyBudgetExpired:
            raise
        except Exception as err:
            logger.warning("联合品类判别降级：%s", type(err).__name__)
            return None

    async def lexical():
        if engine._hybrid_enabled:
            from app.infrastructure.retrieval.bm25 import bm25_rank, field_weighted_bm25_rank
            from app.infrastructure.loop_health import read_only
            products = await engine._product_repo.list_all()
            def rank():
                if engine._field_lexical_enabled:
                    return field_weighted_bm25_rank(spec.intent.lexical_query, products, field_weights=engine._field_weights)
                return bm25_rank(spec.intent.lexical_query, products)
            return await read_only("keyword", rank, size=len(products))
        return await engine._keyword_recall(spec, reuse)

    words, prediction = await read_pair("hybrid", lexical, semantic)
    label = prediction.kind if prediction else None
    if prediction:
        diag.update(semantic_kind=label, semantic_score=round(prediction.score, 4),
                    semantic_gap=round(prediction.gap, 4),
                    semantic_recall="matched" if label else "abstained")
    diag["lexical_count"] = len(words)
    disagree = bool(label and label != rule)
    diag["decision"] = "clarify" if disagree else "agree" if label else "rule_only"
    if chosen and (not disagree or chosen not in (rule, label)):
        raise ValueError("候选方向已变化，请重新检索")
    # 规则提及的物品可能只是被容纳的对象。另一条路径从整个目录补召回，不能只在词法结果内找。
    candidates = {p.product_id: (s, p) for s, p in words}
    if disagree or engine._hybrid_enabled:
        for p in await engine._product_repo.list_all():
            if p.effective_product_type in (rule, label):
                candidates.setdefault(p.product_id, (0., p))
    groups = {}
    for kind in dict.fromkeys([rule, label] if disagree else [rule]):
        constrained = replace(spec, product_type=kind)
        group = [(score, p) for score, p in candidates.values()
                 if p.effective_product_type == kind and engine._check_candidate(p, constrained) is None]
        groups[kind] = group
    diag["eligible_by_kind"] = {k:len(v) for k,v in groups.items()}
    if disagree and not chosen:
        recovery = incompatible_object(spec, label, [p.title for _, p in groups[label]])
        if recovery and (not groups[rule] or not spec.intent.named_kind):
            return dict(hits=[], total_candidates=0, recall_strategy="joint_selection",
                        rerank_applied=False, retrieval_diagnostics=diag, recovery=recovery)
        options = [dict(kind=k, count=len(engine._rank_preferences_and_deduplicate(group, spec)))
                   for k, group in groups.items()]
        message = f"你想找的是「{rule}」还是「{label}」？请先确认品类，我会保留其他选购条件。"
        return dict(hits=[], total_candidates=0, recall_strategy="joint_selection", rerank_applied=False,
                    retrieval_diagnostics=diag, recovery=dict(status="choose_category", field="query",
                    reasons=["category_conflict"], categories=options, message=message))

    kind = chosen or rule
    if chosen:
        diag.update(decision="buyer_choice", selected_kind=kind)
    eligible = groups[kind]
    ranked = eligible
    semantic_ids = set()
    # 排名融合只在合格品类内生效。相似度与词频不是同一量纲，禁止直接相加。
    if prediction and prediction.ranking is not None and eligible and (not chosen or chosen == label):
        semantic_rows = prediction.ranking.rank(eligible, kind)
        # 目录内同类单品可缺向量（例如同款映射被隔离）。缺失不是错类，也不能伪造语义证据。
        semantic_ids = {p.product_id for _, p in semantic_rows}
        diag.update(item_candidates=len(eligible), semantic_supported=len(semantic_ids))
        if semantic_rows:
            ranked = reciprocal_rank_fusion(eligible, semantic_rows, weights=engine._fusion_weights)
            diag.update(item_ranker=getattr(prediction.ranking, "provider", "bge_m3"), score_kind="rrf", rerank_status="success")
        else:
            diag.update(score_kind="keyword", rerank_status="no_item_support")
    else:
        diag["score_kind"] = "keyword"
    if ranked and engine._reranker:
        try:
            ranked = await engine._rerank(spec, ranked[:max(engine._recall_candidates, spec.top_k)], reuse)
            diag.update(score_kind="reranker", rerank_status="success")
        except LatencyBudgetExpired:
            raise
        except Exception as err:
            diag["reranker_error"] = type(err).__name__
    ranked = engine._rank_preferences_and_deduplicate(ranked, spec)
    result = dict(hits=[engine._to_card(s,p,spec).to_dict() for s,p in ranked[:spec.top_k]],
                  total_candidates=len(ranked), recall_strategy="joint_selection",
                  rerank_applied=diag["rerank_status"]=="success", retrieval_diagnostics=diag)
    if engine._capture_retrieval_stages:
        result["retrieval_stages"] = dict(lexical_candidates=[p.product_id for _,p in words],
            merged_candidates=list(candidates), ranked_candidates=[p.product_id for _,p in ranked])
    engine._profile_evidence(result, kind if label == kind else None)
    for card in result["hits"]:
        if card["product_id"] not in semantic_ids:
            card["evidence"].pop("item_ranking", None)
    engine._explain_shortfall(result, spec, diag)
    return result
