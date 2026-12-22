"""用买家收藏及本分项的正反馈做基于内容的近邻推荐。特征仅取当前目录。"""
from collections.abc import Mapping
from heapq import nlargest
from math import sqrt

from app.application.usecases.bundle import Bundle
from app.domain.catalog.product import Product


def _features(product: Product) -> set[tuple[str, str]]:
    fields = [("brand", product.brand), ("type", product.effective_product_type),
              ("category", product.category)]
    fields.extend(("material", tag) for tag in product.material_tags)
    return {(key, value.strip().casefold()) for key, value in fields if value and value.strip()}


def _similarity(left, right) -> float:
    common = left & right
    # 单凭同属一个大类推不出喜欢，跨品类也不凭同一品牌推断。
    if not any(k in ("category", "type") for k, _ in common) or len(common) < 2:
        return 0.0
    return len(common) / sqrt(len(left) * len(right))


def infer_preferences(plan: Bundle, products: Mapping[str, Product], favorites: set[str]):
    """返回每个候选的 0 至 40 分软偏好与证据。硬性选择由求解器单独执行。"""
    vectors = {pid: _features(p) for pid, p in products.items() if not p.mapping_conflict}
    signals = {}
    for item in plan.items:
        positive = favorites | {c.product_id for c in item.candidates
                                if c.action in ("prefer", "keep") and c.product_id in vectors
                                and products[c.product_id].find_sku(c.sku_id)}
        # 排除只约束具体规格，不把同款其他颜色或同品牌一并判为不喜欢。
        references = positive & vectors.keys()
        purpose = item.purpose.casefold()
        for candidate in item.candidates:
            pid, sid = candidate.product_id, candidate.sku_id
            if pid not in vectors or candidate.action == "exclude":
                continue
            product = products[pid]
            sku = product.find_sku(sid)
            if not sku:
                continue
            reasons = []
            score = 0
            if pid in favorites:
                score = 28
                reasons.append("favorite")
            else:
                neighbors = nlargest(3, (_similarity(vectors[pid], vectors[other])
                                         for other in references if other != pid))
                weights = [w for w in neighbors if w > 0]
                if weights:
                    score = round(20 * sum(w * w for w in weights) / sum(weights))
                    if score:
                        reasons.append("similar")
            # 用途只认完整字段或标题中的原文，不猜测未给出的材质、场景或尺码。
            facts = (product.category, product.effective_product_type, product.brand, sku.spec,
                     *product.material_tags)
            if (any(value and purpose == value.strip().casefold() for value in facts)
                    or len(purpose) >= 2 and purpose in product.title.casefold()):
                score += 12
                reasons.append("match")
            signals[item.item_id, pid, sid] = score, reasons
    return signals

