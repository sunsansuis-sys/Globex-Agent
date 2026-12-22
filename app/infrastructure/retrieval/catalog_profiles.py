"""从目录自身构建跨语言的稀疏品类向量。只提供排序建议，不生成商品事实。"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import log
from threading import Lock
import unicodedata

from app.infrastructure.retrieval.bm25 import terms


def _words(text):
    # 沿用 BM25 的汉字和假名二元词；拉丁词用重音归一和字符片段覆盖词形变化。
    for term in terms(text):
        if not term.isalpha() or not 2 <= len(term) <= 48:
            continue
        if term.isascii() and len(term) < 4:
            continue
        yield "".join(c for c in unicodedata.normalize("NFD", term)
                      if not unicodedata.combining(c))


def _features(word):
    yield word
    if len(word) >= 6:
        for i in range(len(word) - 3):
            yield "#" + word[i:i + 4]


@dataclass(frozen=True)
class ProfileMatch:
    kind: str | None
    status: str
    support: int = 0


class CatalogProfiles:
    """一个仓储快照对应一个索引。不同语言通过有效品类共享坐标，库存与价格不入索引。"""

    def __init__(self, products):
        self._products = tuple(products)
        self._lock = Lock()
        self._index = None

    @property
    def size(self):
        return len(self._products)

    def _build(self):
        postings = defaultdict(set)
        kinds = set()
        seen = set()
        documents = []
        languages = []
        families = defaultdict(set)
        for product in self._products:
            kind = product.effective_product_type
            if not kind or product.mapping_conflict:
                continue
            # 相同描述或同一商品的重复上架不能制造额外票数。
            key = (kind, product.title, product.description)
            if key in seen:
                continue
            seen.add(key)
            kinds.add(kind)
            doc = len(documents)
            documents.append(kind)
            language = product.source_language or "default"
            languages.append(language)
            families[language].add(kind)
            words = set(_words(product.title + " " + product.description))
            words.difference_update(_words(product.brand))
            for word in words:
                for feature in _features(word):
                    postings[feature].add(doc)
        # 文档频率按品类统计，舍弃跨多数品类的目录样板话术。
        index = {}
        for token, ids in postings.items():
            frequency = len({documents[i] for i in ids})
            if frequency <= max(2, len(kinds) // 5):
                # 单一语言里的常用词在全库中可能很罕见，分语种再过滤一次。
                local = defaultdict(set)
                for i in ids:
                    local[languages[i]].add(documents[i])
                useful = tuple(sorted(i for i in ids if len(local[languages[i]]) <=
                                      max(2, len(families[languages[i]]) // 8)))
                if useful:
                    index[token] = (useful, max(1.0, log((len(kinds) + 1) / frequency)))
        return index, documents

    def match(self, query):
        if self._index is None:
            with self._lock:
                if self._index is None:
                    self._index = self._build()
        index, documents = self._index
        scores, counts = Counter(), Counter()
        words = set(_words(query))
        for word in sorted(words):
            features = set(_features(word))
            partial = Counter()
            exact = {}
            for feature in sorted(features):
                entry = index.get(feature)
                if not entry:
                    continue
                group, weight = entry
                for doc in group:
                    if feature == word:
                        exact[doc] = weight
                    else:
                        partial[doc] += weight
            # 同一个词即使有多个片段，也只贡献一份独立证据。
            for doc in sorted(exact.keys() | partial.keys()):
                value = exact.get(doc, partial[doc] / len(features))
                if value >= 1:
                    scores[doc] += value
                    counts[doc] += 1
        # 同一条目录记录中共同出现的独立词才可互相佐证。跨语言、跨变体只取最强一条。
        leaders = {}
        for doc, score in scores.items():
            kind = documents[doc]
            leaders[kind] = max(leaders.get(kind, (0, 0)), (score, counts[doc]))
        if not leaders:
            return ProfileMatch(None, "insufficient")
        ranked = sorted(leaders, key=leaders.get, reverse=True)
        best = ranked[0]
        strength, support = leaders[best]
        # 只有同一条记录覆盖至少一半有效查询词，才可改变原排序。
        if support < 2 or support * 2 < len(words):
            return ProfileMatch(None, "insufficient")
        if len(ranked) > 1 and strength <= leaders[ranked[1]][0] * 1.35:
            return ProfileMatch(None, "ambiguous")
        return ProfileMatch(best, "matched", support)
