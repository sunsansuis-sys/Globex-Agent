"""仅开发分区参与候选比较。已公开的回归题和新留出题只可否决，不能据其重选。"""
from __future__ import annotations

import json
from math import isfinite
from time import perf_counter

from app.application import rsi_benchmark as bench
from app.domain.learning import digest
from app.domain.rsi_benchmark import query_key, require
from app.infrastructure.retrieval.scenario_terms import ScenarioTerms

# 首个为旧字段候选，后三个只改变推断标题所需的匹配字数与相对领先幅度。
GRID = {"flat-32": None, "strict": (4,.50), "balanced": (3,.20), "wide": (3,.0)}
REFERENCE = "bm25"
DEV = bench.ROOT/"eval/rsi/retention-dev-v1.json"


def development():
    # 开发入口不加载留出任务、报告或上一轮得分。
    protocol = bench.load(bench.ROOT/"eval/rsi/protocol-v1.json")
    require(digest(protocol) == bench.PROTOCOL, "开发输入协议已变化")

    def lines(path):
        raw = bench.read(bench.ROOT/path)
        require(bench.sha(raw) == protocol["sources"][path],
                "开发集或目录字节不匹配")
        return map(json.loads, raw.splitlines())

    products = {p["product_id"]: p for p in lines("data/catalog-v3.jsonl")}
    cases = [c for c in lines("eval/v2/product_retrieval.jsonl") if c["split"] == "dev"]
    extra = bench.load(DEV)
    require(digest(extra) == "a6f0ae08691cefa8a230031590ee212da687f519d499bcee72205bfac2b8b88d", "开发问法变化")
    parents = {c["id"]:c for c in cases if c["kind"]=="intent"}
    require(extra["split"] == "dev" and parents.keys() == extra["variants"].keys(), "开发问法来源不一致")
    cases.extend(dict(parents[k], id=k+"-extra", kind="scenario", query=q)
                 for k,q in extra["variants"].items())
    require(len({query_key(c["query"]) for c in cases}) == len(cases) == 26, "开发问题重复或缺失")
    return products, cases


def config():
    lock = bench.load(bench.ROOT/"eval/retrieval/optimization-parameters-locked-v1.json")
    require(lock["selected_configuration"] == "flat-32" and lock["recall_candidates"] == 32, "旧配置错配")
    return dict(field_weights=lock["field_weights"], recall_candidates=lock["recall_candidates"])


async def measure(products, cases, names):
    require(set(names) <= {REFERENCE, *GRID} and REFERENCE in names, "候选未注册")
    records = [bench._product_from_record(r) for r in products.values()]
    repo = bench.InMemoryProductRepository(records)
    engines = {REFERENCE:bench.CatalogSearchUseCase(repo, hybrid_enabled=True)}
    if "flat-32" in names:
        engines["flat-32"] = bench.CatalogSearchUseCase(repo, field_lexical_enabled=True, **config())
    start = perf_counter()
    index = ScenarioTerms(records)
    build_ms = round((perf_counter()-start)*1000,4)
    async def search(engine, request):
        result = await engine.execute(request)
        require(not result.get("vector_available") and not result.get("rerank_applied"), "仅限离线检索")
        return result["hits"]

    rows = []
    for n, c in enumerate(cases):
        spec = bench.ProductSearchSpec(normalized_query=c["query"], top_k=5,
                                       **{k:c[k] for k in bench.SPEC_KEYS if k in c})
        for name in (names[::-1] if n%2 else names):
            start = perf_counter()
            mode = GRID.get(name)
            active = index.expand(spec,minimum=mode[0],margin=mode[1]) if mode else spec
            engine = engines.get(name, engines[REFERENCE])
            original = await search(engine, spec)
            extra = []
            retry = index.action(spec, active, original) in {"search", "append"}
            if retry:
                extra = await search(engine, active)
            hits = index.combine(spec, active, original, extra)
            elapsed = round((perf_counter()-start)*1000,4)
            rows.append(dict(id=c["id"], policy=name, expanded=active!=spec, retry=retry, elapsed_ms=elapsed,
                             hits=[{k:h[k] for k in ("product_id","currency","price_major")} for h in hits]))
    return dict(index_ms=build_ms, rows=rows)


def scores(products, cases, names, measurement):
    matrix = {}
    for r in measurement["rows"]:
        key = r["id"], r["policy"]
        require(key not in matrix and r["policy"] in names and len(r["hits"])<=5
                and isfinite(r["elapsed_ms"]) and r["elapsed_ms"] >= 0
                and type(r["expanded"]) is type(r["retry"]) is bool and (not r["retry"] or r["expanded"])
                and (not r["expanded"] or GRID.get(r["policy"]) is not None), "重复或非法测量")
        matrix[key] = r
    result = {}
    for name in names:
        items = []
        for c in cases:
            row = matrix.pop((c["id"], name), None)
            require(row is not None, "缺少完整配对")
            item = bench.scorer.evaluate_case(c, row["hits"], products)
            item.update(elapsed_ms=row["elapsed_ms"], expanded=row["expanded"], retry=row["retry"])
            items.append(item)
        result[name] = items
    require(not matrix, "出现额外测量")
    return result


def compare(base, trial):
    report = bench.comparison(base, trial)
    report["expanded"] = sum(r["expanded"] for r in trial)
    report["retries"] = sum(r["retry"] for r in trial)
    report["recovered"] = sum(a["kind"] != "empty" and a["recall_at_5"] == 0 and b["recall_at_5"] > 0
                              for a, b in zip(base, trial, strict=True))
    improved = set()
    blocked = set()
    for a,b in zip(base,trial,strict=True):
        if any(b["violations"].values()):
            blocked.add("constraint")
        if a["kind"] == "empty":
            if not b["empty_ok"]:
                blocked.add("empty")
            continue
        if b["ndcg_at_5"] > a["ndcg_at_5"] + 1e-12:
            improved.add(str(a["family"]))
        if b["recall_at_5"] + 1e-12 < a["recall_at_5"]:
            blocked.add("recall")
        if b["returned_precision"] + 1e-12 < a["returned_precision"]:
            blocked.add("precision")
    if report["lost"] or report["losses"]:
        blocked.add("regression")
    report.update(improved_families=len(improved), blocked=sorted(blocked))
    return report


def select(cases, results):
    require(all(c["split"]=="dev" for c in cases) and cases and
            set(results)=={REFERENCE,*GRID}, "只允许完整开发矩阵选优")
    for rows in results.values():
        require([(c["id"],c["family"],c["kind"]) for c in cases] ==
                [(r["id"],r["family"],r["kind"]) for r in rows], "候选与开发输入错配")
    comparisons = {}
    for name in GRID:
        row = compare(results[REFERENCE],results[name])
        if row["improved_families"] < 2 or (row["family_delta_pp"] or 0) <= 0:
            row["blocked"].append("insufficient_gain")
        comparisons[name] = row
    # 与对照持平不构成改进。并列时优先更少补词，最后依照冻结顺序，耗时抖动不参与选优。
    eligible = [name for name in GRID if not comparisons[name]["blocked"]]
    chosen = min(eligible, key=lambda name:(-comparisons[name]["family_delta_pp"],
                 -comparisons[name]["improved_families"],comparisons[name]["expanded"]), default=REFERENCE)
    return dict(selected=chosen, comparisons=comparisons, dev_digest=digest(cases))


def decide(selected, reports):
    require(set(reports)=={"original","historical","regression","reviewed","blind","transfer"}, "验证分区缺失")
    if selected == REFERENCE:
        return "baseline"
    if any(r["blocked"] for r in reports.values()):
        return "blocked"
    fresh = reports["blind"]
    if (fresh["family_delta_pp"] or 0) <= 0 or fresh["improved_families"] < 2:
        return "inconclusive"
    return "offline_signal"


REVIEWED = "188f9bdabf258438d7351b88d8092e1a31b99a81b4003a239c57857a560f975b"


HOLDOUT = "b56b9a8a66f06279dc6c6d5208c980ddd355fbf46a3a8cc99f74af4e5ce0309d"


def cohorts():
    """只有测量与复核入口可加载新题。商品增量只对中文新题可见，两个检索臂共用同一目录。"""
    groups, products, _, _ = bench.inputs()
    _, dev = development()
    dataset = bench.load(bench.ROOT/"eval/rsi/retention-holdout-v1.json")
    fresh = bench.load(bench.ROOT/"eval/rsi/retention-holdout-v2.json")
    require(digest(dataset) == REVIEWED and digest(fresh) == HOLDOUT, "留出题已变化")
    reviewed, old_catalog = scenarios(dataset, products)
    blind, new_catalog = scenarios(fresh, products)
    transfer = []
    for number, direct, scenario in dataset["transfer"]:
        family = f"ML-{number:02d}"
        gold = sorted({p["canonical_product_id"] for p in products.values()
                       if p["canonical_product_id"].startswith("CAN-"+family+"-") and p["brand"] == "Lingua"
                       and "CN" in p["ships_to"] and any(s["stock"]>0 for s in p["skus"])})
        require(len(gold) == 4, "英文对照同款不完整")
        for kind, query in (("direct", direct), ("scenario", scenario)):
            transfer.append(dict(id=f"transfer-{family}-{kind}", family=family, query=query, kind=kind,
                                 expected_empty=False, ship_to="CN", relevant_canonical_ids=gold, split="holdout"))
    prior = [json.loads(line) for name in bench.load(bench.ROOT/"eval/rsi/protocol-v1.json")["sources"]
             if name.startswith("eval/") and name.endswith(".jsonl")
             for line in bench.read(bench.ROOT/name).splitlines() if line.strip()]
    old = groups["historical"]+groups["unseen"]
    bench.validate_splits(dict(dev=dev, historical=old, unseen=reviewed+transfer), prior+old)
    seen = old + reviewed + transfer
    bench.validate_splits(dict(dev=dev, historical=seen, unseen=blind), prior+seen)
    require(len(blind)==48 and len(transfer)==20, "留出不完整")
    return dict(original=groups["dev"], historical=groups["historical"], regression=groups["unseen"],
                reviewed=reviewed, transfer=transfer, blind=blind), products, {"reviewed":old_catalog, "blind":new_catalog}



def scenarios(dataset, products):
    extended = products.copy()
    blind = []
    for pid, brand, title, description, price, direct, first, second in dataset['blind']:
        gold = "CAN-RSI-" + pid
        require(pid not in extended, "留出商品冲突")
        extended[pid] = dict(product_id=pid, canonical_product_id=gold, brand=brand, title=f"{brand} {title}",
                             description=description, category="家居生活", origin_country="CN", ships_to=["CN"],
                             skus=[dict(sku_id=pid+"-S1", currency="CNY", price_major=price, stock=10, spec="标准")])
        tasks = bench.cases_for_unseen(dict(schema="rsi-unseen-v1", split="holdout",
            tasks=[(pid, pid, gold, "CN", price+50, direct, first)]), extended)
        blind.extend([*tasks, dict(tasks[1], id=tasks[1]["id"]+"-alt", query=second)])
    return blind, extended
