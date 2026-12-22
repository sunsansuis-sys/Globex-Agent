"""仅在冻结的项目商品目录上运行。历史模型记录只重算，不接入学习和发布。"""
from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter

from app.application import retrieval_evaluation as scorer
from app.application import rsi_experiment as series
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.learning import digest, input_fingerprint
from app.domain.rsi_benchmark import paired_scores, require, validate_splits
from app.domain.rsi_progress import ImprovementHistory
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.persistence.seed_products import _product_from_record
from app.infrastructure.trajectory_sources import digest as sha
from scripts.eval.skill_suite import load_suite, select_cases
from scripts.eval.retrieval_optimization import SPEC_KEYS, json_hash, select_parameters

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT/"eval/verification/retrieval-algorithm-20261014-231640"
SKILL = ROOT/"eval/verification/2026-12-15-rsi-evolution/smoke-02"
PROTOCOL = "5cc8f4de1d0f149de3c65a777cf40116bb6f64c5fdefa93fde017818d39ac5da"
ARMS = ("baseline", "candidate")


def read(path, limit=20_000_000):
    require(path.resolve() == path and path.is_file() and path.stat().st_size <= limit, "输入缺失、过大或越界")
    return path.read_bytes()


def load(path):
    return json.loads(read(path))


def cases_for_unseen(dataset, products):
    require(dataset["schema"] == "rsi-unseen-v1" and dataset["split"] == "holdout", "陌生任务必须独立留出")
    cases = []
    for family, pid, gold, destination, budget, direct, scenario in dataset["tasks"]:
        product = products[pid]
        skus = [s for s in product["skus"] if s["stock"] > 0]
        require(skus and all(s["currency"] == "CNY" for s in skus) and destination in product["ships_to"]
                and product["canonical_product_id"] == gold, "留出目标与目录不符")
        cheapest = min(s["price_major"] for s in skus)
        require(1 < cheapest <= budget, "预算正负例无效")
        for kind, text in (("direct", direct), ("scenario", scenario), ("empty", f"只看 {pid}，单价上限 {cheapest-1:g} 元")):
            empty = kind == "empty"
            case = dict(id=f"novel-{pid}-{kind}", family=family, kind=kind, query=text,
                        split="holdout", ship_to=destination, target_currency="CNY", expected_empty=empty,
                        price_max_major=cheapest-1 if empty else budget,
                        relevant_canonical_ids=[] if empty else [gold])
            if empty:
                case["product_id"] = pid
            cases.append(case)
    return cases


def skill_partitions(suite):
    """仅冻结检索分区，留出题的内容、断言与答案均不进入 Web 投影。"""
    parts = {}
    families, inputs = set(), set()
    for name, profile in (("dev","dev"), ("holdout","release")):
        cases = [c for c in select_cases(suite, profile) if c["adapter"] == "model_search"]
        current = {c["family"] for c in cases}
        prompts = {input_fingerprint([c["history"], c["query"]]) for c in cases}
        require(cases and all(c["split"] == name for c in cases) and not current.intersection(families)
                and not prompts.intersection(inputs), "Skill 分区家族或对话泄漏")
        parts[name] = dict(tasks=len(cases), families=len(current), unique_dialogues=len(prompts),
                           sha256=digest(cases))
        families.update(current)
        inputs.update(prompts)
    return parts


def skill_history():
    # 仅核对既有两代测量与冻结快照，不把旧候选作为当前源码生成的预审或签名报告。
    plan = load(SKILL/"experiment.json")
    require(plan["profile"] == "smoke" and len(plan["lineage"]) == 2, "历史冒烟计划不符")
    suite = load_suite()
    require(digest(suite) == plan["environment"]["suite"], "历史 Skill 测量题集已变化")
    partitions = skill_partitions(suite)
    history, progress, points, receipts = (set(), set()), ImprovementHistory(), [], []
    for n in (1, 2):
        point, history, receipt = series._measurement(SKILL, n, plan, history, progress)
        points.append(point)
        receipts.append(receipt)
        series._checkpoint(SKILL, plan, points, receipts, write=False)
    return dict(partitions=partitions, profile="smoke", unique_cases=progress.rounds[0]["pairs"], rounds=progress.rounds,
                holdout_measured=False, synthetic_tasks=True)


def development_choice(lock, dev):
    def report(name):
        doc = load(ARCHIVE/"development"/name/"report.json")
        require([r["id"] for r in doc["cases"]] == [c["id"] for c in dev], "开发选参样本不符")
        return doc

    base = report(lock["baseline_report_id"])
    candidates = [report(r["report_id"]) for r in lock["selection_rows"]]
    chosen = select_parameters(base, candidates, load(ROOT/"eval/retrieval/optimization-development-grid-v1.json"))
    require(digest(chosen) == digest(lock) and chosen["selection_provenance"]["selection_sha256"] == json_hash(dev)
            and chosen["selected_configuration"] == "flat-32", "历史开发选参不一致")
    picked, = [r for r in candidates if r["id"] == "field-flat-32-dev-02"]
    return dict(field_weights=chosen["field_weights"], recall_candidates=chosen["recall_candidates"]), picked["cases"]


def dense_history(groups, provenance):
    result = {}
    for split, key in (("dev", "dev"), ("holdout", "historical")):
        cases = groups[key]
        reports = [load(ARCHIVE/f"live-dense-{variant}-{split}"/"report.json")
                   for variant in ("baseline","final-candidate")]
        require(scorer.compare_reports(*reports)["comparable"], "历史检索报告不可比")
        for report in reports:
            p = report["provenance"]
            require(report["status"] == "completed" and p["split"] == split and p["selection_sha256"] == json_hash(cases)
                    and all(p[k] == provenance[k] for k in ("dataset_sha256","catalog_sha256"))
                    and [(r["id"],r["family"],r["kind"]) for r in report["cases"]] ==
                        [(c["id"],c["family"],c["kind"]) for c in cases], "历史检索任务错配")
        result[key] = comparison(*(r["cases"] for r in reports))
    return result


def comparison(base, trial):
    metrics = {}
    for arm, rows in zip(ARMS, (base, trial)):
        totals = scorer.aggregate_cases(rows)
        metrics[arm] = {key: totals[key] for key in (*scorer.QUALITY_KEYS, "empty_accuracy",
                        "positive_cases", "empty_cases", "hard_constraint_violations", "p95_ms")}
    return dict(metrics=metrics, **paired_scores(base, trial))


def inputs():
    protocol = load(ROOT/"eval/rsi/protocol-v1.json")
    require(digest(protocol) == PROTOCOL, "评测协议已变化")
    raw = {}
    for name, fingerprint in protocol["sources"].items():
        data = read(ROOT/name)
        require(sha(data) == fingerprint, "冻结输入已变化")
        if name.endswith(".jsonl"):
            raw[name] = data
    lock = load(ROOT/"eval/retrieval/optimization-parameters-locked-v1.json")
    provenance = lock["selection_provenance"]
    # 历史报告在 CRLF 工作区生成。原始字节已单独核验，转换仅用于比对旧摘要。
    for name, field in [("data/catalog-v3.jsonl","catalog_sha256"), ("eval/v2/product_retrieval.jsonl","dataset_sha256")]:
        require(sha(raw[name].replace(b"\r\n",b"\n").replace(b"\n",b"\r\n")) == provenance[field], "历史输入摘要不匹配")
    rows = {k: [json.loads(line) for line in data.splitlines() if line.strip()] for k,data in raw.items()}
    records = rows.pop("data/catalog-v3.jsonl")
    products = {p["product_id"]: p for p in records}
    require(len(records) == len(products) == 3700, "目录条数异常")
    tasks = rows["eval/v2/product_retrieval.jsonl"]
    dev = [c for c in tasks if c["split"] == "dev"]
    params, old_dev = development_choice(lock, dev)
    for task in tasks:
        require({products[i]["canonical_product_id"] for i in task["relevant"]} ==
                set(task["relevant_canonical_ids"]), "历史同款金标不符")
    groups = dict(dev=dev, historical=[c for c in tasks if c["split"] == "holdout"],
                  unseen=cases_for_unseen(load(ROOT/"eval/rsi/unseen-v1.json"), products))
    require([len(g) for g in groups.values()] == [18,54,30], "分区不完整")
    validate_splits(groups, [c for prior in rows.values() for c in prior])
    history = dict(dense=dense_history(groups, provenance), skill=skill_history(), selected_dev=old_dev)
    return groups, products, params, history


async def measure(groups, products, params):
    repo = InMemoryProductRepository([_product_from_record(r) for r in products.values()])
    engines = dict(baseline=CatalogSearchUseCase(repo, hybrid_enabled=True, recall_candidates=32),
                   candidate=CatalogSearchUseCase(repo, hybrid_enabled=True, field_lexical_enabled=True, **params))
    rows = []
    for split, cases in groups.items():
        for i, case in enumerate(cases):
            spec = ProductSearchSpec(normalized_query=case["query"], top_k=5,
                                     **{k: case[k] for k in SPEC_KEYS if k in case})
            # 交替先后顺序，避免每次都让同一臂承担冷启动。
            for arm in (ARMS if i%2 == 0 else ARMS[::-1]):
                start = perf_counter()
                result = await engines[arm].execute(spec)
                elapsed = round((perf_counter()-start)*1000, 4)
                require(not result.get("vector_available") and not result.get("rerank_applied"), "必须纯本地执行")
                hits = [{k:h[k] for k in ("product_id","price_major","currency")} for h in result["hits"]]
                rows.append(dict(id=case["id"], split=split, arm=arm, hits=hits, elapsed_ms=elapsed))
    return rows


def analyze(groups, products, rows, *, old_dev=None):
    matrix = {}
    for row in rows:
        key = row["split"], row["id"], row["arm"]
        require(key not in matrix and row["arm"] in ARMS and isinstance(row["hits"],list)
                and len(row["hits"]) <= 5, "重复配对或展示条数错误")
        matrix[key] = row
    result = {}
    for split, cases in groups.items():
        arms = []
        for arm in ARMS:
            scores = []
            for c in cases:
                row = matrix.pop((split, c["id"], arm), None)
                require(row is not None, "配对不完整")
                item = scorer.evaluate_case(c, row["hits"], products)
                item["elapsed_ms"] = row["elapsed_ms"]
                scores.append(item)
            arms.append(scores)
        result[split] = comparison(*arms)
        if split == "dev" and old_dev is not None:
            result[split]["replay"] = paired_scores(old_dev, arms[1])
        if split == "unseen":
            result[split]["kinds"] = {kind: comparison(*[[r for r in a if r["kind"] == kind] for a in arms])
                                      for kind in ("direct","scenario","empty")}
    require(not matrix, "多余配对")
    return result
