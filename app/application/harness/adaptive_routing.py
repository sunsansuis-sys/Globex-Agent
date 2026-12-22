"""导购推理路径。只在明确可收缩的只读步骤设置上限，其余任务保留原模型合同。"""
from __future__ import annotations

from dataclasses import dataclass

from app.application.harness.agent_latency import Target


@dataclass(frozen=True)
class Route:
    complexity: str
    path: str
    output_cap: int | None = None
    allow_secondary: bool = False


def plan_route(role: str, target: Target | None, mode: str) -> Route:
    if role == "trade":
        return Route("protected", "trade")
    if not target or mode not in {"catalog", "answer", "clarify"}:
        return Route("general", "standard")
    if mode == "clarify":
        return Route("simple", "clarify", 512)
    if target.sku:
        # 单 SKU 参数与回报有界。只允许在显式开启策略、备用模型满足合同后分流。
        return Route("simple", "sku_" + mode, 512 if mode == "catalog" else 768, True)
    if target.goal.count <= 3:
        # 比较环节要关联多个候选、报价与规格，使用原主模型。
        return Route("moderate", "compare_" + mode, 768 if mode == "catalog" else 1536,
                     mode == "catalog")
    return Route("complex", "multi_product")
