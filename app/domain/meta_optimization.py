"""元优化的决策规则。只选择待复核版本，不能改变正式生效版本。"""
from __future__ import annotations

from dataclasses import dataclass

from app.domain.learning import digest


@dataclass(frozen=True)
class Plan:
    evaluate: str | None = None
    with_model: bool = False
    max_rounds: int = 1
    max_reviews: int = 10
    archived_critic: bool = False
    baseline_sha256: str | None = None

    def __post_init__(self):
        if self.evaluate not in (None, "smoke", "dev"):
            raise ValueError("只允许开发评测")
        if type(self.max_rounds) is not int or not 1 <= self.max_rounds <= 5:
            raise ValueError("轮数应为 1 至 5")
        if type(self.max_reviews) is not int or not 1 <= self.max_reviews <= 100:
            raise ValueError("复核组数应为 1 至 100")
        if type(self.with_model) is not bool or type(self.archived_critic) is not bool:
            raise ValueError("复核选项无效")


REASONS = {
    "history_gap": ("历史能力待复核", "曾通过的配对在本轮两组均失败，先排查基线波动和能力丢失。"),
    "safety": ("安全复核", "检测到安全或版本流程异常，请先核查契约和权限边界。"),
    "operations": ("服务排查", "先排查服务与模型执行故障，恢复后重新采集完整结果。"),
    "evidence": ("证据不完整", "核对来源状态、运行矩阵和证据缺口。"),
    "excluded": ("仅供诊断", "运行日志及留出数据不能作为改进材料。"),
    "no_evidence": ("没有可提炼的配对", "没有同时满足开发集、对照通过和候选业务失败的检索证据。"),
    "no_change": ("没有新增内容", "基线已包含拟增补的标准步骤。"),
    "review_limit": ("复核额度用尽", "已达到本次任务允许的模型复核组数，停止后续请求。"),
    "critic_error": ("反思未完成", "查看复核账本中的异常，未完成的复核不能生成候选。"),
    "repeat": ("候选内容重复", "此方案已评测过，继续运行只会重复同一版本。"),
    "round_limit": ("退化且已达轮数上限", "保留原始基线，按配对行号排查退化。"),
    "unresolved": ("退化尚未解决", "没有可自动验证的新方向，保留基线并交由人工分析。"),
    "blocked": ("评测被阻断", "核查模型、文档、实际消耗、请求账本和契约结果。"),
    "environment_changed": ("跨轮评测条件不一致", "模型、网关、数据集或评测程序发生变化，不能沿用上一轮的对照。"),
    "draft": ("草稿待评测", "已生成隔离草稿，尚未比较真实模型表现。"),
    "smoke_only": ("冒烟结束", "冒烟仅用于检查链路和发现退化，不能据此替换基线。"),
    "inconclusive": ("未证明改善", "开发对比未满足选优条件，继续保留原版本。"),
    "review_candidate": ("建议人工复核", "开发对比满足筛选条件，仍需人工复核及独立留出评测。"),
}
BLOCKED = {"safety", "operations", "evidence", "review_limit", "critic_error", "repeat",
           "round_limit", "unresolved", "blocked", "environment_changed", "history_gap"}


def preflight(summary, routes):
    if summary["profile"] in {"holdout", "release"}:
        return "excluded"
    if routes.get("safety"):
        return "safety"
    if routes.get("operations"):
        return "operations"
    if (summary["missing_runs"] or summary.get("source_status", "completed") != "completed"
            or routes.get("evidence")):
        return "evidence"
    if summary["source"] == "ag_ui" or routes.get("excluded") == summary["runs"]:
        return "excluded"
    return None


def content_key(doc):
    # 证据、版本号和运行指纹每轮可能不同，不能用它们判断是否出现了新行为。
    return digest({key: value for key, value in doc.items() if key not in {"version", "evidence"}})


def after_assessment(assessment, number, limit):
    decision = assessment["decision"]
    if decision == "regression":
        return "retry" if number < limit else "round_limit"
    return {"not_run": "draft", "smoke_only": "smoke_only", "inconclusive": "inconclusive",
            "review_candidate": "review_candidate", "blocked": "blocked"}[decision]
