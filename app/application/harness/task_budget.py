"""只读导购的回合预算。只识别明确的任务结构，不从用户文字读取时间或策略。"""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.application.harness.adaptive_routing import plan_route
from app.application.harness.agent_latency import simple_target
from app.application.harness.search_planner import SearchGoal

# 以原固定回合为 8 份。未配置独立上限时，所有档位都受原总预算限制。
_UNITS = {"lookup": 4, "catalog": 8, "comparison": 12, "cross_border": 16, "multi_task": 22}
_PROTECTED = re.compile(r"下单|订单|购买|支付|付款|取消|退款|退货|确认|批准|授权|记住|偏好|忘记|删除|修改|写入|地址")
_IDENT = re.compile(r"(?<![a-zA-Z0-9])P[0-9]{4,}(?:-S[0-9]+)?(?![a-zA-Z0-9-])")
_ID_QUERY = re.compile(
    r"请|帮我|给我|比较|对比|核验|查询|查看|查一下|查|商品|当前|最新|库存|单价|价格|到手价|多少|的|和|与|及|"
    r"(?:寄到|送到|配送至|发往)(?:中国|美国|日本|新加坡|CN|US|JP|SG|EU)|[，。、,？！?!\s]"
)
_SPLIT = re.compile(r"(?:然后|并且|再(?=帮我|推荐|搜索|比较|对比|查)|[；;])")


@dataclass(frozen=True)
class TaskProfile:
    kind: str
    reason: str

    @property
    def adjustable(self):
        return self.kind in _UNITS


def _single(text):
    target = simple_target(text)
    if target:
        goal = target.goal
        if goal.landed or goal.destination not in (None, "CN"):
            return TaskProfile("cross_border", "destination_quote")
        route = plan_route("main", target, "catalog")
        if route.complexity == "simple":
            return TaskProfile("lookup", "single_sku")
        if route.complexity == "complex" or re.search("对比|比较", text):
            return TaskProfile("comparison", "compare_products")
        return TaskProfile("catalog", "recommendation")
    ids = set(_IDENT.findall(text))
    if (1 <= len(ids) <= 10 and not _ID_QUERY.sub("", _IDENT.sub("", text))
            and (re.search("对比|比较", text) if len(ids) > 1 else re.search("价格|单价|库存|到手价", text))):
        goal = SearchGoal.parse(text)
        if (goal.landed or re.search("寄到|送到|配送至|发往", text)) and not goal.destination:
            return None
        if goal.landed or goal.destination not in (None, "CN"):
            return TaskProfile("cross_border", "destination_quote")
        return TaskProfile("comparison", "multiple_ids") if len(ids) > 1 else TaskProfile("lookup", "single_product")
    return None


def classify_task(text: str, *, protected=False) -> TaskProfile:
    if protected:
        return TaskProfile("protected", "session_state")
    if not isinstance(text, str) or not text or len(text) > 360:
        return TaskProfile("general", "unrecognized")
    if _PROTECTED.search(text):
        return TaskProfile("protected", "sensitive_intent")
    parts = _SPLIT.split(text)
    if len(parts) == 1:
        single = _single(text)
        if single:
            return single
        # 共用一个动词的多品类请求。逐段复用原有白名单，不把“价格和库存”当成两个任务。
        request = re.fullmatch(r"(?:请|帮我|给我)*(?:分别)?(?:推荐|找|搜索)(.+)", text)
        if request:
            categories = re.split(r"和|与|、", request.group(1))
            if 2 <= len(categories) <= 3:
                targets = [simple_target("推荐" + part.strip()) for part in categories]
                if (all(t and not t.sku and t.goal.kind for t in targets)
                        and len({t.goal.kind for t in targets}) == len(targets)):
                    return TaskProfile("multi_task", "multiple_categories")
        return TaskProfile("general", "unrecognized")
    if 2 <= len(parts) <= 3 and all(_single(part.strip()) for part in parts):
        return TaskProfile("multi_task", "multiple_goals")
    return TaskProfile("general", "unrecognized")


@dataclass(frozen=True)
class Allocation:
    total_ms: int
    answer_ms: int
    recovery_ms: int
    predicted_ms: int | None = None
    capped: bool = False

    @property
    def work_ms(self):
        return self.total_ms - self.answer_ms - self.recovery_ms


def allocate(profile, policy, forecast=None) -> Allocation:
    """成熟预测只增加余量，最多放宽本档 25%。回合总时间始终受部署上限约束。"""
    base = policy.total_ms
    if not profile.adjustable:
        return Allocation(base, policy.answer_ms, policy.recovery_ms)
    nominal = (base * _UNITS[profile.kind] + 7) // 8
    target = nominal
    predicted = None
    if forecast and forecast.samples >= policy.min_samples:
        predicted = max(forecast.p95_ms, forecast.ewma_ms)
        padded = (predicted * (100 + policy.margin_percent) + 99) // 100
        target = max(nominal, min(nominal * 5 // 4, padded))
    ceiling = policy.dynamic_max_ms or base
    # 即使在很小的测试预算下也不能丢失已配置的预留或挤掉全部工作时间。
    minimum = 1 + int(bool(policy.answer_ms)) + int(bool(policy.recovery_ms))
    total = max(minimum, min(target, ceiling))
    answer = max(int(bool(policy.answer_ms)), total * policy.answer_ms // base)
    recovery = max(int(bool(policy.recovery_ms)), total * policy.recovery_ms // base)
    if answer + recovery >= total:
        if answer >= recovery:
            answer = total - recovery - 1
        else:
            recovery = total - answer - 1
    return Allocation(total, answer, recovery, predicted, target > ceiling)
