"""只读目录生成固定配对。检索一次后冻结证据，三个分支不得再次访问工具。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app.application.harness.degradation_learning import digest
from app.application.harness.degradation_policy import KINDS
from app.application.harness.graceful_degradation import graceful_scope
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.infrastructure.context import ShoppingContext, ShoppingContextSnapshot
from app.infrastructure.eventbus import TradeEventBus, observe_run_events
from app.infrastructure.latency_budget import LatencyPolicy, latency_scope
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.persistence.seed_products import _product_from_record

CATALOG = Path(__file__).resolve().parents[2] / "data/catalog-v3.jsonl"
TRAIN = ("收纳袋", "颈枕", "水壶", "行李箱", "露营灯")
HOLDOUT = ("耳机", "睡袋", "登山杖", "移动电源", "咖啡杯", "充电器", "旅行套装")
# 覆盖保持正常、候选可能简答、现行已简答、强制部分结果四个决策区间。
WORK = (2800, 1800, 1200, 0)
REPEATS = 3


def capture(query, kind, spec, result):
    intent = SimpleNamespace(raw_query=query, shopping_session_id="probe", buyer_id="probe",
                             selected_skill=None, confirmations=())
    token = ShoppingContext.set(ShoppingContextSnapshot("probe", "probe", "zh-CN", "CNY"))
    bus = TradeEventBus()
    try:
        with latency_scope(LatencyPolicy("enforce", graceful_enabled=True)), graceful_scope(
                None, intent, bus, False) as state:
            if not state or state.summary["kind"] != kind:
                raise ValueError("回放场景超出只读降级范围")
            with observe_run_events(state.observe):
                bus.publish("probe", "tool.invoke", {"tool": "product_search_tool"})
                state.accept(spec, result, None)
            if len(state.lines) != 2:
                raise ValueError("冻结目录缺少两条独立的已核实报价")
            return state.lines, state.partial("answer_reserve")
    finally:
        ShoppingContext.reset(token)


async def fixtures():
    # 同一品类的三类任务归属同一个家族。仅使用版本化种子，完全隔离业务数据库。
    pools = {name: {} for name in TRAIN + HOLDOUT}
    for line in CATALOG.read_text(encoding="utf8").splitlines():
        record = json.loads(line)
        if ("US" not in record["ships_to"] or not record["skus"][0]["stock"]
                or record["skus"][0]["currency"] != "CNY"):
            continue
        product = _product_from_record(record)
        pool = pools.get(product.effective_product_type)
        if pool is not None:
            pool.setdefault(product.canonical_product_id, product)
    frames = []
    for index, (name, products) in enumerate(pools.items()):
        search = CatalogSearchUseCase(InMemoryProductRepository(list(products.values())), hybrid_enabled=True)
        for kind in KINDS:
            abroad = kind == "cross_border"
            query = ("比较" if kind == "comparison" else "推荐") + "两款" + name
            if abroad:
                query += "，送到美国，到手价"
            spec = ProductSearchSpec(normalized_query=name, product_type=name, ship_to="US" if abroad else None)
            result = await search.execute(spec)
            lines, partial = capture(query, kind, spec, result)
            skus = [line.split()[1] for line in lines]
            cards = {c["default_sku_id"]: c for c in result["hits"]}
            amounts = [cards[sku]["landed_price"]["landed_total_major"] if abroad
                       else cards[sku]["price_major"] for sku in skus]
            ranked = [sku for _, sku in sorted(zip(amounts, skus))]
            frames.append(dict(family=f"f{index:02}", kind=kind, query=query, lines=lines,
                               partial=partial, ranked=ranked, split="train" if name in TRAIN else "holdout"))
    return frames


def cases(frames, environment):
    for frame in frames:
        for work in WORK:
            context = dict(work_ms=work, answer_ms=1600, retrieval_ms=None, verified=2, requested=2)
            snapshot = digest([environment, frame, context])
            for repetition in range(REPEATS):
                yield frame, dict(case_id=f"{frame['family']}-{frame['kind']}-{work}",
                                  family=frame["family"], repetition=repetition, kind=frame["kind"],
                                  split=frame["split"], context=context), snapshot
