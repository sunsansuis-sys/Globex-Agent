"""额外本地样例按文件版本启用。全批校验后再组装，拒绝覆盖原商品。"""
from pathlib import Path
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from app.domain.catalog.product_attributes import infer_product_type, KNOWN_PRODUCT_TYPES
from .seed_products import _product_from_record, build_seed_products

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class Variant(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sku_id: str = Field(pattern=r"^P[0-9]{4,10}-S[0-9]{1,4}$")
    spec: Text
    price_major: float = Field(gt=0, le=1000000, allow_inf_nan=False, multiple_of=0.01)
    stock: int = Field(ge=0, le=100000)


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    product_id: str = Field(pattern=r"^P[0-9]{4,10}$")
    title: Text
    brand: Text
    category: Text
    product_type: Text
    model_spec: Text
    description: Text
    material_tags: list[Text] = Field(default_factory=list, max_length=12)
    skus: list[Variant] = Field(min_length=1, max_length=100)


def with_extension(path):
    products = build_seed_products()
    ids = {p.product_id for p in products}
    variants = {s.sku_id for p in products for s in p.skus}
    count = 0
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        item = Entry.model_validate_json(line)
        if item.product_id in ids or not item.title.startswith("【模拟】"):
            raise ValueError("商品编号重复或缺少模拟标记")
        if item.product_type not in KNOWN_PRODUCT_TYPES or infer_product_type(item.title) != item.product_type:
            raise ValueError(f"{item.product_id} 品类与标题不符")
        ids.add(item.product_id)
        record = item.model_dump()
        for sku in record["skus"]:
            if sku["sku_id"] in variants or not sku["sku_id"].startswith(item.product_id + "-"):
                raise ValueError("规格编号重复或归属错误")
            variants.add(sku["sku_id"])
            sku["currency"] = "CNY"
        record.update(origin_country="CN", ships_to=["CN"], source_platform="demo",
                      data_provenance="synthetic", source_language="zh")
        products.append(_product_from_record(record))
        count += 1
    if not count:
        raise ValueError("扩展目录为空")
    return products


if __name__ == "__main__":
    import argparse
    from collections import Counter
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--export", type=Path)
    args = parser.parse_args()
    rows = with_extension(args.path)
    print(len(rows), Counter(p.product_type for p in rows if p.source_platform == "demo"))
    if args.export:
        with args.export.open("xb") as output:
            output.write(args.path.read_bytes())
