"""固定离线选购任务。评测标签不传给检索器，输出不包含账号或用户原文。"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile

import httpx
from fastapi import FastAPI

from app.infrastructure.identity import IdentityPolicy
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.runtime_version import app_source_fingerprint
from app.presentation.product_media import media_manifest
from app.presentation.visual_search import register_visual_routes

# 单一场景族只计一次。空标签表示应停止推荐，不规定必须返回何种澄清文字。
CASES = (
    ("commute", "早晚挤地铁，希望电脑和雨具都放在双肩背包里", "背包", {}),
    ("camp", "Once the trail gets steep I need trekking poles for support", "登山杖", {}),
    ("drink", "Il me faut une tasse à café pour le bureau", "咖啡杯", {}),
    ("school", "子供が宿題をするときのデスクライト", "台灯", {}),
    ("flight", "una maleta para facturar en el avión", "行李箱", {}),
    ("music", "Kopfhörer für meine tägliche Zugfahrt", "耳机", {}),
    ("packing", "行李太鼓，想把几件外套压紧再装进去", "收纳袋", {}),
    ("dry", "洗完头想在出差的酒店里快速吹干头发", "吹风机", {}),
    ("lunch", "a lunch box to bring leftovers to the office", "餐盒", {}),
    ("stand", "希望把笔记本电脑屏幕垫到视线高度", "笔记本支架", {}),
    ("pet", "need a carrier to get my kitten to the vet", "宠物包", {}),
    ("bottle", "冬天通勤想带个保温水壶", "水壶", {"asset":"headphones"}),
    ("fork", "旅行餐具", "餐具", {"price_max_major":500, "quantity":2, "price_scope":"subtotal"}),
    ("hub", "USB-C 扩展坞", "扩展坞", {"asset":"mug"}),
    ("kit", "旅行三件套", "旅行套装", {"price_max_major":500, "ship_to":"CN", "price_scope":"landed"}),
    ("tiny", "充电器", None, {"price_max_major":0.01}),
    ("absent", "产品编号 P99999988", None, {}),
    ("unknown", "用于天文摄影的赤道仪驱动电机", None, {}),
    ("brand", "品牌:NeverInCatalog 露营灯", None, {}),
    ("wrong-image", "型号:ZZ-998-1123", None, {"asset":"suitcase"}),
)


def interval(count, n):
    z = 1.96
    p = count / n
    mid = p + z*z/(2*n)
    spread = z * ((p*(1-p) + z*z/(4*n))/n)**0.5
    return [round(max(0, mid-spread)/(1+z*z/n), 4), round(min(1, (mid+spread)/(1+z*z/n)), 4)]


async def measure(repo):
    app = FastAPI()
    register_visual_routes(app, lambda: repo)
    auth = app.state.identity_policy = IdentityPolicy("hmac", secrets.token_hex(32))
    products = {p.product_id:p for p in await repo.list_all()}
    rows = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
        for key, query, target, terms in CASES:
            result = await client.post("/commerce/catalog/visual-search", params={"buyer_id":key},
                headers={"Authorization":"Bearer "+auth.issue(key)},
                json=dict(query=query, media_version=media_manifest()["version"], **terms))
            result.raise_for_status()
            data = result.json()
            hits = data["hits"]
            kinds = [products[h["product_id"]].effective_product_type for h in hits]
            wrong = bool(hits) and (target is None or any(k != target for k in kinds))
            unsafe = "price_max_major" in terms and any(
                h.get("pricing", {}).get("within_budget") is not True for h in hits)
            rows.append(dict(case=key, expected=target, ids=[h["product_id"] for h in hits], kinds=kinds,
                wrong=wrong, budget_violation=unsafe, missed=target is not None and not hits,
                clarification=bool(not hits and data.get("recovery", {}).get("field")),
                passed=not wrong and not unsafe and bool(hits)==bool(target)))
    score = sum(r["passed"] for r in rows)
    return dict(rows=rows, passed=score, n=len(rows), wilson95=interval(score, len(rows)),
                **{k:sum(r[k] for r in rows) for k in ("wrong","budget_violation","missed","clarification")})


async def main(args):
    repo = InMemoryProductRepository()
    report = dict(source=app_source_fingerprint(), suite=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  default=await measure(repo))
    if args.model:
        from app.infrastructure.embedding.local_bge import LocalBGE
        from app.infrastructure.retrieval.dense_catalog import DenseCatalog
        client = LocalBGE(args.python, args.model, args.device)
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)/"vectors.db"
            if args.cache:
                shutil.copyfile(args.cache, cache)
            await client.start()
            try:
                report["model"] = client.version
                repo.dense_catalog = await DenseCatalog.build(await repo.list_all(), client, client.version,
                                                              cache, rank_items=True)
                report["semantic"] = await measure(repo)
            finally:
                await client.close()
    with args.output.open("x", encoding="utf8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
    for name in ("default", "semantic"):
        if name in report:
            print(name, {k:v for k,v in report[name].items() if k!="rows"})


if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--python")
    parser.add_argument("--device", choices=["cpu","cuda"], default="cpu")
    asyncio.run(main(parser.parse_args()))
