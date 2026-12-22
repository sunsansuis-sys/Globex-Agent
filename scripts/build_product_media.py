"""生成独立媒体注册表。只用已核对的商品类型和专属映射，不用评测分组序号。"""
from collections import Counter
import json
from pathlib import Path

from app.application.usecases.product_media import product_media
from app.application.usecases.visual_catalog import FAMILIES, media_family
from app.infrastructure.persistence.seed_products import build_seed_products

ROOT = Path(__file__).resolve().parents[1]


def build():
    assets = {name: {"url": f'/products/catalog-atlas-{"a" if i < 16 else "b"}-v1.png',
                     "cell": i % 16, "columns": 4, "rows": 4} for i, name in enumerate(FAMILIES)}
    products, skus = {}, {}
    catalog = build_seed_products()
    for p in catalog:
        key = media_family(p)
        dedicated = product_media(p.product_id, p.title)
        if dedicated.image_url:
            key = p.product_id
            assets[key] = {"url": dedicated.image_url}
        if key:
            products[p.product_id] = key
            skus.update({sku.sku_id: p.product_id for sku in p.skus})
    manifest = dict(version="2026-12-17-v2", kind="illustration", assets=assets, products=products, skus=skus)
    path = ROOT / "app/presentation/assets/product-media-v1.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))+"\n", encoding="utf-8", newline="\n")
    return dict(catalog_total=len(catalog), covered=len(products), uncovered=len(catalog)-len(products),
                families=dict(Counter(products.values())))


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
