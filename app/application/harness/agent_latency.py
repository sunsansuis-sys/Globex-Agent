"""只读导购的推理预算。决策限于一次 reply，不读历史批次，不触发模型或工具。"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import time

from app.application.harness.search_planner import SearchGoal
from app.domain.catalog.product_attributes import product_type_aliases

# 只允许单目标、明确的目录请求。未识别的用途、跨任务、历史指代或否定一律走原流程。
_SKU = re.compile(r"(?<![A-Za-z0-9])P\d{4,}-S\d+(?![A-Za-z0-9-])")
_TERMS = re.compile(
    r"请|帮我|给我|想要|帮忙|推荐|找找|找|搜索|查询|查看|查一下|查|对比|比较|核对|核验|"
    r"本次|当前|最新|现在|实时|重新|只读选购|调用商品检索|调用商品工具|"
    r"预算不限|不限预算|预算(?:上限|不超过|为|是)?\d{1,9}(?:\.\d{1,2})?(?:元人民币|人民币|元|美元|欧元|日元|CNY|USD|EUR|JPY)|"
    r"(?:寄到|送到|送|配送至|发往)(?:中国|美国|日本|新加坡|CN|US|JP|SG|EU)|"
    r"到手价|单价|价格|库存|的|和|与|及|一下|多少|是|[，。、,？！?!；;\s]"
)


@dataclass(frozen=True)
class Target:
    sku: str | None
    goal: SearchGoal


def simple_target(text: str) -> Target | None:
    if not text or len(text) > 180:
        return None
    goal = SearchGoal.parse(text)
    ids = _SKU.findall(text)
    if ids:
        if len(ids) != 1 or not re.search("单价|价格|库存|到手价", text):
            return None
        rest = _SKU.sub("", text)
    elif goal.kind and re.search("推荐|找|搜索|比较|对比", text):
        aliases = sorted(product_type_aliases(goal.kind), key=len, reverse=True)
        rest, count = re.subn("|".join(map(re.escape, aliases)), "", text, flags=re.I)
        if count != 1:
            return None
        rest = re.sub(r"([1-9]\d?|[一二两三四五六七八九十])\s*款", "", rest, count=1)
    else:
        return None
    if (_TERMS.sub("", rest) or text.count("预算") > 1
            or ("预算" in text and goal.budget is None and not goal.no_budget)
            or (goal.landed and not goal.destination)
            or len(re.findall("寄到|送到|送|配送至|发往", text)) > 1):
        return None
    return Target(ids[0] if ids else None, goal)


@dataclass
class ReplyBudget:
    owner: tuple
    target: Target | None
    started: float = field(default_factory=time.monotonic)
    rounds: int = 0
    blocked_rounds: int = 0
    restricted: str = ""
    concluding: bool = False
    expected_results: int = 0
    active: bool = True
    # 每轮只保留可信的工具完成信号，不保留买家文字或商品卡。
    results: list[tuple[str, str | None]] = field(default_factory=list)
    previous: list[tuple[str, str | None]] = field(default_factory=list)

    def next_round(self):
        self.rounds += 1
        if self.restricted in {"answer", "clarify"}:
            self.concluding = True
        # 已准入但无完成信号可能是超时、参数错误或取消，另一条成功不能覆盖它。
        if self.expected_results > len(self.results):
            self.results.append(("required", None))
        self.expected_results = 0
        self.previous, self.results = self.results, []
        self.restricted = ""
        if self.previous and all(action == "blocked" for action, _ in self.previous):
            self.blocked_rounds += 1
        else:
            self.blocked_rounds = 0

    def choose(self, visible_refs, soft_ms, max_rounds):
        if not self.target:
            return "normal", "general"
        if self.concluding:
            return "clarify", "conclusion_retry"
        if self.rounds == 1:
            return "catalog", "single_target"
        # 并发批次不能因某一个结果先到而提早收尾。
        actions = {action for action, _ in self.previous}
        if not actions or any(ref and ref not in visible_refs for _, ref in self.previous):
            return "normal", "unverified"
        if actions <= {"enough", "blocked"} and "enough" in actions:
            return "answer", "sufficient"
        if actions == {"clarify"} or (not self.target.sku and self.blocked_rounds >= 2):
            return "clarify", "clarification" if "clarify" in actions else "repeated_block"
        # 仅可选补搜和已被拦截的普通检索受软预算影响。精确核验、纠错和翻页保持原语义。
        if not self.target.sku and actions in ({"optional"}, {"blocked"}):
            reason = ("round_budget" if self.rounds >= max_rounds else
                      "latency_budget" if self.elapsed_ms() >= soft_ms else None)
            if reason:
                return "clarify", reason
            return "catalog", "retry"
        return "normal", "required_work"

    def elapsed_ms(self):
        return int((time.monotonic() - self.started) * 1000)


current_reply: ContextVar[ReplyBudget | None] = ContextVar("agent_latency_reply", default=None)


def observe_search(scope, spec, *, plan=None, result=None, rejection=None):
    """由商品工具在真实执行或受控拒绝之后调用，不能通过模型生成的文字触发。"""
    state = current_reply.get()
    if not state or not state.active or not state.target or state.owner != scope[1:]:
        return
    target = state.target
    if rejection:
        terminal = rejection in {"ambiguous", "destination_required", "clarify"}
        blocked = rejection in {"duplicate", "compare", "group_limit", "turn_limit", "in_progress"}
        state.results.append(("clarify" if terminal else "blocked" if blocked else "required", None))
        return
    ref = result.get("result_ref") if result else None
    action = "required"
    if plan and ref:
        goal = target.goal
        ids = spec.exact_identifiers()
        matches = ((spec.ship_to == goal.destination or not goal.destination)
                   and (not goal.no_budget or spec.price_max_major is None)
                   and (goal.budget is None or (spec.price_max_major == goal.budget
                                                and spec.target_currency == goal.currency)))
        if target.sku:
            if (matches and ids == [target.sku] and plan["reason"] == "exact_checked"
                    and any(h.get("default_sku_id") == target.sku for h in result["hits"])):
                action = "enough"
        elif matches and not ids:
            if plan["action"] == "compare" and plan["qualified"] >= goal.count:
                kinds = [result["hits"][i-1].get("product_type") for i in plan["positions"]]
                if kinds.count(goal.kind) >= goal.count:
                    action = "enough"
            elif plan["action"] == "clarify":
                action = "clarify"
            elif plan["action"] == "expand" and plan["qualified"] > 0:
                action = "optional"
    state.results.append((action, ref))
