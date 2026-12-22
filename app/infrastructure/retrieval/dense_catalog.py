"""本地用途向量索引。按文本增量编码，支持商品精排，不缓存买家文本、库存或报价。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import sqlite3

import numpy as np

from app.domain.catalog.ports.retrieval_ports import EmbeddingClient
from app.infrastructure.embedding.bge_worker import DIMENSION


@dataclass(frozen=True)
class SemanticMatch:
    kind: str | None
    score: float
    gap: float
    ranking: ItemRanking | None = None


def _purpose(product):
    return re.split(r"[。！？]|(?<!\d)\.(?:\s|$)", product.description.strip(), maxsplit=1)[0][:384]


def _detail(product):
    return product.title[:128] + "。" + product.description[:384]


@dataclass(frozen=True)
class ItemRanking:
    """仅在本次请求中持有各文本分数，不持久化查询或将向量传给工具。"""
    positions: dict[str, int]
    scores: np.ndarray
    provider: str = "bge_m3"

    def rank(self, scored, kind):
        rows = []
        support = {}
        for _, product in scored:
            label = product.effective_product_type
            if not label or product.mapping_conflict or (kind and label != kind):
                continue
            purpose = _purpose(product)
            i = self.positions.get(purpose)
            j = self.positions.get(_detail(product))
            # 缺失用途或索引与商品描述不一致时，不能沿用旧商品分数。
            if not purpose or i is None or j is None:
                continue
            intent, detail = float(self.scores[i]), float(self.scores[j])
            # 辅助描述只作佐证，门槛低于最终候选，多个规格的重复模板只计一次。
            if intent >= .50:
                support.setdefault(label, set()).add(i)
            rows.append((intent, detail, label, product))
        # 已推断品类时弱匹配须有旁证。未确认品类时保留高于底线的词法候选，
        # 由上层强制标注 confirm_intent，不因此推断品类或赋予已核实状态。
        # 共用用途模板的不同配置仍可由完整商品描述提供独立证据。
        kept = [(.5 * intent + .5 * detail, product)
                for intent, detail, label, product in rows
                if (intent >= .50 and detail >= .60) or intent >= .65
                or (kind and intent >= .55 and len(support.get(label, ())) >= 2)
                or (not kind and intent >= .57)]
        kept.sort(key=lambda item: -item[0])
        return kept


def documents(products):
    """一个用途只占一行，多规格、重复平台不能放大权重。"""
    rows = set()
    for product in products:
        kind = product.effective_product_type
        if not kind or product.mapping_conflict:
            continue
        purpose = _purpose(product)
        if purpose:
            rows.add((kind, f"{kind}。{purpose}"))
    return sorted(rows)


def _unit(vector, dimension=DIMENSION):
    values = np.asarray(vector, dtype="<f4")
    if values.shape != (dimension,) or not np.isfinite(values).all() or abs(np.linalg.norm(values) - 1) > .005:
        raise ValueError(f"模型须返回归一化的 {dimension} 维向量")
    return values


def _cache(path, keys, updates=None, dimension=DIMENSION):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS purpose (digest TEXT PRIMARY KEY, vector BLOB NOT NULL)")
            if updates is not None:
                db.executemany("INSERT OR REPLACE INTO purpose VALUES (?,?)", updates)
                return
            result = {}
            for key in keys:
                row = db.execute("SELECT vector FROM purpose WHERE digest=?", (key,)).fetchone()
                if row:
                    try:
                        result[key] = _unit(np.frombuffer(row[0], dtype="<f4"), dimension)
                    except (TypeError, ValueError):
                        continue
            return result
    finally:
        db.close()


class DenseCatalog:
    def __init__(self, client, kinds, vectors, encoded):
        self.client = client
        self.kinds = tuple(kinds)
        self.vectors = np.stack(vectors)
        self.encoded = encoded
        self.item_vectors = None
        self.positions = {}

    @classmethod
    async def build(cls, products, client: EmbeddingClient, version: str, cache_path: Path, *, rank_items=False):
        if not version:
            raise ValueError("缺少模型版本")
        products = list(products)
        rows = documents(products)
        if len({kind for kind, _ in rows}) < 2:
            raise ValueError("没有足够品类供比较")
        texts = [text for _, text in rows]
        if rank_items:
            item_texts = sorted({t for p in products if not p.mapping_conflict
                                 for t in (_purpose(p), _detail(p)) if t.strip()})
            texts = list(dict.fromkeys([*texts, *item_texts]))
        keys = [sha256(("purpose-v1\0" + version + "\0" + text).encode()).hexdigest() for text in texts]
        dimension = getattr(client, "catalog_dimension", DIMENSION)
        found = await asyncio.to_thread(_cache, cache_path, keys, dimension=dimension)
        pending = [(key, text) for key, text in zip(keys, texts, strict=True) if key not in found]
        for start in range(0, len(pending), 32):
            batch = pending[start:start+32]
            vectors = await client.embed_batch([text for _, text in batch])
            updates = {key: _unit(v, dimension) for (key, _), v in zip(batch, vectors, strict=True)}
            await asyncio.to_thread(_cache, cache_path, (), [(k, v.tobytes()) for k, v in updates.items()])
            found.update(updates)
        by_text = {text: found[key] for text, key in zip(texts, keys, strict=True)}
        index = cls(client, [k for k, _ in rows], [by_text[t] for _, t in rows], len(pending))
        if rank_items and item_texts:
            index.item_vectors = np.stack([by_text[t] for t in item_texts])
            index.positions = {text: i for i, text in enumerate(item_texts)}
        return index

    def classify(self, vector):
        scores = np.einsum("ij,j->i", self.vectors, _unit(vector, self.vectors.shape[1]))
        # 比较不同品类的最高分，不把同款或同品类的另一条描述当作竞争品类。
        best = {}
        for kind, score in zip(self.kinds, scores, strict=True):
            best[kind] = max(float(score), best.get(kind, -2.0))
        (kind, score), (_, second) = sorted(best.items(), key=lambda item: -item[1])[:2]
        gap = score - second
        ranking = None
        if self.item_vectors is not None:
            ranking = ItemRanking(self.positions, np.einsum("ij,j->i", self.item_vectors, _unit(vector, self.vectors.shape[1])),
                                  getattr(self.client, "catalog_provider", "bge_m3"))
        return SemanticMatch(kind if score >= .60 and gap >= .020 else None, score, gap, ranking)

    async def match(self, text):
        return self.classify(await self.client.embed(text))
