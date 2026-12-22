"""从原始查询识别目录品牌和独立型号。与品类、预算过滤取交集。"""
import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple

from app.domain.catalog.facts import model_code


class Selection(NamedTuple):
    brands: frozenset[str]
    models: frozenset[str]
    excluded: frozenset[str]

    def reject(self, product):
        brand = product.brand.casefold()
        if brand in self.excluded or (self.brands and brand not in self.brands):
            return "brand_mismatch"
        if self.models or self.excluded:
            code = model_code(product)
            if code in self.excluded or (self.models and code not in self.models):
                return "model_mismatch"
        return None


@lru_cache(maxsize=16)
def _pattern(brands):
    # Atlas-01 等目录品牌也符合型号正则，先按完整品牌匹配。
    names = sorted(map(re.escape, brands), key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(names + [r"[a-z]{2,10}(?:-\d+)+"]) + r")(?![a-z0-9-])")


def selection(query, brands):
    query = unicodedata.normalize("NFKC", query).casefold()
    required, models, excluded = set(), set(), set()
    # 明示但目录未知的品牌也要保留，避免降级为任意同类商品。
    for match in re.finditer(r"(?:品牌|\bbrand)\s*[:：]\s*([a-z][a-z0-9-]*)", query):
        if match[1] not in brands:
            required.add(match[1])
    for match in _pattern(brands).finditer(query):
        name = match.group()
        prefix = query[:match.start()].rstrip()
        if re.search(r"(?:不要|排除|不买|不选|不是|拒绝|\bnot|\bexcept|\bexclude|\bwithout)\s*(?:品牌|型号)?[:：]?\s*$", prefix):
            excluded.add(name)
        elif not re.search(r"(?:类似|相似于|仿|\blike|\bsimilar to)$", prefix):
            (required if name in brands else models).add(name)
    return Selection(frozenset(required), frozenset(models), frozenset(excluded))
