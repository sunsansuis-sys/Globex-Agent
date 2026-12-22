"""聊天协商只读取服务端已展示的商品与报价，不把自由文本保存为长期偏好。"""
import re

from app.application.usecases.catalog_negotiation import Feedback
from app.domain.catalog.requirements import parse
from app.domain.catalog.sku_quote import SCOPES


def capacity(text):
    values = {r.value for r in parse(text or "") if r.key == "毫升" and r.op == "="}
    if len(values) == 1:
        value = next(iter(values))
        if 0 < value < 10**9 and int(value) == value:
            return int(value)


def remember_cards(task, cards):
    """保留有界的同款引用，仅当前列表需要报价和规格。"""
    seen = task.setdefault("seen", {})
    current = {}
    for card in cards[:50]:
        pid = card["product_id"]
        if pid not in seen and len(seen) >= 100:
            task["historyFull"] = True
            continue
        seen[pid] = card.get("canonical_product_id") or ""
        quote = card.get("pricing") or {}
        scope = quote.get("price_scope")
        current[pid] = dict(brand=card.get("brand"), scope=scope, currency=quote.get("currency"),
                            amount=quote.get(SCOPES.get(scope)), quantity=quote.get("quantity"),
                            ship_to=quote.get("ship_to"), capacity=capacity(quote.get("spec")))
    task["references"] = current


def policy(task, buyer):
    data = task.get("feedback") or {}
    if not data:
        return None
    identity = Feedback(buyer)
    rejected = data.get("rejected", {})
    keys = frozenset(identity.token(group, pid) for pid, group in rejected.items())
    return Feedback(buyer, keys, data.get("fixed", False), frozenset(data.get("brands", [])),
                    frozenset(rejected))


_ORDER = ("history", "batch", "reject", "brand", "cheaper", "fixed", "capacity", "minimum")


def combine(parts):
    """任一分句未知或条件相互冲突时，不返回残缺的协商建议。"""
    chosen = set(parts)
    if not chosen or chosen.difference(_ORDER):
        return None
    if {"capacity", "minimum"} <= chosen or {"batch", "reject"} <= chosen:
        return None
    if "history" in chosen:
        chosen.difference_update(("batch", "reject"))
    if chosen.intersection(("brand", "cheaper")):
        chosen.discard("reject")
    if len(chosen) > 4:
        return None
    return "+".join(k for k in _ORDER if k in chosen)


def _action(text):
    text = re.sub(r"\s+", "", text)
    actions = []
    if re.search("之前推荐过的不要再推荐|推荐过的都不要|不要重复推荐|之前的都不要", text):
        actions.append("history")
    if re.search("换一批|这(?:批|几款|些)都(?:不要|不太?喜欢|不合适)", text):
        actions.append("batch")
    if re.search("换个品牌|换(一个|其他|别的)品牌|换个牌子|不要这个品牌", text):
        actions.append("brand")
    if re.search("太贵|便宜一点|便宜点|更便宜的|价格再?低一?点", text):
        actions.append("cheaper")
    if re.search("容量(?:不能|不可|不要|不许)(?:减少|缩小|变小|降低)|容量不低于原", text):
        actions.append("minimum")
    if re.search("颜色可以变|颜色可以换|颜色可换|颜色不限|换个颜色", text) and re.search("容量(不能变(?!小)|不变|保持|必须|还是)", text):
        actions.append("capacity")
    if re.search(r"换一款|换个款式|这款不要|(?:不要|排除|不选)(?:这款|这个|第.{1,5}[款件个]|P\d+)", text, re.I):
        actions.append("reject")
    if re.search("不提高预算|预算不能加|不要提高预算|预算不增加", text):
        actions.append("fixed")
    return (combine(actions) or "conflict") if actions else None


def negotiate(old, text, prior, candidates, update, ask, *, confirmed=None):
    """对完整的动作组先核对，再一次性提交。缺少参照物时只保存动作组。"""
    original = old.get("feedback", {})
    state = dict(original)
    seen = old.get("seen", {})
    refs = old.get("references", {})
    pending = old.get("pendingFeedback")
    if text.strip(" 。！") in ("清除本轮反馈", "清除选购反馈"):
        return {}, None, True
    action = confirmed or _action(text)
    if action and not old and not seen and action not in ("fixed", "history", "batch", "reject"):
        return state, pending, False
    if not action and pending and (update.get("product_id") or capacity(text)
                                   or update.get("price_max_major") is not None):
        action = pending
    if not action:
        return state, pending, False
    if action == "brand_cheaper":  # G10.10 未完成的澄清
        action = "brand+cheaper"
    parts = set(action.split("+"))

    def unclear(message):
        ask["feedback"] = message
        return dict(original), action, True

    pid = update.pop("product_id", None)
    update.pop("sku_id", None)
    if not combine(parts) or re.search(r"如果|假如|不是|不要换|不用换|别换|不太贵|不要更便宜|或者|[“”「」]", text):
        action = None
        return unclear("请明确是否要换款及要保留的条件，或输入清除选购反馈")
    if "fixed" in parts:
        if update.get("price_max_major", prior.get("price_max_major")) is None:
            return unclear("请明确预算金额和计价口径")
        state["fixed"] = True
        if parts == {"fixed"}:
            return state, None, True
    if not seen:
        if action == "batch":
            update.update(product_id=None, sku_id=None)
            return state, None, True
        return unclear("没有可核验的历史候选，请重新开始并说明商品需求")
    if "history" in parts and old.get("historyFull"):
        return unclear("已超过历史记录范围，请重新开始选购")
    if "product_id" in ask or (pid and pid not in candidates):
        return unclear("请明确要调整的当前商品序号")
    selected = list(seen) if "history" in parts else list(candidates) if "batch" in parts else []
    if parts.intersection(("history", "batch")) and (not selected or any(k not in seen for k in selected)):
        return unclear("当前没有可排除的完整列表，请重新开始选购")
    pid = pid or (old.get("pendingReference") if pending == action else None)
    pid = pid or prior.get("product_id") or (candidates[0] if len(candidates) == 1 else None)
    card = refs.get(pid, {}) if pid in candidates else {}
    if parts.intersection(("reject", "brand", "cheaper")):
        if not card:
            return unclear("请指定当前列表中的序号，例如第一款")
        selected.append(pid)
    if "brand" in parts:
        brand = (card["brand"] or "").strip().casefold()
        if not brand:
            return unclear("该商品品牌不明，请指定其他候选序号")
        state["brands"] = sorted(set(state.get("brands", [])) | {brand})
    if parts.intersection(("capacity", "minimum")):
        explicit = [r for r in parse(text) if r.key == "毫升"]
        if explicit and not capacity(text):
            return unclear("请明确一个要保留的容量")
        size = capacity(text) or card.get("capacity")
        if not size and candidates and not pid:
            sizes = {refs.get(k, {}).get("capacity") for k in candidates}
            if len(sizes) == 1:
                size = sizes.pop()
        if not size:
            return unclear("请明确要保留的容量，例如 20L")
        if "minimum" in parts:
            state["capacityFloor"] = max(size, card.get("capacity") or 0, state.get("capacityFloor", 0))
        else:
            state["capacity"] = size
        if state.get("capacity", float("inf")) < state.get("capacityFloor", 0):
            return unclear("指定容量与已保留的容量下限冲突，请核对或清除选购反馈")
    if "cheaper" in parts:
        scope, amount = card["scope"], card["amount"]
        terms = {**prior, **update}
        if (not amount or not card["currency"] or scope not in SCOPES
                or scope != terms.get("price_scope", scope)
                or card["currency"] != terms.get("target_currency", card["currency"])
                or (scope != "unit" and card["quantity"] != terms.get("quantity", 1))
                or (scope == "landed" and card["ship_to"] != terms.get("ship_to"))):
            return unclear("报价条件不足或已变化，请清除选购反馈后明确新预算")
        upper = round(amount - 0.01, 2)
        limit = terms.get("price_max_major")
        update.update(price_scope=scope, target_currency=card["currency"],
                      price_max_major=min(upper, limit) if limit is not None else upper)
        state["fixed"] = True
    if selected:
        state["rejected"] = {**state.get("rejected", {}), **{k: seen[k] for k in selected}}
    update.update(product_id=None, sku_id=None)
    return state, None, True
