"""F2 单次目录检索的筛选轨迹、可复算的分数和卡片事实。"""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from itertools import groupby
import math
import re

from app.domain.catalog.sku_quote import SCOPES

VERSION = "catalog-7-2-1-v2"
UNKNOWN = {
    "quote_unavailable": ("pricing.landed_total_major", "含运税估价"),
    "shipping_unknown": ("pricing.freight_major", "运费"),
    "tax_unknown": ("pricing.tariff_major", "税费"),
    "material_unknown": ("material_tags", "材质"),
    "weight_unknown": ("known_weight_kg", "重量"),
    "requirement_unknown": ("evidence.verified_requirements", "功能或参数"),
    "product_type_unknown": ("product_type", "品类"),
    "spec_unknown": ("pricing.spec", "销售规格"),
    "intent_unknown": ("evidence.basis", "用途匹配"),
}
PRICE_LABEL = {"unit": "单价", "subtotal": "商品合计", "landed": "含运税估价"}


def quote_gap(pricing):
    amounts = []
    for key, reason in (("subtotal_major", "quote_unavailable"), ("freight_major", "shipping_unknown"),
                        ("tariff_major", "tax_unknown"), ("landed_total_major", "quote_unavailable")):
        value = pricing.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            return reason
        amounts.append(Decimal(str(value)))
    if pricing.get("unavailable_reason") or sum(amounts[:3]) != amounts[3]:
        return "quote_unavailable"
    return None


APPAREL_FIELDS = (r"长袖|短袖|无袖", r"[黑白红蓝灰绿黄紫粉]色",
                  r"(?<![a-z0-9-])(?:xxs|xs|xxl|xl|s|m|l)(?![a-z0-9-])")


def incomplete_spec(requested, actual):
    if actual.strip().casefold() in {"", "默认", "未知", "标准款", "unknown", "n/a"}:
        return True
    missing = False
    for pattern in APPAREL_FIELDS:
        wanted = set(re.findall(pattern, requested.casefold()))
        found = set(re.findall(pattern, actual.casefold()))
        if wanted and found and not wanted.issubset(found):
            return False
        missing |= bool(wanted and not found)
    return missing


def apparel_terms(spec):
    # 尺码、袖长、颜色必须在同一个 SKU 核对，不能用标题或其他规格补齐。
    text = spec.normalized_query
    if not re.search(r"袖|衬衫|衣|T恤|卫衣|裙|裤|尺码|[sml]\s*码", text, re.I):
        return spec
    terms = []
    for pattern in APPAREL_FIELDS:
        if re.search(pattern, spec.sku_spec or "", re.I):
            continue
        values = {m[0] for m in re.finditer(pattern, text, re.I)
                  if not re.search(r"(?:不想要|不要|不选|排除|避免|不喜欢|不是)\s*$", text[:m.start()])}
        if len(values) == 1:
            terms.extend(values)
    return replace(spec, sku_spec=" ".join([spec.sku_spec or "", *terms]).strip()) if terms else spec


def fact(field, label, value):
    return dict(field=field, label=label, value=str(value))


def component(weight, raw, normalized):
    return dict(weight=weight, input=raw, points=round(weight * normalized, 6))


class Ranking:
    def __init__(self):
        self.recalled = {}
        self.reranked = []
        self.removed = {}
        self.scores = {}
        self.observed = datetime.now(timezone.utc).isoformat()

    def record(self, product, reason):
        pid = product.product_id
        self.recalled[pid] = product
        if reason:
            self.removed[pid] = reason
        else:
            self.removed.pop(pid, None)

    def rank(self, engine, scored, spec):
        # 召回和最终排序之间库存可能失效。只排序仍有合格规格的商品，
        # 并对同一组候选复用本次检查选中的规格。
        eligible = {}
        for _, product in scored:
            skus = engine._eligible_skus(product, spec)
            if skus:
                eligible[product.product_id] = skus[0]
            else:
                self.record(product, "no_eligible_sku")
        scored = [(score, p) for score, p in scored if p.product_id in eligible]
        if not scored:
            return []
        self.reranked = [p.product_id for _, p in scored]
        # 同分不一定同用途，原排序可能已有上下文分组。只比较连续同分、同类、同规格的报价。
        def group_key(row):
            raw, product = row
            sku = eligible[product.product_id]
            kind = product.effective_product_type or product.product_id
            return raw, kind, sku.spec.strip().casefold() or product.product_id

        position = 0
        # 价格只打破平局，最大贡献严格低于相邻相关性等级的分差。
        price_limit = min(1, 3.5 / len(scored))
        for _, group in groupby(scored, key=group_key):
            rows = list(group)
            prices = {}
            for _, p in rows:
                sku = eligible[p.product_id]
                prices[p.product_id] = engine._pricing(p, sku, spec)[SCOPES[spec.price_scope]]
            lo, hi = min(prices.values()), max(prices.values())
            relevance = 1 - position / len(scored)
            for raw, p in rows:
                preference = []
                if spec.preferred_product_type:
                    preference.append(float(spec.preferred_product_type == p.effective_product_type))
                if spec.prefer_lightweight:
                    preference.append(1 / (1 + p.known_weight_kg) if p.known_weight_kg else 0)
                soft = sum(preference) / len(preference) if preference else None
                price = prices[p.product_id]
                parts = dict(relevance=component(7, raw, relevance),
                             preference=component(2, soft, soft or 0),
                             price=component(price_limit, price, (hi-price)/(hi-lo) if hi > lo else 0))
                self.scores[p.product_id] = dict(
                    components=parts, total=round(sum(v["points"] for v in parts.values()), 6),
                    inputs=dict(position=position, count=len(scored), min_price=lo, max_price=hi,
                                preferred_type=spec.preferred_product_type, prefer_lightweight=spec.prefer_lightweight,
                                product_type=p.effective_product_type, weight_kg=p.known_weight_kg))
            position += len(rows)
        return sorted(scored, key=lambda row: -self.scores[row[1].product_id]["total"])

    def evidence(self, card, spec, reason=None):
        block = dict(task_revision=None, offer_id="", rank_version=VERSION, observed_at=self.observed,
                     eligibility="pending" if reason else "eligible", matched=[], unknown=[], tradeoffs=[],
                     components={}, total=0)
        if reason:
            block["unknown"].append(fact(*UNKNOWN[reason], "待核实"))
            return block
        q = card["pricing"]
        block["offer_id"] = q["quote_id"]
        block.update(self.scores.get(card["product_id"], {}))
        matched, unknown, tradeoffs = block["matched"], block["unknown"], block["tradeoffs"]
        key = SCOPES[spec.price_scope]
        if q["spec"]:
            matched.append(fact("pricing.spec", "销售规格", q["spec"]))
        matched.append(fact("pricing."+key, PRICE_LABEL[spec.price_scope], f'{q[key]:.2f} {q["currency"]}'))
        if spec.ship_to:
            matched.append(fact("ships_to", "配送地区", spec.ship_to))
        for field, label in (("category", "类目"), ("product_type", "品类")):
            if getattr(spec, field):
                matched.append(fact(field, label, card[field]))
        if spec.required_material_tags or spec.excluded_material_tags:
            matched.append(fact("material_tags", "材质", "、".join(card["material_tags"])))
        if spec.requirements:
            matched.append(fact("evidence.verified_requirements", "功能或参数",
                                "、".join(card["evidence"]["verified_requirements"])))
        sku = next(s for s in card["skus"] if s["sku_id"] == q["sku_id"])
        matched.append(fact(f'skus[{q["sku_id"]}].stock', "目录库存", sku["stock"]))
        if spec.prefer_lightweight or spec.max_weight_kg is not None:
            kg = card["known_weight_kg"]
            if kg:
                matched.append(fact("known_weight_kg", "重量", f"{kg:g} kg"))
            else:
                unknown.append(fact("known_weight_kg", "重量", "待核实"))
        if spec.preferred_product_type:
            actual = card["product_type"]
            target = unknown if not actual else matched if actual == spec.preferred_product_type else tradeoffs
            target.append(fact("product_type", "偏好品类" if target is matched else "实际品类", actual or "待核实"))
        if spec.price_scope != "landed":
            tradeoffs.append(fact("pricing.price_scope", "预算口径", PRICE_LABEL[spec.price_scope]+"未含运税"))
        else:
            tradeoffs.append(fact("pricing.freight_major", "估算运费", f'{q["freight_major"]:.2f} {q["currency"]}'))
        return block

    def finish(self, engine, result, spec):
        pending = []
        if (result.get("recovery") or {}).get("status") == "confirm_intent":
            for card in result["hits"]:
                self.removed[card["product_id"]] = "requirement_unknown" if card["evidence"].get("title_only") else "intent_unknown"
            result.update(hits=[], total_candidates=0)
            if "retrieval_stages" in result:
                result["retrieval_stages"]["ranked_candidates"] = []
        display = []
        for card in result["hits"]:
            display.append(card["product_id"])
            self.removed.pop(card["product_id"], None)
            card["recommendation"] = self.evidence(card, spec)
        suggestions = []
        for pid, product in self.recalled.items():
            if pid in display:
                continue
            reason = self.removed.setdefault(pid, "cutoff" if pid in self.reranked else "relevance_or_recall_limit")
            if (reason in UNKNOWN and len(pending) < spec.top_k
                    and (not spec.ship_to or spec.ship_to in product.ships_to)
                    and not set(spec.excluded_material_tags).intersection(product.material_tags)
                    and engine._category_supported(product, spec)):
                pending.append(dict(product_id=pid, title=product.title, recommendation=self.evidence(None, spec, reason)))
            if (not display and not spec.exact_identifiers() and reason == "over_price_cap"
                    and not (engine.feedback and engine.feedback.fixed_budget) and not product.mapping_conflict):
                relaxed = replace(spec, price_max_major=None)
                if not engine._reject_reason(product, relaxed) and engine._category_supported(product, relaxed):
                    for sku in engine._eligible_skus(product, relaxed):
                        suggestions.append(engine._pricing(product, sku, relaxed)[SCOPES[spec.price_scope]])
        relaxations = []
        if suggestions:
            relaxations.append(f"仅将{PRICE_LABEL[spec.price_scope]}预算调至 {min(suggestions):.2f} {spec.target_currency}，确认后重查。")
        elif not display and not pending and result.get("recovery"):
            relaxations.append(result["recovery"]["message"])
        trace = dict(recall=list(self.recalled), rerank=self.reranked, display=display,
                     removed=self.removed, rank_version=VERSION)
        result.update(rank_trace=trace, pending=pending, relaxations=relaxations)
        return result
