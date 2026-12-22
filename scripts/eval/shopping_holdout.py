"""固定 V4 陌生购物需求。离线 ASGI，按任务族计数，不传标签给首轮。"""
import argparse
import asyncio
import csv
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import unicodedata

import httpx
from fastapi import FastAPI

from scripts.eval.buyer_acceptance import (
    CASES, IdentityPolicy, InMemoryProductRepository, app_source_fingerprint, register_visual_routes,
)

DATA = Path("eval/v4/shopping.tsv")
LANGS = ("zh", "en", "es", "fr", "ja")


def normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def fixtures():
    seen = {normalized(q) for _, q, *_ in CASES}
    for name in ("v2/product_retrieval", "v3/multilingual_retrieval"):
        for line in Path(f"eval/{name}.jsonl").read_bytes().splitlines():
            seen.add(normalized(json.loads(line)["query"]))
    rows = []
    with DATA.open(encoding="utf8", newline="") as stream:
        for index, row in enumerate(csv.DictReader(stream, delimiter="\t"), 1):
            target = None if row["kind"] == "-" else row["kind"]
            for lang in LANGS:
                q = row[lang]
                key = normalized(q)
                if not key or key in seen:
                    raise ValueError(f"empty or repeated: {index}-{lang}")
                seen.add(key)
                rows.append((index, lang, target, q))
    return rows


def assess(data, products, target):
    hits = data["hits"]
    ids = [h["product_id"] for h in hits]
    kinds = [products[i].effective_product_type for i in ids]
    wrong = bool(ids) and (not target or any(k != target for k in kinds))
    recovery = data.get("recovery") or {}
    diag = data.get("retrieval_diagnostics") or {}
    return dict(ids=ids, kinds=kinds, wrong=wrong, missed=bool(target and not ids),
                passed=not wrong and bool(target) == bool(ids),
                status=recovery.get("status"), prompted=bool(not hits and recovery.get("field")),
                choices=[c["kind"] for c in recovery.get("categories", []) if c["count"] > 0],
                diagnostics={k: diag[k] for k in ("rule_kind", "semantic_kind", "semantic_recall",
                    "semantic_gap", "decision", "item_ranker", "rerank_status") if k in diag})


def summary(rows):
    return dict(n=len(rows), positive=sum(bool(r["expected"]) for r in rows),
                passed=sum(r["passed"] for r in rows), wrong=sum(r["wrong"] for r in rows),
                false_offer=sum(r["wrong"] and not r["expected"] for r in rows),
                missed=sum(r["missed"] for r in rows), choices=sum(bool(r["choices"]) for r in rows),
                prompted=sum(r["prompted"] for r in rows),
                attempts=sum("next" in r for r in rows),
                recovered=sum(r["next"]["passed"] for r in rows if "next" in r),
                complete_families=sum(all(r["passed"] for r in rows if r["family"] == f)
                                      for f in {r["family"] for r in rows}))


async def measure(repo, cases, products):
    app = FastAPI()
    register_visual_routes(app, lambda: repo)
    auth = app.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    rows = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        for family, lang, target, query in cases:
            buyer = f"v4-{family}-{lang}"

            async def request(**options):
                response = await client.post("/commerce/catalog/visual-search", params={"buyer_id": buyer},
                    headers={"Authorization": "Bearer " + auth.issue(buyer)}, json=dict(query=query, **options))
                response.raise_for_status()
                return assess(response.json(), products, target)

            first = await request()
            # 只模拟用户点击已展示且有货的正确方向，不把重试算作首轮准确。
            if first["missed"] and first["status"] == "choose_category" and target in first["choices"]:
                first["next"] = await request(category_choice=target)
            rows.append(dict(family=family, lang=lang, expected=target, **first))
    return dict(total=summary(rows), languages={k: summary([r for r in rows if r["lang"] == k])
                for k in LANGS}, rows=rows)


async def run(args):
    cases = fixtures()
    repo = InMemoryProductRepository()
    products = {p.product_id: p for p in await repo.list_all()}
    if {target for _, _, target, _ in cases if target} - {p.effective_product_type for p in products.values()}:
        raise ValueError("正例标签在目录中不存在")
    report = dict(source=app_source_fingerprint(), hashes={str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in (DATA, Path(__file__), Path("data/catalog-v3.jsonl"))})
    if args.model:
        from app.infrastructure.embedding.local_bge import LocalBGE
        from app.infrastructure.retrieval.dense_catalog import DenseCatalog
        model = LocalBGE(args.python, args.model, args.device)
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.db"
            if args.cache:
                shutil.copyfile(args.cache, cache)
            await model.start()
            try:
                report["model"] = model.version
                repo.dense_catalog = await DenseCatalog.build(list(products.values()), model, model.version,
                                                              cache, rank_items=True)
                report["semantic"] = await measure(repo, cases, products)
            finally:
                await model.close()
    else:
        report["default"] = await measure(repo, cases, products)
    with args.output.open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(report["semantic" if args.model else "default"]["total"])


if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model")
    parser.add_argument("--python")
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--cache", type=Path)
    asyncio.run(run(parser.parse_args()))
