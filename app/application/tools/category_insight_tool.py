# -*- coding: utf-8 -*-
"""category_insight_tool

品类洞察工具（RAG）：回答"这个品类当前热卖什么、看哪些属性、价格区间、有什么坑"
这类选购常识问题，与 product_search_tool（出具体商品清单）分工明确。

注意：本模块不能用 `from __future__ import annotations`（AgentScope schema 生成依赖运行时注解）。
"""
import json
from pathlib import Path

from agentscope.message import TextBlock, ToolResultState
from agentscope.rag import KnowledgeBase
from agentscope.tool import ToolChunk

from app.infrastructure.context import ShoppingContext
from app.infrastructure.eventbus import TradeEventBus
from app.infrastructure.rag.category_knowledge import (
    MIN_ANSWERABLE_KNOWLEDGE_SCORE,
    has_answerable_knowledge,
    keyword_fallback_insights,
)


def _chunk_text(content) -> str:
    """Chunk.content 是 TextBlock / DataBlock 而非纯字符串，统一归一为可序列化文本。"""
    if isinstance(content, str):
        return content
    text = getattr(content, "text", None)
    if text is not None:
        return text
    if isinstance(content, dict):
        return content.get("text") or str(content)
    return str(content)


def build_category_insight_tool(
    knowledge_base: KnowledgeBase,
    bus: TradeEventBus,
    fallback_knowledge_dir: Path | None = None,
):
    async def category_insight_tool(question: str, top_k: int = 3) -> ToolChunk:
        """查询品类洞察知识库：热卖款型、关键属性判断口径、价格区间、避坑点、跨境通则。

        适用于"这个品类怎么挑""现在流行什么""多少钱算合理""有什么坑"这类选购常识问题；
        需要具体商品清单与价格时用 product_search_tool。

        Args:
            question (`str`):
                自然语言问题，建议带上品类词，如"旅行装备怎么挑材质"、"美国免税额度多少"。
            top_k (`int`):
                返回知识片段数量，默认 3。
        """
        session_id = ShoppingContext.current_session_id()
        bus.publish(
            session_id,
            "tool.invoke",
            {"tool": "category_insight_tool", "args": {"question": question, "top_k": top_k}},
        )
        from app.infrastructure.rag.knowledge_retrieval import (
            search_knowledge, supported_insights, unsupported_fact_reason,
        )
        mode = "knowledge"
        candidates = []
        # 先保留额外候选供地区、时效和冲突核验，不能先截为一条就判定无冲突。
        limit = max(1, min(top_k, 10))
        window = max(8, limit)
        unsupported = unsupported_fact_reason(question)
        if not unsupported:
            try:
                results = await search_knowledge(knowledge_base, question, window)
            except Exception as err:
                mode = "keyword_fallback"
                results = None
                if fallback_knowledge_dir is not None:
                    candidates = keyword_fallback_insights(question, fallback_knowledge_dir, window)
                    candidates = [row for row in candidates if row["score"] >= MIN_ANSWERABLE_KNOWLEDGE_SCORE]
                if not candidates:
                    bus.publish(session_id, "tool.result", {"tool": "category_insight_tool", "error": type(err).__name__})
                    return ToolChunk(content=[TextBlock(type="text", text="[error] 品类知识库不可用，请稍后重试")],
                                     state=ToolResultState.ERROR)
            for item in results or []:
                if not has_answerable_knowledge([item]):
                    continue
                meta = item.chunk.metadata or {}
                candidates.append({
                    "content": _chunk_text(item.chunk.content),
                    "source": meta.get("source") or item.document_id,
                    "score": round(float(item.score), 4),
                    "metadata": {k: meta[k] for k in (
                        "source_reference", "source_type", "published_at", "effective_from", "effective_to",
                        "region", "version", "topic") if k in meta},
                })
        insights, reasons = supported_insights(question, candidates)
        insights = insights[:limit]
        payload = {"insights": insights, "retrieval_mode": mode, "unanswerable": not insights}
        if not insights:
            payload.update(reason="当前资料不足或相互冲突，请核实适用地区和权威来源，不能作确定回答",
                           exclusions=sorted(reasons | ({unsupported} if unsupported else set())))
        bus.publish(session_id, "tool.result", {
            "tool": "category_insight_tool", "hit_count": len(insights), "abstained": not insights,
            "retrieval_mode": mode, "policy_fact_statuses": [i["policy_fact_status"] for i in insights],
            "exclusions": sorted(reasons),
        })
        return ToolChunk(content=[TextBlock(type="text", text=json.dumps(payload, ensure_ascii=False))],
                         state=ToolResultState.SUCCESS)

    return category_insight_tool
