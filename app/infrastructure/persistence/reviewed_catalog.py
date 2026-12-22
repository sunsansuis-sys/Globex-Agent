"""读取人工复核过的离线补录包。批准摘要来自独立代码审查，不信任包内自报的状态。"""
from dataclasses import replace
from hashlib import sha256
import json
import re

from app.domain.catalog.facts import has_specification, model_code, reconcile

# 默认关闭。审核员核对原始凭证和目录版本后，才可单独提交批准的包摘要。
APPROVED_SHA256 = ""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("补录字段重复")
        result[key] = value
    return result


def apply_review(products, catalog_digest, payload, approved_digest):
    """原子构造候选目录。任何一条不合规都拒绝整包，不改写输入或解除原映射隔离。"""
    if sha256(payload).hexdigest() != approved_digest:
        raise ValueError("补录包未获批准或内容变化")
    doc = json.loads(payload, object_pairs_hook=_unique)
    if (not isinstance(doc, dict) or set(doc) != {"catalog_sha256", "entries"}
            or doc["catalog_sha256"] != catalog_digest or not isinstance(doc["entries"], list)
            or not doc["entries"]):
        raise ValueError("补录包结构或目录版本不匹配")
    by_id = {p.product_id: p for p in reconcile(products)}
    if len(by_id) != len(products):
        raise ValueError("商品编号重复")
    seen = set()
    required = {"product_id", "source_platform", "external_product_id", "reference"}
    for entry in doc["entries"]:
        if (not isinstance(entry, dict) or not required <= entry.keys()
                or not entry.keys() - required <= {"model", "weight_g"}
                or not all(isinstance(entry[k], str) and entry[k].strip() for k in required)
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,47}", entry["reference"])):
            raise ValueError("补录字段或凭证编号无效")
        pid = entry["product_id"]
        p = by_id.get(pid)
        if (not p or pid in seen or p.source_platform != entry["source_platform"]
                or p.external_product_id != entry["external_product_id"]):
            raise ValueError("补录商品重复或平台身份不匹配")
        seen.add(pid)
        fields = []
        if "model" in entry:
            code = entry["model"]
            if (has_specification(p) or p.model_spec or not isinstance(code, str)
                    or not re.fullmatch(r"[A-Z]{2,10}(?:-[0-9]+)+", code) or len(code) > 48):
                raise ValueError("型号无效或已有规格")
            # 型号和规格分开，不能仅凭已复核的型号开启同款比较。
            p = replace(p, model_spec={"model": code})
            if model_code(p) != code.casefold():
                raise ValueError("型号与标题不一致")
            fields.append("model")
        if "weight_g" in entry:
            grams = entry["weight_g"]
            if p.known_weight_kg is not None or type(grams) is not int or not 1 <= grams <= 1_000_000:
                raise ValueError("重量无效或已有一致重量")
            p = replace(p, weight_kg=grams / 1000)
            if p.weight_conflict:
                raise ValueError("补录与原始重量依据仍有冲突")
            fields.append("weight")
        if not fields:
            raise ValueError("空补录")
        by_id[pid] = replace(p, review_reference=entry["reference"], reviewed_fields=tuple(fields))
    return reconcile(list(by_id.values()))
