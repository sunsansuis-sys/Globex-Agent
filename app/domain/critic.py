"""反思合同。假设与复测计划仅供审核，没有写入或发布权限。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Verdict(BaseModel):
    """模型只能引用给定证据，在有界方案中选择，也可以拒绝归因。"""
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["investigate", "abstain"]
    focus: Literal["before", "after", "uncertain"]
    failure_row: int = Field(gt=0)
    control_row: int = Field(gt=0)
    reason: Literal["paired_difference", "conflicting_evidence", "insufficient_evidence"]


# 每个方向包含可证伪假设、上游与下游检查、正向复测和反例。键限定可改进的业务断言。
PLANS = {
    "constraint": (
        "本轮约束可能在解析、合并或构造检索参数时丢失。",
        "比较新旧需求的同名字段，检查是否优先采用本轮明确约束。",
        "检查每次检索的最终参数，确认重试没有恢复旧条件。",
        "改变一次预算或材质要求，逐次核对检索参数与最新要求。",
        "撤销该要求后检查旧条件不再生效，未改动的其他条件仍保留。",
    ),
    "retrieval": (
        "必要查询可能未触发，或调用记录未覆盖实际执行路径。",
        "复核触发查询的条件及专家路由，检查是否误用了历史结果。",
        "对照工具调用与返回事件，检查查询是否实际落到预期工具。",
        "要求重新核实本轮商品或订单事实，检查必要查询事件和返回。",
        "对不需要重新查询的已核验信息，检查没有额外调用或写操作。",
    ),
    "facts": (
        "商品证据在提取、关联或回答组织时可能失去对应关系。",
        "按商品和规格分组核对检索事实，检查是否缺项或跨规格合并。",
        "逐项对照最终回答与同一规格的价格、币种及来源。",
        "用多规格、多币种场景复测集合与报价关联断言。",
        "移除一个规格的报价，检查不会借用相邻规格价格或编造数值。",
    ),
    "format": (
        "结构化回答可能在生成或组装阶段偏离格式合同。",
        "核对任务约定的输出字段和类型是否完整传达。",
        "检查最终内容能否直接解析，排查包裹文本和缺失字段。",
        "以合法对象和边界字符复测解析及业务断言。",
        "输入缺字段或非对象的结果，确保校验拒绝且不触发业务写入。",
    ),
    "workflow": (
        "业务流程可能漏掉必要步骤，或完成后未正确保存状态。",
        "检查触发条件和步骤顺序，保留所有用户确认边界。",
        "比对工具结果和持久化状态，核查流程是否正确收口。",
        "在隔离库按标准路径执行，复核对应表单或确认断言。",
        "拒绝或中断操作，验证不会重复提交或产生未批准的写操作。",
    ),
    "context": (
        "会话恢复或整理过程可能没有保留必要状态。",
        "核查进入恢复或整理流程之前的状态与触发条件。",
        "核对恢复后的约束和证据索引，定位缺失的状态转换。",
        "在合成多轮会话中复测恢复和整理断言。",
        "切换会话并更改约束，检查旧会话内容和过期条件不会泄入。",
    ),
    "memory": (
        "选用的方案版本可能与本轮有效版本不一致。",
        "比对读取前绑定的版本与当前可见版本。",
        "检查读取后的引用版本及过期信息是否被继续使用。",
        "在隔离环境更新方案，复核当前版本断言。",
        "撤回方案后验证旧版本不再被使用，当前买家要求始终优先。",
    ),
}
ROUTES = {
    "operations": "服务排查", "safety": "安全复核", "evidence": "补充证据",
    "manual": "人工复核", "excluded": "隔离", "control": "对照或通过",
    "proposal": "待验证假设", "abstained": "暂不归因", "model_error": "模型复核失败",
    "limit": "超出本轮复核上限",
}
OPERATIONS = frozenset({
    "connection", "gateway_timeout", "credentials", "rate_limit", "interrupted", "timeout",
    "capacity", "model_incomplete", "version_changed", "execution",
})


def validate_verdict(verdict, pairs):
    v = Verdict.model_validate(verdict)
    if (v.failure_row, v.control_row) not in pairs:
        raise ValueError("引用不是同一对照组的证据")
    if v.decision == "investigate":
        if v.focus == "uncertain" or v.reason != "paired_difference":
            raise ValueError("复核意见与证据不匹配")
    elif v.focus != "uncertain" or v.reason == "paired_difference":
        raise ValueError("暂不归因的理由不一致")
    return v
