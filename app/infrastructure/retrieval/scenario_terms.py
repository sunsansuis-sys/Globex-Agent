"""仅供显式选择的离线候选使用。由商品目录计算查询补词，不读取评测题面、金标或其他用户请求。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
import math
import re
import unicodedata

from app.domain.catalog.product_search_spec import ProductSearchSpec

HAN = re.compile(r"[\u3400-\u9fff]")
TITLE = re.compile(r"[\u3400-\u9fff]{2,16}")
WORD = re.compile(r"[a-z]+(?:[-_][a-z]+)*")
# 功能词只用于限制补词证据，传给 BM25 的原句保持不变。
STOP = frozenset("我的了是有没有想给来个看在着用可以能好还要和一下找里点把就到上时去这那也很它的是方便带些将什么")
EXPLICIT = re.compile(r"\d|不要|不含|排除|不能|不想|不用|无需|别用|拒绝|除了|而不是|换成|避免|别给|禁止|仅限|或者")


def chars(text):
    return frozenset(HAN.findall(unicodedata.normalize("NFKC", text))) - STOP


class ScenarioTerms:
    """按标题聚合同类商品证据，多个规格不能把同一组匹配放大。"""

    def __init__(self, products):
        entries = set()
        for product in products:
            match = TITLE.search(product.title)
            if not match:
                continue
            title = match.group()
            entries.add((product.brand.casefold(), title, chars(title+" "+product.description)))
        self.brands = {brand for brand, _, _ in entries if brand}
        self.postings = defaultdict(list)
        self.entries = []
        frequency = Counter()
        for brand, title, tokens in sorted(entries, key=lambda p:(p[0],p[1],sorted(p[2]))):
            i = len(self.entries)
            self.entries.append((brand, title))
            frequency.update(tokens)
            for token in tokens:
                self.postings[token].append(i)
        self.idf = {k: math.log1p(len(entries)/v) for k,v in frequency.items()}

    def matches(self, spec, expanded, hit):
        if expanded == spec:
            return False
        title = expanded.normalized_query[len(spec.normalized_query)+1:]
        brands = self.brands.intersection(WORD.findall(unicodedata.normalize("NFKC", spec.normalized_query).casefold()))
        return title in hit["title"] and (not brands or hit["brand"].casefold() in brands)

    def action(self, spec, expanded, original):
        """空召回可补救。已有结果必须提供独立支持，无明确品牌时只移动唯一命中。"""
        if expanded == spec or (original and self.matches(spec, expanded, original[0])):
            return "keep"
        if not original:
            return "search"
        matches = [h for h in original if self.matches(spec, expanded, h)]
        if not matches:
            # 不能用无原始证据的另一类商品覆盖前五名，未满时只在尾部补充。
            return "append" if len(original) < spec.top_k else "keep"
        query = unicodedata.normalize("NFKC", spec.normalized_query).casefold()
        if self.brands.intersection(WORD.findall(query)):
            return "search"
        return "promote" if len(matches) == 1 else "keep"

    def combine(self, spec, expanded, original, extra):
        """仅前移同标题结果，同一同款优先保留原卡片，不让扩展词任意重排尾部。"""
        action = self.action(spec, expanded, original)
        if action == "keep":
            return original
        pool = original if action == "promote" else (*original, *extra)
        promoted = [h for h in pool if self.matches(spec, expanded, h)]
        ordered = (*original, *promoted) if action == "append" else (*promoted, *original)
        by_identity = {}
        for hit in ordered:
            key = hit.get("canonical_product_id") or hit["product_id"]
            by_identity.setdefault(key,hit)
        return list(by_identity.values())[:spec.top_k]

    def expand(self, spec: ProductSearchSpec, *, minimum: int, margin: float) -> ProductSearchSpec:
        query = spec.normalized_query
        text = unicodedata.normalize("NFKC", query).casefold()
        evidence = chars(text)
        if (spec.exact_identifiers() or spec.sku_spec or spec.product_type or spec.preferred_product_type
                or EXPLICIT.search(text) or len(evidence) < 5):
            return spec
        explicit = self.brands.intersection(WORD.findall(text))
        if len(explicit) > 1:
            return spec
        score, counts = Counter(), Counter()
        for token in sorted(evidence):
            for i in self.postings.get(token, ()):
                brand, title = self.entries[i]
                if explicit and brand not in explicit:
                    continue
                counts[i] += 1
                score[i] += self.idf[token] * (1.5 if token in title else 1)
        # 用次强标题检验歧义。不能先删掉低覆盖竞品再计算领先幅度。
        best = {}
        for i,s in score.items():
            title = self.entries[i][1]
            best[title] = max(best.get(title, (0,0)), (s,counts[i]))
        if not best:
            return spec
        ranked = sorted(best, key=best.get, reverse=True)
        leader = ranked[0]
        strength, coverage = best[leader]
        if (coverage < minimum or leader in text or
                (len(ranked)>1 and strength <= best[ranked[1]][0]*(1+margin))):
            return spec
        # 只追加目录内的中文标题词。结构化限制、商品标识和报价均仍由检索用例核验。
        return replace(spec, normalized_query=query+" "+leader)
