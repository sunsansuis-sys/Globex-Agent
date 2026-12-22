"""商品检索的轮内治理。仅复用召回 ID 与分数，商品事实每次从目录重建。"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import time

from app.application.harness.loop_detector import DEFAULT_WINDOW
from app.application.harness.search_controller import SearchController
from app.application.harness.search_planner import SearchPlanner

_TTL_SECONDS = 30
_MAX_ENTRIES = 32
_MAX_VALUES = 8192


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).digest()


@dataclass
class _Turn:
    planner: SearchPlanner
    controller: SearchController
    original: str = field(default="", repr=False)
    category_question: dict | None = field(default=None, repr=False)
    entries: OrderedDict = field(default_factory=OrderedDict)
    pending: dict = field(default_factory=dict)
    history: list = field(default_factory=list)
    active: bool = True


_turn: ContextVar[_Turn | None] = ContextVar("product_search_turn", default=None)


@contextmanager
def search_turn(*, request="", owner=None):
    """主智能体及其子任务共享一次买家请求。结束时让继承上下文的迟到任务失效。"""
    planner = SearchPlanner(request, owner)
    state = _Turn(planner, SearchController(planner, request), original=request)
    token = _turn.set(state)
    try:
        yield
    finally:
        state.active = False
        state.original = ""
        state.category_question = None
        state.entries.clear()
        state.history.clear()
        state.planner.clear()
        state.controller.clear()
        _turn.reset(token)


def begin_search(ctx, catalog):
    turn = _turn.get()
    if not turn or not turn.active or not ctx or not ctx.buyer_id or not ctx.shopping_session_id:
        return None
    return SearchRun(turn, (catalog, ctx.buyer_id, ctx.shopping_session_id, ctx.session_fence))


@dataclass
class SearchRun:
    turn: _Turn
    scope: tuple
    reused: list[str] = field(default_factory=list)
    joined: list[str] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)

    def cached_stage(self, name, inputs):
        """仅读取本轮同输入的已完成结果，不发起新的外部请求。"""
        return self._cached(name, (self.scope, name, fingerprint(inputs)))

    def _cached(self, name, key):
        state = self.turn
        entry = state.entries.get(key)
        if state.active and entry and time.monotonic() < entry[0]:
            self.reused.append(name)
            state.entries.move_to_end(key)
            return list(entry[1])
        return None

    async def stage(self, name, inputs, compute):
        """同键并发合并。等待方取消不影响执行方，执行方失败时允许后续重试。"""
        state = self.turn
        key = self.scope, name, fingerprint(inputs)
        cached = self._cached(name, key)
        if cached is not None:
            return cached
        while key in state.pending:
            shared = await asyncio.shield(state.pending[key])
            if shared and state.active:
                self.joined.append(name)
                return list(shared)
        self.executed.append(name)
        done = state.pending[key] = asyncio.get_running_loop().create_future()
        shared = None
        try:
            values = await compute()
            # 空结果、降级哨兵、异常和取消均不留存。只允许不可变的数值、VectorHit 和排名元组。
            if values and state.active and len(values) <= _MAX_VALUES:
                shared = tuple(values)
                state.entries[key] = time.monotonic() + _TTL_SECONDS, shared
                if len(state.entries) > _MAX_ENTRIES:
                    state.entries.popitem(last=False)
            return values
        finally:
            state.pending.pop(key)
            done.set_result(shared)

    async def rank(self, name, inputs, products, compute, *, run_read=None):
        async def fetch():
            values = await run_read(name, compute, size=len(products)) if run_read else compute()
            return [(score, p.product_id) for score, p in values]
        ranked = await self.stage(name, inputs, fetch)
        current = {p.product_id: p for p in products}
        return [(score, current[pid]) for score, pid in ranked]

    def observe(self, spec, result, threshold):
        """先完成真实过滤和报价，再比较有序业务事实。相似文本从来不授权跳过检索。"""
        stats = {"executed": self.executed, "reused": self.reused, "joined": self.joined,
                 "relation": "new", "unchanged": 1, "converge": False}
        if not self.turn.active or result["recall_strategy"] == "exact_id_lookup":
            stats["relation"] = "verification"
            return stats
        constraints = asdict(spec)
        query = fingerprint(constraints.pop("normalized_query"))
        for key in ("excluded_material_tags", "required_material_tags"):
            constraints[key] = sorted(set(constraints[key]))
        # 类型推断仅用于诊断同类改写，不能添加过滤条件，也不能成为复用键。
        family = spec.product_type or spec.intent.kind
        group = self.scope, fingerprint(constraints), family or query
        # 排序解释包含本轮观测时间和相关分，不改变规格、库存、计价等业务事实。
        hits = [{k: v for k, v in hit.items() if k not in ("score", "recommendation")} for hit in result["hits"]]
        facts = fingerprint([hits, result.get("filtered_out"), result.get("shortfall"),
                             result["total_candidates"], result["recall_strategy"]])
        history = self.turn.history
        cards = {fingerprint(hit) for hit in hits}
        seen = set()
        related = 0
        for previous, _, _, prior_cards in history:
            if previous[0] == self.scope and previous[2] == group[2]:
                seen.update(prior_cards)
                related += 1
        stats.update(related_calls=related, new_cards=len(cards - seen), repeated_cards=len(cards & seen))
        for previous, text, digest, _ in reversed(history):
            if previous != group:
                continue
            if digest != facts:
                stats["relation"] = "changed"
                break
            if stats["unchanged"] == 1:
                stats["relation"] = "repeat" if text == query else "same_results"
            stats["unchanged"] += 1
        history.append((group, query, facts, cards))
        del history[:-DEFAULT_WINDOW]
        stats["converge"] = stats["unchanged"] >= max(2, threshold)
        return stats
