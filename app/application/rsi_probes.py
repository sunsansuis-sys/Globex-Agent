"""对选购解析器做单因素对照。只生成虚构编号，不执行工具、下单或调用模型。"""
import json
from pathlib import Path

# 固定一组无业务含义的标识，不使用真实商品或会话。
_PRODUCT, _SKU = "P900001", "P900001-S3"
LABELS = {
    "product": "仅商品编号",
    "sku": "仅规格编号",
    "quoted_product": "带引号的标题和商品编号",
    "pair": "同款双编号，标题无引号",
    "detail": "同款双编号，标题带引号",
    "conflict": "商品与规格归属冲突",
}
RESULTS = {"bound": "锁定目标", "lost": "未锁定目标", "ask": "请求澄清", "unknown": "未测试"}


def probes():
    def detail(title, fields):
        return f"请进一步核对{title}（{fields}）的当前库存与到手价。"

    product = "product_id=" + _PRODUCT
    sku = "sku_id=" + _SKU + "，规格=标准"
    pair = product + "，" + sku
    return {
        "product": detail("样品", product),
        "sku": detail("样品", sku),
        "quoted_product": detail("「样品」", product),
        "pair": detail("样品", pair),
        "detail": detail("「样品」", pair),
        "conflict": detail("「样品」", pair.replace(_SKU, "P900002-S3")),
    }


def measure(prepare):
    observations = {}
    for key, text in probes().items():
        task = prepare({}, text) or {}
        terms = task.get("terms", {})
        if task.get("questions"):
            status = "ask"
        elif terms.get("product_id") == _PRODUCT and (key in {"product", "quoted_product"} or terms.get("sku_id") == _SKU):
            status = "bound"
        else:
            status = "lost"
        observations[key] = status
    return observations


def compare(quoted, pair):
    from app.application.shopping_task import prepare_task
    current = measure(prepare_task)
    try:
        reference = json.loads(Path(__file__).with_name("rsi_parser_reference.json").read_text(encoding="utf8"))
        before = reference["observations"]
    except (OSError, ValueError, KeyError):
        before = {}
    # 不读取买家输入重放。只对轨迹中实际出现的组合展示对照。
    keys = ["product", "sku"]
    if pair:
        keys.append("pair")
        if quoted:
            keys.append("detail")
        keys.append("conflict")
    elif quoted:
        keys.append("quoted_product")
    return [{"probe": key, "before": before.get(key, "unknown"), "now": current[key],
             "expected": "ask" if key == "conflict" else "bound"} for key in keys]
