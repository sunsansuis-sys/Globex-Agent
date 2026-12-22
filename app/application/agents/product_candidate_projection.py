# -*- coding: utf-8 -*-
"""本轮商品投影：按品类替换查询批次，按买家指定顺序合并精确编号。"""
from __future__ import annotations

import copy
import re

_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9])P\d{4,}(?:-S\d+)?(?![A-Za-z0-9-])")


class ProductCandidateProjection:
    def __init__(self, raw_query: str):
        self.identifiers = list(dict.fromkeys(_IDENTIFIER.findall(raw_query.upper())))
        self._product_order = list(dict.fromkeys(identifier.split("-S", 1)[0] for identifier in self.identifiers))
        self._merge_exact = len(self._product_order) > 1
        self._cards: dict[str, dict] = {}
        self._references: dict[str, list[str]] = {}
        self._groups: dict[str, dict] = {}
        self._intents: dict[str, str] = {}
        self.has_result = False
        self.result: dict | None = None

    def verified_answer(self, text):
        """只核对本轮普通选购的可验证编号。精确查单、退货、无搜索上下文保持原语义。"""
        result = self.result or {}
        recovery = result.get("recovery") or {}
        if recovery.get("status") == "choose_category":
            return recovery["message"]
        if "pending" in result and not result.get("hits"):
            return recovery.get("message") or "本轮没有已核实的候选，请确认条件后再查。"
        if self.identifiers or not result or result.get("recall_strategy") == "exact_id_lookup":
            return text
        if not result.get("hits") and recovery.get("status") == "confirm_intent":
            return recovery["message"]
        ids = {p["product_id"].upper() for p in result.get("hits", [])}
        for p in result.get("hits", []):
            for sku in [p.get("sku_id"), p.get("default_sku_id"), *p.get("eligible_sku_ids", [])]:
                if isinstance(sku, str):
                    ids.add(sku.upper())
        if ids and any(ref not in ids for ref in _IDENTIFIER.findall(text.upper())):
            return "本轮仅核实了以下商品编号，请以商品卡片为准：" + "、".join(
                p["product_id"] for p in result["hits"])
        return text

    def _rank(self, card):
        product = card["product_id"].upper()
        identifiers = [identifier for identifier in self.identifiers if identifier.split("-S", 1)[0] == product]
        specific = [identifier for identifier in identifiers if "-S" in identifier]
        # 指定 SKU 时不能把同商品默认 SKU 的价格和图片口径冒充为请求的规格。
        if specific:
            selected = card.get("default_sku_id", "").upper()
            return self.identifiers.index(selected) if selected in specific else None
        return self.identifiers.index(product) if product in identifiers else None

    def _ordinary(self, result):
        conditions = result.pop("query_conditions", None) or {}
        hits = result["hits"]
        kinds = {card.get("product_type") for card in hits}
        query = conditions.get("query")
        kind = (conditions.get("product_type") or (next(iter(kinds)) if len(kinds) == 1 else None)
                or self._intents.get(query) or conditions.get("category") or query)
        if query and kind:
            self._intents[query] = kind
        if self._merge_exact or result.get("recall_strategy") == "exact_id_lookup" or not kind:
            self._groups.clear()
            self._intents.clear()
            return result
        if not hits:
            self._groups.pop(kind, None)
        else:
            self._groups[kind] = result
        if not self._groups or (len(self._groups) == 1 and hits):
            return result
        cards, refs = {}, []
        for label, batch in self._groups.items():
            for card in batch["hits"]:
                cards[card["product_id"].upper()] = dict(card, group_label=label)
            refs.extend(ref for ref in [batch.get("result_ref"), *batch.get("result_refs", [])] if ref)
        merged = dict(result, hits=list(cards.values()), total_candidates=len(cards), hit_count=len(cards),
                      result_refs=list(dict.fromkeys(refs)))
        merged.pop("result_ref", None)
        return merged

    def apply(self, payload: dict) -> bool:
        """只消费完整 product_search_tool.result；无命中信息的错误不伪装成空检索。"""
        if not isinstance(payload, dict) or payload.get("tool") != "product_search_tool":
            return False
        hits = payload.get("hits")
        if not isinstance(hits, list) or any(not isinstance(card, dict) or not isinstance(card.get("product_id"), str) for card in hits):
            return False
        self.has_result = True
        result = copy.deepcopy(payload)
        result.pop("tool", None)
        if not self._merge_exact or payload.get("recall_strategy") != "exact_id_lookup" or not hits:
            # 编号精查与普通批次隔离。
            self._cards.clear()
            self._references.clear()
            self.result = self._ordinary(result)
            return True

        self._groups.clear()
        result.pop("query_conditions", None)

        accepted = [card for card in hits if self._rank(card) is not None]
        if not accepted:
            self._cards.clear()
            self._references.clear()
        for rejected in payload.get("filtered_out", []):
            if isinstance(rejected, dict):
                product = str(rejected.get("product_id", "")).upper()
                self._cards.pop(product, None)
                self._references.pop(product, None)
        refs = [ref for ref in [payload.get("result_ref"), *payload.get("result_refs", [])] if isinstance(ref, str) and ref]
        for card in accepted:
            product = card["product_id"].upper()
            old = self._cards.get(product)
            if old is not None and self._rank(old) < self._rank(card):
                continue
            self._cards[product] = copy.deepcopy(card)
            self._references[product] = list(dict.fromkeys(refs))
        ordered = [product for product in self._product_order if product in self._cards]
        result["hits"] = [copy.deepcopy(self._cards[product]) for product in ordered]
        result["hit_count"] = len(ordered)
        result["total_candidates"] = len(ordered)
        result["requested_identifiers"] = list(self.identifiers)
        result["result_refs"] = list(dict.fromkeys(ref for product in ordered for ref in self._references.get(product, [])))
        # 合并结果没有单个原工具引用能代表全部事实，不能误指最后完成的那张卡。
        result.pop("result_ref", None)
        if len(result["result_refs"]) == 1:
            result["result_ref"] = result["result_refs"][0]
        self.result = result
        return True
