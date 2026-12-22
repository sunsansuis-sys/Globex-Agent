"""把可核查的开发集差异编译为只读商品检索 Skill 草稿。"""
from __future__ import annotations

from datetime import datetime, timezone

from app.domain.learning import digest
from app.infrastructure.capability_registry import parse_time, validate


SEARCH = "product_search_tool"
TASKS = {"expression", "revision", "negative", "conflict"}
# 仅使用受控步骤与边界，不拼接失败回答、模型自由文本或某次交易的实际取值。
RULES = {
    "missing_search": (
        "核实商品",
        "需要当前商品、价格或库存时，使用 product_search_tool 核验后再回答。",
        "已有符合本轮要求的有效结果时避免重复查询。只有历史报价、检索未执行或工具失败时，明确未核实，不编造结果。",
    ),
    "price_max_major": (
        "预算上限",
        "按本轮币种将最新明确的预算上限传给 price_max_major，每次重试都核对。",
        "买家撤销预算时去掉旧上限。金额或币种含糊时先澄清，不把历史价格当预算。",
    ),
    "ship_to": (
        "目的地",
        "将本轮明确的送达国家或地区写入 ship_to。",
        "目的地变更后重新核实可达性，不能用语言或币种猜测收货地。",
    ),
    "target_currency": (
        "报价币种",
        "将本轮要求的报价币种写入 target_currency，核对返回币种。",
        "切换币种时不能沿用旧币种的预算数值或自行假定汇率。",
    ),
    "required_material_tags": (
        "必需材质",
        "将明确要求的材质放入 required_material_tags，核对全部必需条件。",
        "已撤销的条件要删除，偏好不能自动升级为硬性要求。",
    ),
    "excluded_material_tags": (
        "禁用材质",
        "把明确排除的材质放入 excluded_material_tags，检索后再核对排除项。",
        "不要颠倒否定条件。若与必需材质冲突，先澄清再检索。",
    ),
    "product_id": (
        "商品范围",
        "仅在买家指定商品时用该商品的 product_id 限定检索。",
        "改为跨商品比较时移除过时的商品限定，不猜测商品编号。",
    ),
    "sku_id": (
        "规格范围",
        "指定规格时依据已核实的 sku_id 检索，检查与商品的对应关系。",
        "切换规格或改为全款式比较时移除旧规格限制，不把相邻规格价格移作当前报价。",
    ),
}


def _searched(row):
    return any(s.get("kind") == "tool" and s.get("tool") == SEARCH for s in row["steps"])


def extract_rules(proposals, rows, source):
    matches, deferred = {}, []
    for plan in proposals:
        codes = sorted(set(plan["checks"]))
        category = plan["category"]
        eligible = (source == "skill" and plan["task"] in TASKS and codes
                    and ((category == "retrieval" and codes == ["missing_search"])
                         or (category == "constraint" and set(codes) <= RULES.keys() - {"missing_search"})))
        if eligible:
            for failure, control in plan["pairs"]:
                a, b = rows[failure-1], rows[control-1]
                # 对照必须实际观测到商品查询，失败组必须与对应断言相符。
                if (not _searched(b) or _searched(a) != (category == "constraint")
                        or (category == "constraint" and not set(codes) <= set(a["constraints"]))):
                    eligible = False
                    break
        if not eligible:
            deferred.append(plan["id"])
            continue
        for code in codes:
            matches.setdefault(code, []).append({"id": plan["id"], "pairs": plan["pairs"]})
    return {k: matches[k] for k in RULES if k in matches}, deferred


def build_documents(matches, critic_hash, baseline=None):
    """同一批证据生成可复现的版本号。已有版本只增补新规则，不扩大权限。"""
    if not matches:
        return {}, []
    evidence = {"reference": "critic-sha256:" + critic_hash,
                "summary": "开发集配对观察，待独立验证。检查项为 " + "、".join(matches)}
    if baseline is not None:
        base = validate(baseline)
        if base["kind"] != "skill" or base["allowed_tools"] != [SEARCH]:
            raise ValueError("仅支持只依赖商品检索的 Skill 作为基线")
        if base["expires_at"] and parse_time(base["expires_at"]) <= datetime.now(timezone.utc):
            raise ValueError("基线已过期")
    else:
        reference = {
            "kind": "skill", "id": "shopping-search-review", "title": "商品检索与条件核对",
            "description": "适用于商品选购、条件变更与方案比较。只读检索，买家本轮明确要求优先。",
            "body": "先核对买家本轮明确要求，使用 product_search_tool 查询需要核实的商品事实。"
                    "只陈述有返回证据支持的结论。不得办理交易、保存偏好或替代买家确认。",
            "allowed_tools": [SEARCH], "keywords": ["商品检索", "购物条件"],
            "evidence": [evidence],
        }
        base = validate({**reference, "version": "ref-" + digest(reference)[:16]})
    additions = []
    for code in matches:
        title, step, exception = RULES[code]
        section = f"【{title}】{step}\n例外处理　{exception}"
        if section not in base["body"]:
            additions.append(section)
    if not additions:
        return {}, []
    references = list(base["evidence"])
    if evidence not in references:
        references.append(evidence)
    version = "opt-" + digest([base, additions, evidence])[:20]
    candidate = validate({**base, "version": version, "evidence": references,
                          "body": base["body"] + "\n\n" + "\n\n".join(additions)})
    if base["version"] == version:
        raise ValueError("新版本与基线冲突")
    return {"baseline": base, "candidate": candidate}, additions
