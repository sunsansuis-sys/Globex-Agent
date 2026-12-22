"""选购任务的有界投影。只持久化结构化条件和引用，不保存偏好副本、地址或交易授权。"""
from __future__ import annotations

import json

from app.application.dialog_negotiation import negotiate
from app.application import requirement_edit as editor
import re

from app.application.harness.search_planner import SearchPlanner
from app.application.harness.search_controller import ambiguous_constraints
from app.application.memory.preference_selector import material_constraints
from app.domain.catalog.product_search_spec import ProductSearchSpec

_DEST = re.compile(
    r"(?:改寄到?|改送到?|改到|寄到?|送到|送|配送至|发往|收货国家|目的地|收货地|配送地区|寄往)"
    r"\s*(?:改为|换成|改成|是|为|[:：])?\s*(中国|美国|日本|新加坡|欧盟|[a-z]{2})(?![a-z])", re.I)
_CODES = {"中国": "CN", "美国": "US", "日本": "JP", "新加坡": "SG", "欧盟": "EU"}
_RESET = re.compile(r"^(?:重新开始|清空(?:选购)?条件|新任务|新选购|换个话题|另一个需求|从头开始)")
_NUMBER = r"([0-9]{1,5}|[一二两三四五六七八九十])"
_QUANTITY = re.compile(r"(?<![第\d.一二三四五六七八九十])" + _NUMBER + r"\s*件(?!套)")
_ORDINAL = re.compile(r"第\s*" + _NUMBER + r"\s*(?:件|款|个)")
_AMBIGUOUS = re.compile(r"假设|例如|如果|不是|并非|或者|还是|[“”「」]")
_PRICE = ("price_scope", "price_max_major", "target_currency")
# 商品详情里的标题和规格是展示数据，不把里面的引号、件数、否定词等当成买家条件。
_DETAIL = re.compile(
    r"请进一步核对(?:「[^\n」]*」|“[^\n”]*”)（product_id=(P[0-9]{4,})"
    r"(?:，sku_id=(P[0-9]{4,}-S[0-9]+)，规格=(?:(?!，(?:product_id|sku_id)=)[^\n])*)?）的当前库存与到手价。"
    r"(?:按([1-9][0-9]{0,4})件、配送至([A-Z]{2})估算。)?"
    r"(?:\s*收货国家：([A-Z]{2})。)?", re.I)


def _detail_estimate(detail, previous):
    product, sku, quantity, country, resumed_country = detail.groups()
    # 旧版按钮未携带报价条件，仅从服务端上一批对应商品读取；不沿用价格和库存。
    card = next((p for p in previous.get("products", []) if p.get("product_id") == product.upper()
                 and (not sku or any(s.get("sku_id") == sku.upper() for s in p.get("skus", [])))), {})
    pricing = card.get("pricing") or {}
    destinations = card.get("ships_to") or []
    destination = (resumed_country or country or pricing.get("ship_to") or
                   (card.get("landed_price") or {}).get("ship_to") or
                   ("CN" if "CN" in destinations else next(iter(destinations), None)))
    return {"quantity": int(quantity or pricing.get("quantity") or 1),
            "ship_to": destination.upper() if destination else None}


def _number(raw):
    return int(raw) if raw.isdecimal() else "一二三四五六七八九十".index(raw.replace("两", "二")) + 1


_UNIT = r"\s*(?:件(?!套)|个|把|台|只|套)(?!装)"
_DELTA = re.compile(r"(?:再多买|多买|加买|再买|追加|增加|少买|减去|减少)\s*" + _NUMBER + _UNIT)
_CHOICE = re.compile(_NUMBER + r"(?:\s*[件个把台只套])?\s*(?:或是?|还是|、|到|至|~|-)\s*" + _NUMBER + _UNIT)


def _relative_quantity(text, prior):
    """相对数量仅在上一轮总量确定且本轮只有一个明确变更时生效。"""
    matches = list(_DELTA.finditer(text))
    halves = re.findall(r"数量\s*减半", text)
    if not matches and not halves:
        return False, None
    total = prior.get("quantity")
    if not total or len(matches) + len(halves) != 1:
        return True, None
    # 仅忽略独立且完整的保留指令，不吞掉“不要减半”等数量否定。
    clauses = re.split(r"[，,；;。]", text)
    stable = r"(?:(?:配送地区|地址|收货地|预算|单价|到手价)(?:保持)?(?:不变|不动|照旧)|(?:不要|不用|别)改(?:地址|配送地区|预算))"
    remaining = _DELTA.sub("", "，".join(c for c in clauses if not re.fullmatch(stable, c.strip())))
    if re.search(_NUMBER + _UNIT + r"|不|别|取消|至少|大概|左右|最多|[或再]|改为|改成", remaining):
        return True, None
    if halves:
        return True, total // 2 if total % 2 == 0 else None
    change = matches[0]
    count = _number(change[1])
    if not count:
        return True, None
    return True, total + (-count if change[0].startswith(("少", "减")) else count)


def _changes(text, prior, candidates, *, quantity_pending=False):
    """提取有把握的增量。歧义保留为待答项，避免下一句“继续”静默沿用旧值。"""
    update, ask = {}, {}
    destinations = [_CODES.get(x, x.upper()) for x in _DEST.findall(text)]
    ambiguous = _AMBIGUOUS.search(text)
    if destinations and (ambiguous or ambiguous_constraints(text) or len(destinations) != 1
                         or re.search(r"(?:别|不要|不再|不)(?:寄|送)|(?:美国|中国|日本|新加坡|欧盟)或", text)):
        ask["ship_to"] = "请明确一个配送地区"
    elif destinations and destinations[0] not in {"CN", "US", "JP", "SG", "EU"}:
        ask["ship_to"] = "请确认支持的配送地区"
    elif destinations:
        update["ship_to"] = destinations[0]
    elif re.search(r"改寄|改送|目的地改|收货地改", text):
        ask["ship_to"] = "请确认配送地区代码（CN、US、JP、EU 或 SG）"

    # 把比较数量先从购买数量中剔除，避免“对比两件，买三件”出现两个购买数量。
    pricing = re.sub(r"第\s*" + _NUMBER + r"件|(?:比较|对比|推荐|看看|找出)\s*" + _NUMBER + r"\s*件", "", text)
    pricing = re.sub(r"(?:返回|展示|给我看)\s*\d+\s*件(?:候选|商品|结果)", "", pricing)
    pricing = re.sub(r"数量\s*(?:改为|改成|为|是|[:：])?\s*" + _NUMBER + r"(?![\d件])", r"买\1件", pricing)
    # 只对明确的购买动词扩展量词，避免把“看三个候选”当采购数量。
    pricing = re.sub(r"(?:购买|买|改为|改成|换成|需要)\s*" + _NUMBER + r"\s*(?:个|把|台|只|套)(?!装)", r"买\1件", pricing)
    amounts = _QUANTITY.findall(pricing)
    relative, total = _relative_quantity(text, prior)
    if _CHOICE.search(text):
        ask["quantity"] = "请确认购买数量"
    elif relative:
        if quantity_pending or ambiguous or total is None or not 1 <= total <= 10000:
            ask["quantity"] = "请确认购买总数"
        else:
            update["quantity"] = total
    elif re.search(r"(?:数量|买|改为|改成)\s*(?:改成|改为|为|是)?\s*(?:零|负|[-+]\d|\d{6,}|\d+\.\d+)\s*(?:件|个|把|台|只|套|$)", pricing):
        ask["quantity"] = "请确认购买数量"
    elif amounts and (ambiguous or re.search("不要买|不买|不需要|至少|以上|左右", pricing) or len(amounts) != 1):
        ask["quantity"] = "请确认购买数量"
    elif amounts:
        if 1 <= _number(amounts[0]) <= 10000:
            update["quantity"] = _number(amounts[0])
        else:
            ask["quantity"] = "请确认购买数量"

    pricing = pricing.replace("单件商品价格", "商品单价")
    planner = SearchPlanner(re.sub(r"(单价|到手价|商品合计|预算)改(?:为|成)", r"\1为", pricing))
    if planner.goal.kind and not ambiguous:
        update["product_type"] = planner.goal.kind
    try:
        if "预算" in pricing and ambiguous_constraints(pricing):
            raise ValueError
        terms = planner.price_conditions({"price_max_major": None})
        if planner.goal.no_budget and not (terms or planner.goal.budget is not None or ambiguous):
            update.update(dict.fromkeys(_PRICE))
        elif planner.goal.no_budget:
            raise ValueError
        elif terms:
            update.update({k: terms[k] for k in _PRICE})
        elif planner.goal.budget is not None and not ambiguous:
            scope = prior.get("price_scope")
            if not scope and (prior.get("quantity", 1) > 1 or prior.get("ship_to") or destinations):
                raise ValueError
            update.update(price_scope=scope or "unit", price_max_major=planner.goal.budget,
                          target_currency=planner.goal.currency)
        elif re.search(r"(预算|单价|到手价|商品合计)(?:改为|改成|调整|降|提高|[0-9])", text):
            raise ValueError
    except ValueError:
        ask["price_scope"] = "请明确预算金额、币种及口径（单价、商品合计或到手价）"

    ordinal = _ORDINAL.findall(text)
    if ordinal:
        pos = _number(ordinal[0])
        ambiguous = ambiguous or re.search(r"(?:排除|不要|不选|不买)\s*第", text)
        if len(ordinal) == 1 and not ambiguous and 1 <= pos <= len(candidates):
            update["product_id"] = candidates[pos - 1]
        else:
            ask["product_id"] = "请明确要核对的商品编号"
    ids = ProductSearchSpec(normalized_query=text).exact_identifiers() if text.strip() else []
    # 一个商品编号和它的唯一规格共同指向该规格。多商品对比仍由原检索路径处理。
    if len(ids) > 1:
        parents = {value.split("-S")[0] for value in ids}
        skus = [value for value in ids if "-S" in value]
        if len(parents) == 1 and len(skus) == 1:
            ids = skus
        elif skus and (re.search(r"\b(?:product_id|sku_id)\s*[:：=]", text, re.I)
                       or not re.search(r"比较|对比|分别", text)):
            ask["product_id"] = "商品编号与规格不一致或存在多个规格，请确认要核对的商品和规格"
            update.update(product_id=None, sku_id=None)
            ids = []
    if ids and ordinal:
        if len(ids) != 1 or ids[0].split("-S")[0] != update.get("product_id"):
            ask["product_id"] = "序号与商品编号不一致，请确认要核对的商品"
            update.pop("product_id", None)
        elif "-S" in ids[0]:
            update["sku_id"] = ids[0]
    if ids and not ordinal:
        if ambiguous or re.search(r"(?:不要|不选|排除|不买)\s*P\d", text, re.I):
            ask["product_id"] = "请明确要核对的商品编号"
        else:
            update["product_id"] = ids[0].split("-S")[0] if len(ids) == 1 else None
            update["sku_id"] = ids[0] if len(ids) == 1 and "-S" in ids[0] else None
    if re.search("重新比较|换一批|不限款式", text):
        update["product_id"] = None
        update["sku_id"] = None
    if "product_id" in update:
        update.setdefault("sku_id", None)
    update.update(material_constraints(text, prior))
    return update, ask


def prepare_task(previous, text, *, automatic=False, resume=False, suggestion=None, quote_defaults=None, edit=None):
    old = previous.get("shoppingTask") or {}
    editable = editor.enabled()
    # 审批和澄清表单中的上下文都不是新选购指令。
    if resume or previous.get("toolApprovals") or text.startswith("买家已提交本轮澄清答案"):
        text = ""
    action = editor.action_for(text, edit) if editable and not (automatic or resume or previous.get("toolApprovals")) else "check"
    if action != "check":
        # 面板消息只作显示，不能被再次解释成补充条件或授权。
        text, suggestion = "", None
    if editable and not (automatic or resume) and re.match(r"^new task\b", text.strip(), re.I):
        text = re.sub(r"^new task\b", "新任务", text.strip(), flags=re.I)
    detail = None if automatic or resume else _DETAIL.fullmatch(text.strip())
    if detail:
        product, sku = detail.group(1, 2)
        text = f"仅核对 product_id={product}" + (f"，sku_id={sku}" if sku else "") + " 的当前库存与到手价。"
    choices = old.get("categoryChoices") or []
    chosen = next((row["kind"] for row in choices if not automatic and row.get("count", 0) > 0
                   and text.strip() == "沿用其他条件，改找" + row["kind"]), None)
    confirmed = None
    response = not automatic and text.strip() in ("采纳选购建议", "忽略选购建议")
    if response:
        from app.application.semantic_negotiation import action_label
        code = old.get("modelSuggestion")
        if (text.strip() == "采纳选购建议" and old.get("stage") == "clarify"
                and old.get("source") == "buyer" and action_label(code) and not old.get("questions")):
            confirmed = code
        text = ""
    reset = not automatic and _RESET.match(text.strip())
    if reset:
        old = {}
    prior = old.get("terms", {})
    candidates = old.get("candidates", [])
    overrides = old.get("overrides", {})
    # “只沿用…”是字段白名单。预算范围、金额和货币必须一起继承。
    keep = re.search(r"(?:只|仅)(?:保留|沿用|继承)\s*([^，,。；;]+)", text) if not automatic else None
    keep = keep and re.fullmatch(r"(?:地址|配送地区|收货地|数量|预算|和|与|、)+", keep[1]) and keep
    if keep:
        fields = set()
        if re.search("地址|配送地区|收货地", keep[1]):
            fields.add("ship_to")
        if "数量" in keep[1]:
            fields.add("quantity")
        if "预算" in keep[1]:
            fields.update(_PRICE)
        if fields:
            if prior.get("product_type"):
                fields.add("product_type")
            prior = {k: v for k, v in prior.items() if k in fields}
            overrides = {k: v for k, v in overrides.items() if k in fields}
            old = {**old, "questions": {k: v for k, v in old.get("questions", {}).items() if k in fields}}
            candidates = []
    update, ask = _changes(text, prior, candidates, quantity_pending="quantity" in old.get("questions", {}))
    # 仅在等待配送地区时接受单独的国家名，避免把产地、条件句或自动任务当成收货指令。
    if not automatic and not resume and "ship_to" in old.get("questions", {}):
        reply = text.strip().rstrip("。！!").strip().upper()
        code = _CODES.get(reply, reply)
        if code in _CODES.values():
            update["ship_to"] = code
    if chosen:
        update.update(product_type=chosen, product_id=None, sku_id=None)
        candidates = []
    if (not automatic and update.get("product_type") and prior.get("product_type")
            and update["product_type"] != prior["product_type"] and not re.search("沿用|保持|不变|同样|只保留|仅保留|仅继承|只继承", text)):
        old, candidates, prior, overrides, reset = {}, [], {}, {}, True
        update, ask = _changes(text, {}, [])
    if not automatic and update.get("product_type") and update["product_type"] != prior.get("product_type") and prior:
        # 即便明确沿用预算或地区，换品类也不能沿用上一轮具体商品或序号。
        candidates = []
        if _ORDINAL.search(text):
            ask["product_id"] = "商品类型已变化，请在重新检索后选择"
            update["product_id"] = None
            update["sku_id"] = None
        update.setdefault("product_id", None)
        update.setdefault("sku_id", None)
    if not automatic and not chosen and (keep or (update.get("product_type") and update["product_type"] != prior.get("product_type"))):
        old = {k: v for k, v in old.items() if k not in ("feedback", "seen", "references", "pendingFeedback", "historyFull")}
    # 否定序号只在有真实候选记录时用于排除，否则沿用原有澄清逻辑。
    if not automatic and old.get("references") and re.search(r"(?:不要|排除|不选)\s*(?:第|P\d)", text, re.I):
        positive = re.sub(r"(?:不要|排除|不选)\s*(?=第|P\d)", "", text, flags=re.I)
        resolved, errors = _changes(positive, prior, candidates)
        if resolved.get("product_id") and "product_id" not in errors:
            update["product_id"] = resolved["product_id"]
            ask.pop("product_id", None)
    if editable and not (automatic or resume or detail or previous.get("toolApprovals")):
        editor.extend_delta(update, ask, text, prior, edit)
    reference = update.get("product_id")
    feedback, pending, negotiating = negotiate(old, "" if automatic else text, prior, candidates, update, ask,
                                              confirmed=confirmed)
    if negotiating:
        old = {**old, "questions": {k:v for k,v in old.get("questions", {}).items()
                                   if k not in ("feedback", "product_id")}}
        if not pending:
            candidates = []
    if not automatic and not pending and re.search("换一批|重新比较|不限款式", text):
        candidates = []
    if automatic:
        # 每次从已领取的定义重建默认值。买家显式清除的字段以 null 覆盖。
        merged = {**update, **overrides}
        ask = {k: v for k, v in ask.items() if k not in overrides}
        if update.get("product_type") and overrides.get("product_type", update["product_type"]) != update["product_type"]:
            ask["product_type"] = "周期计划与会话中的商品类型不同，请先确认要继续的选购任务"
    else:
        overrides = {**overrides, **update}
        merged = {**prior, **update}
        ask = {**{k: v for k, v in old.get("questions", {}).items() if k not in update}, **ask}
    if quote_defaults and not (automatic or resume or detail):
        # 显式的报价与配送要求始终优先于首次会话默认值。
        aliases = {"美元":"USD","欧元":"EUR","人民币":"CNY","日元":"JPY","英镑":"GBP","港币":"HKD",
                   "澳元":"AUD","加元":"CAD","新加坡元":"SGD"}
        currencies = set(re.findall(r"\b(?:USD|EUR|CNY|JPY|GBP|HKD|AUD|CAD|SGD)\b", text.upper()))
        currencies.update(code for label, code in aliases.items() if label in text)
        if len(currencies) == 1 and "price_scope" not in ask and "target_currency" not in merged:
            merged["target_currency"] = currencies.pop()
        regions = re.findall(r"\b(?:ship(?:ping)?|deliver(?:y)?) to (?:the )?(US|USA|China|CN|Japan|JP|EU|SG|Singapore)\b", text, re.I)
        if len(regions)==1 and "ship_to" not in merged and "ship_to" not in ask:
            code = regions[0].upper()
            merged["ship_to"] = {"USA":"US","CHINA":"CN","JAPAN":"JP","SINGAPORE":"SG"}.get(code,code)
        for name, value in quote_defaults.items():
            if name not in ask and name not in merged:
                merged[name] = value
    terms = {k: v for k, v in merged.items() if v is not None}
    if editable:
        if terms.get("price_scope") != "landed" and ask.get("ship_to") == editor.LANDING:
            ask.pop("ship_to")
        ask.pop("undo", None)
    if terms.get("price_scope") == "landed" and not terms.get("ship_to"):
        ask.setdefault("ship_to", "到手价需要配送地区")
    if not old and previous.get("status") in ("error", "cancelled") and not reset:
        old = {"stage": "interrupted"}
    if not (action != "check" or response or old or terms or ask or reset or overrides or automatic
            or editable and editor.FOR_OTHERS.search(text) or re.search("比较|对比|下单|取消订单|仅核对", text)):
        return None
    extra = {k:old[k] for k in ("seen","references","historyFull") if k in old}
    if (editable and action != "check" and old.get("exactSelection")
            and not {"size", "color", "product_id", "sku_id", "product_type"}.intersection(update)):
        extra["exactSelection"] = old["exactSelection"]
    if detail and not ask:
        # 仅供本次估价，不把详情页的默认配送地写入后续交易或长期条件。
        extra["quoteEstimate"] = _detail_estimate(detail, previous)
    if response and not confirmed:
        extra["ignoredSuggestion"] = True
    if (suggestion and not (automatic or resume or reset or response or ask or negotiating or pending)
            and suggestion[0] == old and suggestion[2] == text and terms == prior
            and old.get("stage") == "review" and candidates and not update):
        from app.application.semantic_negotiation import action_label
        code = suggestion[1]
        if action_label(code) and ("fixed" not in code.split("+") or "price_max_major" in prior):
            extra["modelSuggestion"] = code
    if feedback:
        extra["feedback"] = feedback
    if pending:
        extra["pendingFeedback"] = pending
        if not reference and old.get("pendingFeedback") == pending:
            reference = old.get("pendingReference")
        if reference in candidates and reference in old.get("references", {}) and "product_id" not in ask:
            extra["pendingReference"] = reference
    task = dict(terms=terms, overrides=overrides, questions=ask, candidates=candidates, **extra,
                source="automation" if automatic else "approval" if resume else "buyer",
                previous=old.get("stage", "new"), stage="running", reset=bool(reset),
                memoryEdit=bool(not automatic and re.search("删除偏好|忘记|取消偏好|删除.*长期偏好|修改长期偏好", text)),
                readOnly=bool(chosen or response or "modelSuggestion" in extra or negotiating or old.get("stage") in ("interrupted", "stopped") and not resume
                              or re.match(r"^(?:仅|只)(?:继续)?核对", text)))
    return editor.version(task, previous.get("shoppingTask") or {}, update, action, text) if editable else task


def clarification(task, excluded):
    if task["memoryEdit"]:
        return
    terms = task["terms"]
    conflicts = set(terms.get("required_material_tags", [])) & (
        set(excluded) | set(terms.get("excluded_material_tags", [])))
    if conflicts:
        return "所需材质与排除条件冲突（" + "、".join(sorted(conflicts)) + "）。请更换材质或先核对偏好。不会自动修改长期偏好。"
    if task["questions"] and not task.get("preview"):
        if task.get("taskId"):
            questions = task["questions"]
            return (questions.get("ship_to") or next(iter(questions.values()))) + "。"
        return "。".join(task["questions"].values()) + "。"
    if code := task.get("modelSuggestion"):
        from app.application.semantic_negotiation import action_label
        return f"你是想{action_label(code)}吗？尚未修改选购条件。可回复“采纳选购建议”或“忽略选购建议”，也可以直接补充条件。"


def task_hint(task):
    data = {k: task[k] for k in ("terms", "source", "previous", "reset", "candidates", "readOnly")}
    if task.get("taskId"):
        data["removed"] = [k for k, v in task["overrides"].items() if v is None]
        data["revision"] = task["revision"]
        if order := task.get("exactSelection"):
            data["exactSelection"] = order
            data["recheck"] = "只核验这些商品编号。用一次商品检索重新查询完整编号列表，不替换规格，不沿用历史报价。"
        data["instruction"] = ("仅预览，收货地未知，禁止断言符合到手预算。" if task.get("preview")
                               else "条件已移除的字段不再沿用。修改或撤销后重新检索，不复用旧报价。")
    if feedback := task.get("feedback"):
        data["negotiation"] = dict(excluded=len(feedback.get("rejected", {})),
                                   otherBrand=bool(feedback.get("brands")), fixedBudget=bool(feedback.get("fixed")),
                                   capacityMl=feedback.get("capacity"), minCapacityMl=feedback.get("capacityFloor"))
    return ("本轮选购条件覆盖历史默认值、软偏好和自动化默认值。reset 时忽略旧选购要求。"
            "候选编号只供指代，按当前条件重新核价。中断后仅继续未完成的核对，不重放写操作，"
            "不把任务恢复视为授权。长期偏好变更、交易仍须单独确认。"
            + ("协商时按当前品类重新检索，只推荐新结果，未命中时说明原因，不沿用被拒的商品、品牌或可变颜色。"
               if task.get("feedback") else "") + "\n" + json.dumps(data, ensure_ascii=False))


def bind_search(task, args, *, exclusions=()):
    terms = task["terms"]
    if task["questions"] and not task.get("preview"):
        raise ValueError("选购条件仍需澄清")
    if task.get("taskId"):
        for key, default in (("quantity", 1), ("ship_to", None), ("price_scope", "unit"), ("target_currency", "CNY")):
            if key in task["overrides"] and key not in terms:
                args[key] = default
        if any(key in task["overrides"] for key in ("color", "size")):
            args["sku_spec"] = " ".join(terms[k] for k in ("color", "size") if k in terms) or None
        for key in editor.MATERIAL:
            if key in task["overrides"]:
                args[key] = list(exclusions) if key == "excluded_material_tags" else []
    for key in ("excluded_material_tags", "required_material_tags"):
        args[key] = list(dict.fromkeys([*args[key], *terms.get(key, [])]))
    if set(args["required_material_tags"]) & set(args["excluded_material_tags"]):
        raise ValueError("材质要求与排除条件冲突，请核实偏好")
    for key in ("quantity", "ship_to", *_PRICE):
        if key in terms:
            args[key] = terms[key]
        elif key == "price_max_major" and key in task["overrides"]:
            args[key] = None
    if task.get("preview"):
        args.update(ship_to=None, price_max_major=None, price_scope="unit")
    if estimate := task.get("quoteEstimate"):
        for key in ("ship_to", "quantity"):
            if key not in terms and estimate.get(key) is not None:
                args[key] = estimate[key]
    # 预算、地区等面板编辑不能让模型把精确选购变成品类召回。
    # 按原顺序一次重查整批 ID，库存、材质、预算等硬条件仍由目录逐个核验。
    if (order := task.get("exactSelection")) and not (terms.get("product_id") or terms.get("sku_id")):
        args.update(normalized_query=" ".join(order), product_id=None, sku_id=None,
                    compare_platforms=False, category=None, product_type=terms.get("product_type"),
                    sku_spec=" ".join(terms[k] for k in ("color", "size") if k in terms) or None,
                    top_k=len(order))
    if terms.get("product_id"):
        if args["product_id"] and args["product_id"] != terms["product_id"]:
            raise ValueError("与买家指定商品不一致，请核对编号")
        args["product_id"] = terms["product_id"]
    if terms.get("sku_id"):
        if args["sku_id"] and args["sku_id"] != terms["sku_id"]:
            raise ValueError("与买家指定规格不一致，请核对规格")
        args["sku_id"] = terms["sku_id"]
    if terms.get("product_type"):
        args["product_type"] = terms["product_type"]
    if size := task.get("feedback", {}).get("capacity"):
        args["normalized_query"] = f'{args["normalized_query"]}，容量{size}毫升'
    if floor := task.get("feedback", {}).get("capacityFloor"):
        args["normalized_query"] = f'{args["normalized_query"]}，容量至少{floor}毫升'
