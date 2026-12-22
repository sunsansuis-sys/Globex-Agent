"""在线与离线共用的单步收尾规则。候选策略只能影响简答时机，不能延长截止时间。"""
from __future__ import annotations

from dataclasses import dataclass
import json

KINDS = ("catalog", "comparison", "cross_border")
PRESSURES = (50, 75, 100, 125, 150)
COVERAGES = (0, 50, 100)


@dataclass(frozen=True, order=True)
class Rule:
    pressure_percent: int = 100
    coverage_percent: int = 0

    def __post_init__(self):
        if (type(self.pressure_percent) is not int or self.pressure_percent not in PRESSURES
                or type(self.coverage_percent) is not int or self.coverage_percent not in COVERAGES):
            raise ValueError("简答阈值或证据覆盖率超出候选集合")

    def action(self, *, work_ms, answer_ms, retrieval_ms, verified, requested):
        if work_ms <= 0:
            return "partial"
        threshold = max(answer_ms, retrieval_ms or 0) * self.pressure_percent
        enough = verified * 100 >= requested * self.coverage_percent
        return "compact" if work_ms * 100 <= threshold and enough else "normal"


CURRENT = Rule()


def parse_shadow(value):
    if not value:
        return ()
    data = json.loads(value)
    if (not isinstance(data, dict) or any(k not in KINDS or not isinstance(v, list) or len(v) != 2
                                          for k, v in data.items())):
        raise ValueError("影子规则须按允许的任务类型配置两个整数")
    return tuple((k, Rule(*v)) for k, v in sorted(data.items()))
