"""目录事实归一化与同款映射核验。平台报价、履约及库存永不跨商品继承。"""
from collections import defaultdict
from dataclasses import replace
from datetime import date
import math
import re
import unicodedata

from app.domain.catalog.product import Product


def clean(text):
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def model_key(model):
    # 本地化名称不参与比较，保留型号、数值、单位。没有数值的任意字典不能证明同款。
    if isinstance(model, dict):
        value = model.get("value")
        if type(value) not in (str, int, float) or (isinstance(value, float) and not math.isfinite(value)):
            value = ""
        return (clean(model.get("model") or ""), clean(value), clean(model.get("unit") or ""))
    return clean(model) if isinstance(model, str) else ""


def model_code(p: Product) -> str:
    # 比对跨语言标题中可独立辨认的型号，容量、颜色等单一属性不足以证明同款。
    codes = set(re.findall(r"(?<![a-z0-9])[a-z]{2,10}(?:-\d+)+(?![a-z0-9-])", clean(p.title)))
    if isinstance(p.model_spec, dict) and p.model_spec.get("model"):
        codes.add(clean(p.model_spec["model"]))
    return next(iter(codes)) if len(codes) == 1 else ""


def has_specification(p: Product) -> bool:
    key = model_key(p.model_spec)
    return bool(key[1]) if isinstance(key, tuple) else bool(key)


def can_compare(p: Product) -> bool:
    return bool(p.identity and p.brand.strip() and p.category.strip() and model_code(p)
                and has_specification(p) and p.effective_product_type and not p.weight_conflict
                and p.source_platform.strip() and p.external_product_id.strip())


def signature(p: Product):
    return (clean(p.brand), clean(p.category), model_key(p.model_spec), model_code(p),
            tuple(sorted(clean(tag) for tag in p.material_tags)), p.known_weight_kg,
            tuple(sorted(known_dimensions(p).items())), clean(p.origin_country), p.effective_product_type)


def reconcile(products):
    """同一个映射指向互斥属性时隔离整组；不能仅凭标题把无映射商品连在一起。"""
    fields = ("brand", "category", "model_spec", "model_code", "material_tags",
              "weight", "dimensions", "origin", "product_type")
    groups = defaultdict(set)
    listings = defaultdict(set)
    problems = defaultdict(set)
    for p in products:
        key = (p.canonical_product_id or p.rejected_mapping).strip()
        if not key:
            continue
        groups[key].add(signature(p))
        if p.mapping_conflict:
            problems[key].update(p.conflict_fields or ("mapping",))
        if p.source_platform.strip() and p.external_product_id.strip():
            listings[clean(p.source_platform), p.external_product_id.strip()].add(key)
    for keys in listings.values():
        if len(keys) > 1:
            for key in keys:
                problems[key].add("listing")
    for key, values in groups.items():
        if len(values) > 1:
            for field, column in zip(fields, zip(*values), strict=True):
                if len(set(column)) > 1:
                    problems[key].add(field)
    result = []
    for p in products:
        key = (p.canonical_product_id or p.rejected_mapping).strip()
        if problems.get(key):
            p = replace(p, canonical_product_id="", rejected_mapping=key, mapping_conflict=True,
                        conflict_fields=tuple(sorted(problems[key])))
        result.append(p)
    return result


# 仅抽取明确标注的规格，不把标题中的承重、适配尺寸或包装重量当作净重。
_MEASURE = re.compile(r"(?<![a-z0-9.\-])(\d+(?:\.\d+)?)\s*(mah|ml|l|w)(?![a-z0-9])", re.I)
_UNITS = {"mah": "mAh", "ml": "mL", "l": "L", "w": "W"}


def specification_clues(p):
    """缺少结构化规格时展示原商品的数值线索，不作为同款凭证或硬过滤依据。"""
    if has_specification(p):
        return []
    texts = [("title", p.title)]
    texts.extend(("highlight", h.detail) for h in p.highlights
                 if clean(h.label) in {"容量", "电池容量", "功率", "规格", "capacity", "power"})
    entries = {}
    for source, text in texts:
        for number, unit in _MEASURE.findall(unicodedata.normalize("NFKC", text)):
            value = float(number)
            if 0 < value <= 1_000_000:
                entries.setdefault((value, _UNITS[unit.casefold()]), source)
    return [dict(value=value, unit=unit, source=source) for (value, unit), source in entries.items()][:4]


def known_dimensions(p):
    return {k: v for k, v in p.dimensions_cm.items()
            if k in ("length", "width", "height") and type(v) in (int, float)
            and math.isfinite(v) and v > 0}


def variant_specification(sku):
    """原始销售规格归属于单独 SKU，不能当作商品型号或同款映射依据。"""
    raw = sku.spec.strip() if isinstance(sku.spec, str) else ""
    if not raw or len(raw) > 96 or clean(raw) in {"未知", "无", "-", "n/a", "null", "unknown"}:
        return None
    kind = "edition" if raw.endswith("版") else "option"
    return {"source": "sku", "sku_id": sku.sku_id, "value": raw, "kind": kind}


def evidence(p, sku, spec):
    """价格见 pricing；这里只发布结构化依据的字段路径，绝不从推荐文案反推事实。"""
    try:
        updated = date.fromisoformat(p.updated_at).isoformat()
    except (ValueError, TypeError):
        updated = None
    missing = []
    for field, value in (("material_tags", p.material_tags), ("known_weight_kg", p.known_weight_kg),
                         ("dimensions_cm", len(known_dimensions(p)) == 3), ("product_type", p.effective_product_type),
                         ("updated_at", updated), ("external_product_id", p.external_product_id)):
        if not value:
            missing.append(field)
    if not has_specification(p):
        missing.append("model_spec")
    checks = ["sku_id", "stock"]
    if spec.ship_to:
        checks.append("ships_to")
    if spec.price_max_major is not None:
        checks.append("price_scope")
    if spec.product_type:
        checks.append("product_type")
    if spec.max_weight_kg is not None:
        checks.append("known_weight_kg")
    if spec.required_material_tags or spec.excluded_material_tags:
        checks.append("material_tags")
    if spec.sku_spec:
        checks.append("spec")
    if spec.category:
        checks.append("category")
    kind = spec.intent.kind
    basis = ("platform_offer" if spec.compare_platforms else "identifier" if spec.exact_identifiers()
             else "type" if spec.product_type or (kind and kind == p.effective_product_type)
             else "candidate")
    return {
        **({"verified_requirements": [r.label() for r in spec.requirements]} if spec.requirements else {}),
        "basis": basis,
        "type_match": ("explicit" if spec.product_type else "context" if spec.intent.contextual else "name")
                      if basis == "type" else None,
        "model_code": model_code(p) or None, "can_compare": can_compare(p),
        "product_id": p.product_id, "sku_id": sku.sku_id,
        "platform": p.source_platform, "listing": p.external_product_id,
        "catalog_date": updated, "source_language": p.source_language,
        "source": "catalog_snapshot", "stock_source": "inventory_snapshot",
        "type_source": ("declared" if p.product_type else "title_or_category") if p.effective_product_type else "unknown",
        "mapping": "conflict" if p.mapping_conflict else "catalog" if p.identity else "unknown",
        "weight_conflict": p.weight_conflict, "conflict_fields": list(p.conflict_fields),
        **({"review": {"reference": p.review_reference, "fields": list(p.reviewed_fields)}}
           if p.review_reference else {}),
        "spec_clues": specification_clues(p),
        "variant_spec": variant_specification(sku) if not has_specification(p) else None,
        "unknown": [*missing, "warranty", "delivery_date"],
        "checked": checks, "warranty": None, "delivery_date": None,
    }
