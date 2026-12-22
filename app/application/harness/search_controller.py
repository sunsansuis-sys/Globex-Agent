"""商品检索执行前的规则控制。仅存轮内决策，不保存或重放商品事实。"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re

from app.application.harness.search_planner import SearchPlanner, plan_query
from app.domain.catalog.product_search_spec import ProductSearchSpec

# 单轮普通检索的总额，可容纳三组各一次首搜和一次补搜。精确核验独立回源。
MAX_DISCOVERY_CALLS = 6

_MESSAGES = {
    "missing_scope": "没有匹配的买家请求，请重新发起检索。",
    "ambiguous": "预算或目的地有歧义，请先向买家确认，勿自行补全。",
    "budget_mismatch": "请按本轮明确预算和对应币种重新传参，勿放宽价格上限。",
    "unexpected_price_limit": "买家明确不限预算，请核对并去掉自行添加的价格上限。",
    "destination_mismatch": "请核对本轮明确的配送目的地后重新传参。",
    "destination_required": "核算到手价还缺少目的地，请先询问买家。",
    "type_mismatch": "请核对买家要求的商品类型，不要擅自更换。",
    "in_progress": "相同条件的检索正在执行，请等待其结果。",
    "duplicate": "相同查询已完成。若确需补搜，请保留硬约束并改变检索词。",
    "limit_required": "已有候选被截断，请按上次建议保持检索词不变并增加 top_k。",
    "compare": "已有足够候选，请基于本轮证据比较。必要时按商品或规格 ID 核验。",
    "read_page": "请通过上次的 result_ref 继续读取分页，不要重复检索。",
    "verify": "需要精确核验，请提供商品或规格 ID。",
    "clarify": "请说明当前缺口并向买家澄清，不要继续改写或放宽约束。",
    "group_limit": "本组补搜已完成，请按现有证据答复或澄清。",
    "turn_limit": "本轮普通检索已达上限，请根据已有证据答复或澄清。精确核验仍可执行。",
}


@dataclass(frozen=True)
class Decision:
    spec: ProductSearchSpec
    reason: str
    corrected: tuple[str, ...] = ()
    group: tuple | None = None
    attempt: int = 0
    remaining: int | None = None

    @property
    def error(self):
        return _MESSAGES.get(self.reason)

    def diagnostic(self):
        return {"allowed": self.error is None, "reason": self.reason,
                "corrected_fields": list(self.corrected), "group_attempt": self.attempt,
                "remaining_discovery_calls": self.remaining}


@dataclass(frozen=True)
class _Completed:
    query: str
    preferences: tuple
    action: str
    attempt: int
    next_top_k: int | None


_DESTINATION = re.compile(r"寄到|送到|配送至|发往|送(?=\s*(?:[A-Za-z]|中国|美国|日本|新加坡))")


def ambiguous_constraints(request: str) -> bool:
    """只检查约束所在分句，后续的条件式操作说明不改变已明确的买家要求。"""
    if request.count("预算") > 1 or len(_DESTINATION.findall(request)) > 1:
        return True
    for clause in re.split(r"[，,。；;！？!?\n]", request):
        if "预算" not in clause and not _DESTINATION.search(clause):
            continue
        if re.search(
            r"(?:不(?:能|想|需要|可以)?|别|勿|禁止)(?:寄到|送到|送往|发往|配送至)|"
            r"不要寄|不要送|不寄|不送|不是|并非|如果|假设|例如|比如|[“”「」\x22]|"
            r"(?:预算|寄到|送到?|发往|配送至).{0,26}(?:或者?|还是|二选一)\s*(?:\d|中国|美国|日本|新加坡|CN|US|JP|SG|EU)|"
            r"(?:元|人民币|CNY|USD|EUR|JPY)?\s*(?:至|到|[-~～])\s*\d+元|"
            r"(?:元|人民币|CNY|USD|EUR|JPY)\s*(?:左右|以上|起|[-~～]|至|到\s*\d)", clause, re.I
        ):
            return True
    return False


def _query_key(spec):
    # 只用于重复检测，不修改实际送往目录的原文。
    return " ".join(plan_query(spec).normalized_query.casefold().split())


class SearchController:
    def __init__(self, planner: SearchPlanner, request: str):
        self.planner = planner
        self.pending = set()
        self.completed: dict[tuple, _Completed] = {}
        self.calls: dict[tuple, int] = {}
        # 规划器对自然语言的识别是建议。否定、引用、范围和多组条件不能直接变成强制过滤。
        self.ambiguous = ambiguous_constraints(request)

    def clear(self):
        self.pending.clear()
        self.completed.clear()
        self.calls.clear()

    def reserve(self, scope, spec: ProductSearchSpec, *, empty_preference=False) -> Decision:
        """在第一次 await 前原子占位。拒绝和参数校验不消耗目录额度。"""
        if self.planner.owner != scope[1:3]:
            return Decision(spec, "missing_scope")
        goal = self.planner.goal
        exact = bool(spec.exact_identifiers())
        if self.ambiguous or (goal.budget is not None and goal.no_budget):
            return Decision(spec, "ambiguous")
        fixes = {"preferred_product_type": None} if empty_preference else {}
        if goal.budget is not None:
            if goal.currency != spec.target_currency or spec.price_max_major not in (None, goal.budget):
                return Decision(spec, "budget_mismatch")
            if spec.price_max_major is None:
                fixes["price_max_major"] = goal.budget
        if goal.no_budget and spec.price_max_major is not None:
            return Decision(spec, "unexpected_price_limit")
        if goal.destination:
            if spec.ship_to and goal.destination != spec.ship_to:
                return Decision(spec, "destination_mismatch")
            if not spec.ship_to:
                fixes["ship_to"] = goal.destination
        elif goal.landed and not spec.ship_to:
            return Decision(spec, "destination_required")
        if not exact and goal.kind and spec.product_type and goal.kind != spec.product_type:
            return Decision(spec, "type_mismatch")
        if fixes:
            spec = replace(spec, **fixes)

        remaining = MAX_DISCOVERY_CALLS - self.calls.get(scope, 0)
        if exact:
            return Decision(spec, "exact", tuple(fixes), remaining=remaining)

        group = self.planner.group(scope, spec)
        previous = self.completed.get(group)
        reason = "initial"
        if group in self.pending:
            return Decision(spec, "in_progress", remaining=remaining)
        if previous:
            if previous.action in {"compare", "clarify", "verify", "read_page"}:
                return Decision(spec, previous.action, remaining=remaining)
            if previous.attempt >= 2:
                return Decision(spec, "group_limit", remaining=remaining)
            same = previous.query == _query_key(spec)
            if previous.action == "increase_limit":
                if (not same or spec.top_k != previous.next_top_k
                        or previous.preferences != (spec.preferred_product_type, spec.prefer_lightweight)):
                    return Decision(spec, "limit_required", remaining=remaining)
                reason = "increase_limit"
            elif previous.action == "expand":
                if same:
                    return Decision(spec, "duplicate", remaining=remaining)
                reason = "expand"
            else:
                return Decision(spec, "clarify", remaining=remaining)
        if remaining <= 0:
            return Decision(spec, "turn_limit", remaining=0)
        self.pending.add(group)
        self.calls[scope] = self.calls.get(scope, 0) + 1
        return Decision(spec, reason, tuple(fixes), group, 2 if previous else 1, remaining - 1)

    def finish(self, decision: Decision, plan: dict | None):
        """异常或取消也要释放占位。已发起的调用计入总额，失败不消耗该组的成功补搜机会。"""
        group = decision.group
        if group not in self.pending:
            return
        self.pending.remove(group)
        if plan:
            spec = decision.spec
            self.completed[group] = _Completed(
                _query_key(spec), (spec.preferred_product_type, spec.prefer_lightweight),
                plan["action"], decision.attempt, plan.get("next_top_k"),
            )
