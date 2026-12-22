"""轮内检索规划。只给出下一步取证建议，不授权交易，不拿历史报价拼凑候选。"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import math
import re

from app.application.harness.loop_detector import DEFAULT_WINDOW
from app.domain.catalog.product_attributes import (
    query_intent, normalize_product_type, product_type_aliases,
)
from app.domain.catalog.product_search_spec import ProductSearchSpec


@dataclass(frozen=True)
class SearchGoal:
    count: int = 3
    kind: str | None = None
    landed: bool = False
    no_budget: bool = False
    destination: str | None = None
    budget: float | None = None
    currency: str | None = None

    @classmethod
    def parse(cls, request: str):
        # “买 2 件”和 top_k 都不是买家要求比较的款数。多组数量不擅自分配。
        numbers = re.findall(r"(?<![第\d一二三四五六七八九十])([1-9]\d?|[一二两三四五六七八九十])\s*款", request)
        count = 3
        if len(numbers) == 1:
            number = numbers[0].replace("两", "二")
            count = int(number) if number.isdigit() else "一二三四五六七八九十".index(number) + 1
        countries = re.findall(r"(?:寄到|送到|送|配送至|发往)\s*(CN|US|JP|SG|EU|中国|美国|日本|新加坡)(?![a-z])", request, re.I)
        country = countries[0].upper() if len(countries) == 1 else None
        destination = {"中国": "CN", "美国": "US", "日本": "JP", "新加坡": "SG"}.get(country, country)
        # 只识别单一且带单位的显式预算。混合货币、数量和复杂区间留给智能体澄清。
        budgets = re.findall(
            r"预算\s*(?:上限|不超过|是|为|改为|控制在)?\s*(\d{1,9}(?:\.\d{1,2})?)\s*"
            r"(元|人民币|美元|欧元|日元|CNY|USD|EUR|JPY)(?![a-z])", request, re.I)
        budget, currency = None, None
        if len(budgets) == 1:
            amount, unit = budgets[0]
            budget = float(amount)
            currency = {"元": "CNY", "人民币": "CNY", "美元": "USD", "欧元": "EUR", "日元": "JPY"}.get(unit, unit.upper())
        return cls(count=count, kind=query_intent(request).named_kind,
                   landed=bool(re.search(r"到手价|含运费|含税总价", request)),
                   no_budget=bool(re.search(r"预算不限|不限预算|无预算上限", request)),
                   destination=destination, budget=budget, currency=currency)


def plan_query(spec: ProductSearchSpec) -> ProductSearchSpec:
    """只为已指定硬类型、且查询仅为该类型的检索补充同义词。保留全部约束。"""
    if (spec.product_id or spec.sku_id or not spec.product_type
            or normalize_product_type(spec.normalized_query) != spec.product_type):
        return spec
    names = product_type_aliases(spec.product_type)
    query = " ".join(dict.fromkeys([spec.normalized_query, *names[:2]]))
    return replace(spec, normalized_query=query) if query != spec.normalized_query else spec


def _amount(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _evidence_gap(card, spec, kind):
    if not card.get("product_id") or (kind and card.get("product_type") != kind):
        return "type"
    if spec.category and card.get("category") != spec.category:
        return "constraints"
    tags = set(card.get("material_tags") or ())
    if tags.intersection(spec.excluded_material_tags) or set(spec.required_material_tags) - tags:
        return "constraints"
    if spec.max_weight_kg is not None:
        weight = card.get("known_weight_kg")
        if not _amount(weight) or not 0 < weight <= spec.max_weight_kg:
            return "constraints"
    sku_id = card.get("default_sku_id")
    sku = next((s for s in card.get("skus", []) if s.get("sku_id") == sku_id), None)
    if (not sku_id or not sku or sku_id not in card.get("eligible_sku_ids", [])
            or type(sku.get("stock")) is not int or sku["stock"] < spec.quantity):
        return "stock"
    price = card.get("price_major")
    if not _amount(price) or card.get("currency") != spec.target_currency:
        return "price"
    pricing = card.get("pricing") or {}
    subtotal = pricing.get("subtotal_major", price if spec.quantity == 1 else None)
    if (pricing or spec.quantity != 1) and (
        pricing.get("sku_id") != sku_id or pricing.get("product_id") != card["product_id"]
        or pricing.get("quantity") != spec.quantity or pricing.get("ship_to") != spec.ship_to
        or pricing.get("currency") != spec.target_currency or pricing.get("unit_major") != price
        or not _amount(subtotal)
    ):
        return "quote"
    basis = {"unit": price, "subtotal": subtotal,
             "landed": (card.get("landed_price") or {}).get("landed_total_major")}[spec.price_scope]
    if spec.price_max_major is not None and (not _amount(basis) or basis > spec.price_max_major):
        return "constraints"
    if spec.ship_to:
        quote = card.get("landed_price") or {}
        if (spec.ship_to not in card.get("ships_to", []) or quote.get("ship_to") != spec.ship_to
                or quote.get("currency") != spec.target_currency or quote.get("subtotal_major") != subtotal
                or not _amount(quote.get("landed_total_major")) or quote["landed_total_major"] < subtotal):
            return "quote"
    return None


_GUIDANCE = {
    "compare": "候选已足，结合买家其他要求直接比较，不为凑满 top_k 继续搜索。交易前仍须核验。",
    "expand": "保留全部硬约束，仅补搜一次同类型别名或核心词，去掉非必要修饰词。",
    "increase_limit": "当前截断可能遗漏候选，保持查询和条件不变，按建议增加 top_k。",
    "read_page": "已有结果被分页，按当前 result_ref 和偏移读取后续内容，不要重新搜索。",
    "verify": "仅对缺失证据的明确商品或规格做精确核验，不用相似款替代，不猜测价格或库存。",
    "report": "按精确核验结果回答，不为凑款数扩搜。缺失、缺货或被过滤的标识须如实说明。",
    "correct": "本轮明确需求与工具参数冲突。请先核对原始要求并修正参数，不自行改变条件。",
    "clarify": "停止同义改写，说明缺口并询问必要条件。不得自行放宽限制或断言全库无货。",
}


class SearchPlanner:
    def __init__(self, request="", owner=None):
        self.owner = owner
        self.goal = SearchGoal.parse(request) if request else SearchGoal()
        self.history = deque(maxlen=DEFAULT_WINDOW)
        self.pricing_request = request

    def clear(self):
        self.history.clear()
        self.pricing_request = ""
        self.owner = None
        self.goal = SearchGoal()

    def price_conditions(self, args):
        """只绑定带明确计价口径和金额单位的单一上限。普通预算仍由原有流程处理。"""
        text = self.pricing_request
        found = re.findall(
            r"(商品单价|单价|每件|商品合计|商品总价|商品小计|含运税(?:到手价|总价)?|到手(?:总)?价?)"
            r"\s*(?:预算)?\s*(?:上限|最多|不超过|不高于|控制在|≤|<=|为|是|[:：])?\s*"
            r"(\d{1,9}(?:\.\d{1,2})?)\s*(人民币|美元|欧元|日元|元|CNY|USD|EUR|JPY)(?![A-Za-z])",
            text, re.I,
        )
        quantities = re.findall(r"(?<![\d.一二三四五六七八九十])(\d{1,5}|一|二|两|三|四|五|六|七|八|九|十)\s*件(?!套)", text)
        if not found:
            if self.goal.budget is not None and (quantities or re.search(r"含运税|含税|含运费", text)):
                raise ValueError("请先确认预算按单价、商品合计还是含运税到手总价计算")
            return {}
        if (len(found) != 1 or len(quantities) > 1
                or re.search(r"如果|并非|不是|例如|以上|左右|起步|或者|还是|假设|[“”「」]", text)):
            raise ValueError("预算口径或数量有歧义，请先向买家核实")
        label, amount, unit = found[0]
        scope = ("unit" if label in ("商品单价", "单价", "每件")
                 else "subtotal" if label.startswith("商品") else "landed")
        currency = {"元": "CNY", "人民币": "CNY", "美元": "USD", "欧元": "EUR", "日元": "JPY"}.get(unit, unit.upper())
        terms = dict(price_scope=scope, price_max_major=float(amount), target_currency=currency)
        if args["price_max_major"] is not None and args["price_max_major"] != float(amount):
            raise ValueError("金额与买家指定上限不一致，请核对预算")
        if quantities:
            raw = quantities[0].replace("两", "二")
            terms["quantity"] = int(raw) if raw.isdecimal() else "一二三四五六七八九十".index(raw)+1
        if self.goal.destination:
            terms["ship_to"] = self.goal.destination
        return terms

    def group(self, scope, spec):
        """同轮同类型、同硬约束共享补搜次数，控制器和规划器按同一口径判断。"""
        goal = self.goal if self.owner == scope[1:3] else SearchGoal()
        kind = spec.product_type or goal.kind or spec.intent.kind
        return (scope, kind or spec.category or spec.normalized_query, spec.product_type,
                spec.category, spec.ship_to, spec.target_currency, spec.price_max_major,
                spec.price_scope, spec.quantity, spec.sku_spec, spec.max_weight_kg, frozenset(spec.required_material_tags),
                frozenset(spec.excluded_material_tags))

    def assess(self, scope, spec, result, view, *, expanded=False):
        """只计算本次可见、可售、可报价的独立款。历史仅用来限制重复补搜。"""
        goal = self.goal if self.owner == scope[1:3] else SearchGoal()
        offers = spec.compare_platforms and result["recall_strategy"] == "platform_offers"
        exact = result["recall_strategy"] == "exact_id_lookup" or offers
        kind = spec.product_type or (None if exact else goal.kind or spec.intent.named_kind)
        requested = result.get("requested_identifiers", [])
        target = len({identifier.split("-S")[0] for identifier in requested}) if exact else goal.count
        if offers:
            target = 2
        positions, gaps, unique = [], set(), set()
        for position, card in enumerate(view["hits"], 1):
            gap = _evidence_gap(card, spec, kind)
            if gap:
                gaps.add(gap)
                continue
            key = card["product_id"] if exact else card.get("canonical_product_id") or card["product_id"]
            if offers:
                evidence = card.get("evidence") or {}
                key = card.get("source_platform")
                if (not key or not evidence.get("can_compare") or evidence.get("sku_id") != card["default_sku_id"]
                        or not card.get("canonical_product_id")
                        or card["canonical_product_id"] != view["hits"][0].get("canonical_product_id")):
                    gaps.add("mapping")
                    continue
            if key not in unique:
                unique.add(key)
                positions.append(position)

        def decision(action, reason, **extra):
            return dict(action=action, reason=reason, target=target, qualified=len(positions),
                        positions=positions, gaps=sorted(gaps), expanded=expanded,
                        guidance=_GUIDANCE[action], **extra)

        if goal.budget is not None and goal.no_budget:
            return decision("clarify", "ambiguous_budget")
        if goal.budget is not None and (goal.budget != spec.price_max_major or goal.currency != spec.target_currency):
            return decision("correct", "budget_mismatch")
        if goal.destination and goal.destination != spec.ship_to:
            return decision("correct", "destination_mismatch")
        if goal.no_budget and spec.price_max_major is not None:
            return decision("correct", "unexpected_price_limit")
        if goal.landed and not spec.ship_to:
            return decision("clarify", "destination_required")
        if view.get("incomplete") or (view.get("next_offset") is not None and (exact or len(positions) < target)):
            return decision("read_page", "paged_evidence")
        if offers:
            if result.get("comparison_status") == "comparable" and len(positions) >= target and not gaps:
                return decision("compare", "verified_platform_offers")
            return decision("report", "insufficient_platform_evidence")
        if exact:
            if result.get("missing_identifiers") or result.get("filtered_out") or not positions or gaps:
                return decision("report", "exact_incomplete")
            if result["total_candidates"] > len(view["hits"]) and spec.top_k < 50:
                return decision("increase_limit", "exact_truncated", next_top_k=min(50, result["total_candidates"]))
            if len(positions) < target:
                return decision("report", "exact_incomplete")
            return decision("report", "exact_checked")

        if goal.kind and spec.product_type and goal.kind != spec.product_type:
            return decision("correct", "type_mismatch")
        recovery = result.get("recovery", {})
        if "ambiguous_type" in recovery.get("reasons", ()):
            return decision("clarify", "unclear_type")
        if recovery.get("status") == "confirm_intent" or "unconfirmed_use" in recovery.get("reasons", ()):
            return decision("clarify", "weak_candidates")
        if recovery.get("catalog_checked") and not result["hits"]:
            return decision("clarify", "hard_constraints" if result.get("filtered_out") else "catalog_checked")
        # 更换硬约束后独立规划。软偏好、返回数量、同类型改写不能无限重置预算。
        group = self.group(scope, spec)
        previous = next((n for key, n in reversed(self.history) if key == group), None)
        self.history.append((group, len(positions)))
        if not kind and not spec.category:
            return decision("clarify", "unclear_type")
        if len(positions) >= target:
            return decision("compare", "enough_distinct_products")
        if previous is not None and previous < target:
            reason = "no_progress" if len(positions) <= previous else "still_short"
            return decision("clarify", reason)
        if result["total_candidates"] > spec.top_k and spec.top_k < 50:
            limit = min(50, result["total_candidates"], spec.top_k + target - len(positions))
            return decision("increase_limit", "truncated", next_top_k=limit)
        if gaps.intersection({"price", "quote", "stock"}):
            return decision("verify", "incomplete_evidence")
        if not result["hits"] and result.get("filtered_out"):
            return decision("clarify", "hard_constraints")
        return decision("expand", "insufficient_matches")
