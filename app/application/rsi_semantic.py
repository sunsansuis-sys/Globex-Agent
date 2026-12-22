"""选购目标与证据核对。所有原文只在本机内存读取，持久化仅包含枚举、计数与合成复测。"""
from __future__ import annotations

import json
import re
import unicodedata
from decimal import Decimal

from app.application.rsi_probes import LABELS, RESULTS, compare

VERSION = "shopping-semantics-v1"
ISSUES = {
    "redundant_field": ("已给信息仍被追问", "核对输入和澄清条件。", "context"),
    "lookup_skipped": ("核验请求未执行检索", "检查检索前的任务分派。", "workflow"),
    "wrong_target": ("核验对象与指定规格不一致", "按指定规格重新检索。", "retrieval"),
    "answer_gap": ("核验结果没有完整回答", "核对已查到的字段是否写入回答。", "facts"),
    "answer_conflict": ("回答与商品证据冲突", "核对回答与商品卡的数值。", "facts"),
}
FIELDS = {"product_id":"商品编号", "sku_id":"规格编号", "quantity":"数量", "ship_to":"配送地区",
          "stock":"库存", "landed":"到手价", "unit":"单价"}
_GOALS = {"stock":r"库存|有货|现货|可售|剩几件|还有多少件",
          "landed":r"到手价|含运税|含运费.*(?:总价|多少钱)|落地价|连运费",
          "unit":r"单价|每件多少钱|一件多少钱"}
_IDS = re.compile(r"(?<![A-Z0-9])P[0-9]{4,}(?:-S[0-9]+)?(?![A-Z0-9-])", re.I)
_ASK = re.compile(r"(?:请|需要|能否|麻烦|提供|告诉|补充|确认).{0,20}(?:商品编号|商品ID|产品编号|SKU编号|规格编号)", re.I)
_UNCERTAIN = re.compile(r"假设|例如|如果|并非|不是|不要|不选|不买|排除|还是|或者|二选一|对比|比较|示例|下单|取消订单|退款|支付|退货|换货|放弃|忽略|不查|不用查|不需要|不确定")
_VALUES = {
    "stock": r"(?:库存|可售)(?:数量|剩余|还剩|为|是|仅有|有|共|现有|约|:|\s){0,10}(\d{1,8})(?![.\d])",
    "landed": r"(?:到手价|含运税总价)(?:估算|预计|预估|为|是|:|约|¥|人民币|CNY|\s){0,12}(\d{1,10}(?:\.\d{1,2})?)(?![.,]\d|\d)",
    "unit": r"单价(?:为|是|:|约|¥|人民币|CNY|\s){0,10}(\d{1,10}(?:\.\d{1,2})?)(?![.,]\d|\d)",
}


def _targets(query):
    ids = set(_IDS.findall(query.upper()))
    products = {i.split("-S")[0] for i in ids}
    skus = {i for i in ids if "-S" in i}
    if len(products) != 1 or len(skus) > 1:
        return None
    product = next(iter(products))
    return product, next(iter(skus), None), product in ids


def _answered(goals, answer, card, sku):
    """只在一张精确商品卡、同规格且有可比数据时，判定缺答或数值冲突。"""
    pricing = card.get("pricing") or {}
    variants = [s for s in card.get("skus", []) if s.get("sku_id") == sku]
    expected = {}
    if len(variants) == 1:
        expected["stock"] = variants[0].get("stock")
    if pricing.get("sku_id") == sku:
        expected.update(landed=pricing.get("landed_total_major"), unit=pricing.get("unit_major"))
    answer = unicodedata.normalize("NFKC", answer).replace("*", "")
    conflicts, missing, omissions = [], [], []
    for field in goals:
        amount = expected.get(field)
        if type(amount) not in (int, float) or not 0 <= amount < 10**10:
            continue
        values = re.findall(_VALUES[field], answer)
        if len(values) == 1 and (field == "stock" or
                pricing.get("currency") == "CNY" and not re.search(r"美元|USD|EUR|\$|€|日元", answer, re.I)):
            if Decimal(values[0]) != Decimal(str(amount)):
                conflicts.append(field)
                if field == "landed":
                    # 差额恰好等于运费或税费时再给出针对性假设，不从“价格不同”直接猜测原因。
                    delta = Decimal(str(amount)) - Decimal(values[0])
                    for key in ("freight_major", "tariff_major"):
                        fee = pricing.get(key)
                        if type(fee) in (float, int) and fee > 0 and Decimal(str(fee)) == delta:
                            omissions.append(key)
        elif not re.search(_GOALS[field], answer) and not (
            field == "stock" and re.search("无货|售罄|缺货|还剩", answer)
            or field == "landed" and re.search("合计|共计|总计|总价|含税|实付", answer)
            or field == "unit" and re.search("每件|商品价", answer)
            or re.search(rf"(?<!\d){re.escape(str(amount).removesuffix('.0'))}(?!\d)", answer)
        ):
            missing.append(field)
    if conflicts:
        return "answer_conflict", conflicts, omissions if len(omissions) == 1 else []
    if missing:
        return "answer_gap", missing, []
    return "", [], []


def inspect_run(row, tool_calls):
    if row["status"] != "completed":
        return None
    projection = json.loads(row["projection_json"])
    state = projection["state"]
    task = state.get("shoppingTask") or {}
    if (state.get("toolApprovals") or state.get("shoppingForm") or task.get("source") in ("automation","approval")
            or any(c.get("status") == "pending" for c in state.get("confirmations", []))):
        return None
    query = json.loads(row["input_json"])["messages"][-1]["content"]
    if not isinstance(query, str) or not 0 < len(query) <= 1500:
        return None
    query = unicodedata.normalize("NFKC", query)
    if _UNCERTAIN.search(query):
        return None
    goals = [k for k, pattern in _GOALS.items() if re.search(pattern, query)]
    # 不把历史回答或工具流中的片段当成本轮最终回复。
    messages = projection.get("messages") or []
    last = messages[-1] if messages else {}
    answer = last.get("content") if last.get("role") == "assistant" and last.get("runId") == row["run_id"] else ""
    answer = answer[:6000] if isinstance(answer, str) else ""
    target = _targets(query)
    terms = task.get("terms") or {}
    asked = set(task.get("questions") or {}) & set(FIELDS)
    if not asked and _ASK.search(answer) and not state.get("searchCompleted"):
        asked.add("sku_id" if re.search("SKU编号|规格编号", answer, re.I) else "product_id")
    if task.get("stage") == "clarify" and not asked:
        return None
    supplied = set()
    quoted = bool(re.search(r"[「“][^」”\n]{1,320}[」”]", query))
    if target:
        product, sku, explicit = target
        if terms.get("product_id") not in (None, product) or (sku and terms.get("sku_id") not in (None, sku)):
            return None
        if re.search(r"第\s*[\d一二三四五六七八九十]+[件款个]", query):
            return None
        if explicit or sku:
            supplied.add("product_id")
        if sku:
            supplied.add("sku_id")
    # 单一明确值才能构成矛盾。省略、范围、否定、货源地和多目的地都不作正证据。
    if len(re.findall(r"(?:寄到|送到|配送至|收货国家[: ]*)\s*(?:中国|美国|日本|新加坡|欧盟|CN|US|SG|EU|JP)(?![a-z])", query, re.I)) == 1 and "或" not in query:
        supplied.add("ship_to")
    if re.search(r"(?:买|数量(?:为|是|:)?|按)\s*[1-9]\d{0,3}件", query) and len(re.findall(r"\d+件", query)) == 1 and not re.search("至少|以上|左右|约|以内|或|件套", query):
        supplied.add("quantity")
    searched = bool(state.get("searchCompleted"))
    cards = state.get("products") or []
    issue, fields, omissions = "", [], []
    if asked & supplied and not searched and tool_calls == 0:
        issue, fields = "redundant_field", sorted(asked & supplied)
    elif target and goals and not asked and not task.get("questions"):
        if not searched and tool_calls == 0 and answer and not re.search("无法|不支持|暂不可用|地区|收货|目的地|确认|请提供|请选择|哪个|[?？]", answer):
            issue, fields = "lookup_skipped", goals
        elif searched and len(cards) == 1:
            card = cards[0]
            actual = card.get("default_sku_id") or (card.get("pricing") or {}).get("sku_id")
            if card.get("product_id") and card["product_id"] != product:
                issue, fields = "wrong_target", ["product_id"]
            elif sku and actual and actual != sku:
                issue, fields = "wrong_target", ["sku_id"]
            elif answer and sku and actual == sku and card.get("product_id") == product:
                issue, fields, omissions = _answered(goals, answer, card, sku)
    if not issue:
        return None
    detail = dict(issue=issue, requested=goals, supplied=sorted(supplied), fields=fields,
                  calls=tool_calls, searched=searched, cards=len(cards), probes=[], omissions=omissions)
    if issue == "redundant_field" and target and explicit and "product_id" in fields:
        detail["probes"] = compare(quoted, bool(explicit and sku))
    return detail


def _names(keys):
    return "、".join(FIELDS[k] for k in keys if k in FIELDS)


def explain(detail):
    """以观测到的差异组合改进假设和验收条件；不把历史关联推断为已证实的代码原因。"""
    issue = detail["issue"]
    fields = _names(detail["fields"])
    goals = _names(detail["requested"])
    supplied = _names(detail["supplied"])
    evidence = [f"已提供{supplied}"] if supplied else []
    if goals:
        evidence.append(f"要求核验{goals}")
    if issue == "redundant_field":
        evidence.append(f"系统仍要求补充{fields}")
    evidence.append(f"商品检索调用 {detail['calls']} 次，返回 {detail['cards']} 张本地商品卡")
    causes, improvements, tests = [], [], []
    probes = detail["probes"]
    if issue == "redundant_field":
        stage = "检索前 · 条件解析与澄清"
        # 优先复现当前异常。若当前通过，再核对参考快照；不从两版拼凑差异。
        for which in ("now", "before"):
            values = {p["probe"]:p[which] for p in probes}
            prefix = "当前解析器" if which == "now" else "修复前参考版本"
            for plain, quoted in (("pair","detail"), ("product","quoted_product")):
                if values.get(plain) in ("lost","bound") and values.get(quoted) == "ask":
                    causes.append(prefix + "只给标题加上引号就触发了追问，可能把展示文字当成了不确定条件。")
                    improvements.append("将标题和规格描述与指令分开解析，保留对假设、否定和真实冲突的澄清。")
                    tests.append("只改变标题引号，核对目标应保持不变，不再追问已提供的编号。")
            if values.get("product") == values.get("sku") == "bound" and values.get("pair") in ("lost","ask"):
                causes.append(prefix + "能分别识别两种编号，同时给出后却未锁定目标，疑似把同一商品拆成多个候选。")
                improvements.append("先校验规格归属，再将同款商品编号和唯一 SKU 合并，以指定 SKU 核价。")
                tests.append("交换两个编号的顺序仍选中同一规格。归属冲突或出现多个待选规格时必须澄清。")
            if causes:
                break
        if not causes:
            causes.append(f"输入已有明确的{fields}，但在检索前进入了该字段的澄清分支。具体触发条件待复现。")
            improvements.append(f"生成追问前核对{fields}是否已有唯一有效值，只对缺失或冲突条件提问。")
            tests.append(f"对比缺失、唯一有效和冲突三组{fields}，仅第二组直接进入检索。")
    elif issue == "lookup_skipped":
        stage = "任务分派 · 未检索"
        causes.append("本轮已给出唯一商品目标并要求实时信息，却没有商品查询或可核对的结果。")
        improvements.append(f"将明确的{goals}核验请求派发至只读商品查询，查询失败时说明原因。")
        tests.append("在旧会话更改库存后再次提问，检查是否重新取证，不能复用旧值。")
    elif issue == "wrong_target":
        stage = "检索结果 · 目标绑定"
        causes.append(f"指定的{fields}与本轮唯一商品卡不符，可能在查询或展示时切回了默认款。")
        improvements.append(f"将{fields}贯穿检索、核价和展示，返回前比对目标。缺货时说明情况，不替换规格。")
        tests.append("指定非默认 SKU，再将它改为缺货，核对两次都没有切换到其他 SKU。")
    else:
        stage = "回答生成 · 结果核对"
        if issue == "answer_conflict":
            causes.append(f"本轮回复标出的{fields}与同一规格的商品卡数值不一致。")
            if detail.get("omissions"):
                fee = {"freight_major":"运费", "tariff_major":"关税"}[detail["omissions"][0]]
                evidence.append(f"到手价少算的金额与该规格的{fee}一致")
                causes.append(f"可能在合计时漏掉{fee}，需用不同费用复算排除巧合。")
                improvements.append(f"从同一报价读取到手合计，校验商品小计、运费和关税，重点检查{fee}是否漏计。")
                tests.append(f"保持商品小计和其他费用不变，单独增加{fee}，总额应增加同等金额。")
            else:
                improvements.append(f"用本次同规格的结构化{fields}生成答复，输出前逐项对账。")
        else:
            causes.append(f"同一规格的商品卡已有{fields}证据，但最终回复未覆盖该项请求。")
            improvements.append(f"在回复前核对请求清单，补上缺失的{fields}，无证据时明确说明。")
        tests.append(f"分别提供完整和缺失的{fields}证据，核对回答既不漏项也不虚构。")
    if goals:
        tests.append(f"用相同条件重新查询，逐项比对回复和商品卡中的{goals}，全程不发起交易。")
    return dict(stage=stage, evidence=evidence, causes=causes, suggestions=improvements, tests=tests,
                probes=[dict(label=LABELS[p["probe"]], before=RESULTS[p["before"]], current=RESULTS[p["now"]],
                             expected=RESULTS[p["expected"]], passed=p["now"] == p["expected"]) for p in probes])
