"""仅生成只读协商建议。一次只改一个条件，绝不把建议写入原搜索结果的商品列表。"""
from dataclasses import asdict, dataclass, replace
import hashlib
import json

from app.domain.catalog.sku_quote import SCOPES
from app.infrastructure.retrieval.bm25 import terms


@dataclass(frozen=True)
class Feedback:
    """仅在当前请求内使用。客户端只能借此缩小候选集。"""
    buyer: str
    skipped: frozenset[str] = frozenset()
    fixed_budget: bool = False
    brands: frozenset[str] = frozenset()
    rejected_ids: frozenset[str] = frozenset()

    def token(self, canonical, product_id):
        key = ["canonical", canonical] if canonical else ["product", product_id]
        return hashlib.sha256(json.dumps([self.buyer, key]).encode()).hexdigest()

    def rejects(self, canonical, pid, brand):
        name = (brand or "").strip().casefold()
        return (pid in self.rejected_ids or bool(self.brands and (not name or name in self.brands))
                or bool(self.skipped and self.token(canonical, pid) in self.skipped))

    def excludes(self, product):
        return self.rejects(product.identity, product.product_id, product.brand)


@dataclass(frozen=True)
class Proposal:
    change: str
    query: object
    quote: dict
    summary: dict
    stock: int

    def preview(self, buyer, original, flexible, feedback=None):
        # 指纹只用于辨别条件漂移，不能充当身份凭据或订单授权。
        content = [buyer, asdict(original), flexible, self.change, self.stock, self.quote["quote_id"], self.summary]
        if feedback:
            content.extend([sorted(feedback.skipped), feedback.fixed_budget])
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        result = dict(self.summary, choice=digest)
        if feedback and self.change == "spec":
            result["skip_token"] = feedback.token(self.quote["canonical_product_id"], self.quote["product_id"])
        return result


def propose(engine, products, spec, kind, flexible=False):
    """只在已确认品类内评估其他可售规格。不能同时去掉规格和提高预算。"""
    if spec.exact_identifiers() or spec.compare_platforms or spec.intent.accessory:
        return []
    trials = []
    if flexible and spec.sku_spec:
        trials.append(("spec", replace(spec, sku_spec=None, product_type=kind)))
    if spec.price_max_major is not None and not (engine.feedback and engine.feedback.fixed_budget):
        trials.append(("budget", replace(spec, price_max_major=None, product_type=kind)))
    proposals = []
    for change, trial in trials:
        options = []
        requested = set(terms(spec.sku_spec or ""))
        for product in products:
            if product.mapping_conflict or product.effective_product_type != kind:
                continue
            if engine._reject_reason(product, trial):
                continue
            for sku in engine._eligible_skus(product, trial):
                quote = engine._pricing(product, sku, trial)
                amount = quote.get(SCOPES[trial.price_scope])
                if amount is None or quote.get("unavailable_reason"):
                    continue
                if change == "budget" and amount <= spec.price_max_major:
                    continue
                if change == "spec" and not sku.spec.strip():
                    continue
                overlap = len(requested.intersection(terms(sku.spec))) if change == "spec" else 0
                weight = (product.known_weight_kg or float("inf")) if spec.prefer_lightweight else 0
                key = (-overlap, weight, amount, product.product_id, sku.sku_id) if change == "spec" else (
                    amount, weight, product.product_id, sku.sku_id)
                options.append((key, product, sku, amount))
        if not options:
            continue
        _, product, sku, amount = min(options, key=lambda item: item[0])
        cap = amount if change == "budget" else spec.price_max_major
        selected = replace(trial, sku_id=sku.sku_id, price_max_major=cap)
        if engine._reject_reason(product, selected, primary=sku):
            continue
        quote = engine._pricing(product, sku, selected)
        summary = dict(change=change, kind=kind, currency=trial.target_currency,
                       price_scope=trial.price_scope, amount=amount, quantity=trial.quantity,
                       ship_to=trial.ship_to, original_cap=spec.price_max_major,
                       retained=[r.label() for r in spec.requirements])
        if change == "spec":
            summary.update(title=product.title, original_spec=spec.sku_spec, proposed_spec=sku.spec)
        else:
            summary.update(increase=round(amount - spec.price_max_major, 2))
        proposals.append(Proposal(change, selected, quote, summary, sku.stock))
    return proposals
