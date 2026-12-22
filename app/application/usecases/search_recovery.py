"""检索失败反馈只陈述已核对的候选，不推断全库缺货或主动改条件。"""

# 以稳定原因码关联表单字段。文本只来自本地模板，不回显买家输入。
_REASONS = {
    "requirement_conflict": ("query", "商品型号与规格记录存在冲突，请核对具体型号。"),
    "requirement_mismatch": ("query", "未找到同时满足指定功能和参数的可售规格，请核对要求。"),
    "requirement_unknown": ("query", "缺少可核实的功能或参数记录，请补充具体型号。"),
    "over_price_cap": ("budget", "候选超出预算，请核对预算上限和计价口径。"),
    "ship_to_unavailable": ("destination", "候选不支持当前配送地区，请核对收货地。"),
    "quote_unavailable": ("destination", "当前地区缺少到手价依据，请核对配送地区。"),
    "sku_spec_unavailable": ("spec", "未找到符合要求的可售规格，请核对规格文字。"),
    "insufficient_quantity": ("quantity", "单个规格的可售库存不足，请核对数量。"),
    "requested_sku_out_of_stock": ("spec", "指定规格已缺货，未替换为其他规格。"),
    "out_of_stock": ("query", "所查候选暂无库存，可指定其他商品再查。"),
    "no_eligible_sku": ("spec", "未确认可售规格，请核对规格。"),
    "brand_mismatch": ("query", "候选品牌不符，请核对品牌名称。"),
    "model_mismatch": ("query", "候选型号不符，请核对完整型号。"),
    "weight_unknown": ("query", "候选缺少可靠重量数据，请提供具体型号。"),
    "over_weight_limit": ("query", "候选超过重量限制，请核对重量要求。"),
    "material_unknown": ("query", "候选缺少材质依据，请提供具体型号。"),
    "material_excluded": ("query", "候选含排除的材质，请核对商品型号。"),
    "material_required_missing": ("query", "未确认必需材质，请提供具体型号。"),
    "missing_identifier": ("query", "当前目录未查到指定编号，请核对商品或规格编号。"),
    "mapping_conflict": ("query", "同款记录存在冲突，无法可靠比价，请核对型号。"),
    "unverified": ("query", "未确认同款映射，请核对商品编号。"),
    "insufficient_offers": ("query", "当前没有足够的可售同款报价，请核对型号。"),
    "type_conflict": ("query", "文字品类与指定条件冲突，请确认要找的品类。"),
    "unavailable": ("query", "部分检索服务暂不可用，补查未确认合适商品，请稍后重试。"),
    "unconfirmed_use": ("query", "未找到用途依据充分的商品，请补充具体品名或必须具备的功能。"),
    "low_relevance": ("query", "候选相关性不足，请补充品名、型号或关键用途。"),
    "no_match": ("query", "当前条件下未确认合适商品，请补充品名或具体用途。"),
}


def explain(result, reasons=(), *, checked=False):
    if result["hits"]:
        return result
    diagnostics = result.get("retrieval_diagnostics", {})
    codes = list(reasons)
    if result.get("missing_identifiers"):
        codes.append("missing_identifier")
    if result.get("comparison_status"):
        codes.append(result["comparison_status"])
    if not checked and "unconfirmed_use" not in codes:
        codes.extend(item["reason"] for item in result.get("filtered_out", ()))
    if diagnostics.get("item_rejected"):
        codes.insert(0, "unconfirmed_use")
    elif diagnostics.get("low_relevance_removed") or diagnostics.get("unsupported_removed"):
        codes.append("low_relevance")
    if diagnostics.get("semantic_recall") == "unavailable" or diagnostics.get("vector_failed"):
        codes.append("unavailable")
    # 先显示可干预的限制，避免大量无关品牌/品类占满反馈。
    codes = [code for code in _REASONS if code in codes] or ["no_match"]
    result["recovery"] = dict(status="needs_input", catalog_checked=checked, reasons=codes,
                              field=_REASONS[codes[0]][0],
                              message="".join(_REASONS[c][1] for c in codes[:2]))
    return result
