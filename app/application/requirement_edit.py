"""可编辑条件。只记录有限的结构化快照，不复制报价、候选和长期记忆。"""
import os
import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.localization import DESTINATIONS
from app.domain.catalog.money import SUPPORTED_CURRENCIES

PRICE = ("price_scope", "price_max_major", "target_currency")
MATERIAL = ("required_material_tags", "excluded_material_tags")
Tag = Literal["合成聚合物", "天然纤维", "金属", "陶瓷", "玻璃"]
COLORS = {"black": "黑色", "white": "白色", "grey": "灰色", "gray": "灰色", "blue": "蓝色", "red": "红色"}
LANDING = "到手价需要配送地区"
FOR_OTHERS = re.compile(
    r"(?:给|帮|替)(?:别人|他人|朋友|家人|妈妈|爸爸|同事)|\bfor (?:my |a )?(?:friend|someone else|mom|dad)\b",
    re.I,
)


def enabled():
    return os.getenv("GLOBEX_REQUIREMENT_EDITOR") == "1"


class Changes(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    quantity: int | None = Field(default=None, ge=1, le=10000)
    ship_to: str | None = None
    size: Literal["XXS", "XS", "S", "M", "L", "XL", "XXL"] | None = None
    color: Literal["黑色", "白色", "红色", "蓝色", "灰色"] | None = None
    price_max_major: float | None = Field(default=None, ge=0, le=1e9)
    price_scope: Literal["unit", "subtotal", "landed"] | None = None
    target_currency: str | None = None
    required_material_tags: list[Tag] | None = Field(default=None, max_length=5)
    excluded_material_tags: list[Tag] | None = Field(default=None, max_length=5)

    @model_validator(mode="after")
    def validate_delta(self):
        if not self.model_fields_set or self.ship_to is not None and self.ship_to not in DESTINATIONS:
            raise ValueError("请核对地区和变更内容")
        if self.price_max_major is not None:
            if not self.price_scope or self.target_currency not in SUPPORTED_CURRENCIES:
                raise ValueError("缺少预算口径或币种")
        elif set(PRICE).intersection(self.model_fields_set) and (
                "price_max_major" not in self.model_fields_set or self.price_scope is not None or self.target_currency is not None):
            raise ValueError("缺少预算金额")
        return self


class RequirementEdit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    taskId: str = Field(max_length=32)
    revision: int = Field(ge=0)
    action: Literal["check", "set", "skip", "preview", "undo"]
    changes: Changes | None = None

    @model_validator(mode="after")
    def check_action(self):
        if (self.action == "set") != (self.changes is not None):
            raise ValueError("变更与操作不符")
        return self


def action_for(text, edit):
    if edit and edit.action != "check":
        return edit.action
    command = text.strip().lower().rstrip("。.!！")
    if command in ("撤销", "撤销并重新核验", "撤销上次修改", "撤销上一步", "undo", "undo last change"):
        return "undo"
    if command in ("跳过", "跳过追问", "skip", "先看候选", "show candidates", "preview"):
        return "preview"
    return "check"


def _budget_command(query, prior):
    if ("price_max_major" in prior and "quantity" not in prior
            and re.fullmatch(r"(?:改到|改为|改成|change to )\s*\d{1,9}(?:\.\d{1,2})?", query)):
        query = re.sub(r"^(?:改到|改为|改成|change to )", "预算", query)
    return re.fullmatch(
        r"(?:change |set )?(预算|单价|商品小计|商品合计|到手价|含运税总价|budget|unit price|subtotal|landed(?: total)?)"
        r"\s*(?:为|改为|改到|改成|不超过|to |:|<=)?\s*([a-z]{3})?\s*(\d{1,9}(?:\.\d{1,2})?)\s*(元|美元|欧元|日元|[a-z]{3})?", query)


def extend_delta(update, ask, text, prior, edit):
    if edit and edit.changes:
        update.update(edit.changes.model_dump(exclude_unset=True))
        if update.get("price_max_major", 1) is None:
            update.update(dict.fromkeys(PRICE))
        return
    query = text.strip().lower().rstrip("。.!！")
    for key, label in (("ship_to", "配送地区|收货地|destination"), ("quantity", "数量|quantity"),
                       ("size", "尺码|size"), ("color", "颜色|colou?r"), ("price_scope", "预算|budget")):
        if re.fullmatch(rf"(?:删除|移除|清除|取消|不限|remove |clear )(?:{label})", query):
            ask.pop(key, None)
            update.update(dict.fromkeys(PRICE if key == "price_scope" else [key]))
            return
    if re.search(r"假设|不想|不要|如果|不是|并非|例如|[“”「」]|\b(?:if|not|except|without)\b", query):
        return
    for key, pattern, label in (
        ("size", r"(?<![a-z0-9'-])(?:size\s*)?(xxs|xs|xxl|xl|s|m|l)(?![a-z0-9-])", "尺码"),
        ("color", r"黑色|白色|灰色|蓝色|红色|\b(?:black|white|grey|gray|blue|red)\b", "颜色"),
        ("ship_to", r"\b(?:ship(?:ping)?|deliver(?:y)?) to (?:the )?(us|usa|china|cn|japan|jp|eu|sg|singapore)\b", "配送地区"),
        ("quantity", r"\b(?:quantity|buy)\s*(?:to |: *)?(\d{1,5})\b(?!\.)", "购买数量"),
    ):
        if key == "size" and not (
            re.search(r"尺码|码数|(?:xxs|xs|xxl|xl|s|m|l)码|\bsize\b", query)
            or "size" in prior
            or update.get("product_type", prior.get("product_type")) in (
                "连帽卫衣", "羽绒服", "羊毛衫", "羊绒衫", "针织衫", "风衣", "西装",
                "衬衫", "T恤", "阔腿裤", "牛仔裤", "连衣裙", "半身裙", "运动鞋")
        ):
            continue
        matches = set(re.findall(pattern, query))
        if not matches:
            continue
        value = matches.pop()
        if key == "size":
            value = value.upper()
        elif key == "color":
            value = COLORS.get(value, value)
        elif key == "ship_to":
            value = {"usa": "US", "china": "CN", "japan": "JP", "singapore": "SG"}.get(value, value.upper())
        else:
            value = int(value)
        if (matches or key in ask or update.get(key, value) != value
                or key == "quantity" and not 1 <= value <= 10000):
            ask[key] = f"请确认一个{label}"
            update.pop(key, None)
        else:
            update[key] = value
    budget = _budget_command(query, prior)
    if budget and not (budget[2] and budget[4]):
        label, prefix, amount, suffix = budget.groups()
        unit = (prefix or suffix or prior.get("target_currency") or "CNY").upper()
        currency = {"元": "CNY", "美元": "USD", "欧元": "EUR", "日元": "JPY"}.get(unit, unit)
        scope = ("unit" if label in ("单价", "unit price") else
                 "subtotal" if label in ("商品小计", "商品合计", "subtotal") else
                 prior.get("price_scope") if label in ("预算", "budget") else "landed")
        if currency in SUPPORTED_CURRENCIES and (scope or prior.get("quantity", 1) == 1 and not prior.get("ship_to")):
            update.update(price_scope=scope or "unit", target_currency=currency, price_max_major=float(amount))
            ask.pop("price_scope", None)
        else:
            ask["price_scope"] = "请确认预算币种和口径"


def version(task, old, delta, action, text):
    old = {} if task["reset"] else old
    history = list(old.get("undoStack", []))
    terms = task["terms"]
    questions = task["questions"]
    if action == "undo" and history:
        restored = history.pop()
        for key in ("terms", "questions", "overrides"):
            task[key] = restored[key]
        terms, questions = task["terms"], task["questions"]
        # 明确撤销新增项，防止模型从旧消息中重新补回该项。
        task["overrides"] = {**dict.fromkeys(old.get("overrides", {}).keys() - terms.keys()), **task["overrides"]}
        task.pop("feedback", None)
        if "feedback" in restored:
            task["feedback"] = restored["feedback"]
    elif action == "undo":
        questions = task["questions"] = {**questions, "undo": "没有可撤销的条件修改"}
    elif old and any(task.get(k, {}) != old.get(k, {}) for k in ("terms", "questions", "feedback")):
        history.append({key: old.get(key, {}) for key in ("terms", "questions", "overrides", "feedback")})
    # 面板字段来自已通过版本校验的编辑。聊天仅接管单独的预算变更，避免截断复合请求。
    command = text.strip().lower().rstrip("。.!！")
    budget_only = (action == "check" and "price_max_major" in delta and delta.keys() <= set(PRICE)
                   and (_budget_command(command, old.get("terms", {}))
                        or re.fullmatch(r"(?:删除|移除|清除|取消|不限|remove |clear )(?:预算|budget)", command)))
    # 到手预算可能暂时缺少目的地。补齐地区后再核价，不在追问时丢失原始目标。
    destination_answer = (old.get("budgetRefresh") and old.get("questions", {}).get("ship_to") == LANDING
                          and set(delta) == {"ship_to"} and terms.get("ship_to"))
    undo_budget = action == "undo" and any(terms.get(k) != old.get("terms", {}).get(k) for k in PRICE)
    if old and task["source"] == "buyer" and (
            action == "set" and "price_max_major" in delta or budget_only or undo_budget or destination_answer):
        task.update(budgetRefresh=True, readOnly=True)
        if (budget_only or destination_answer) and old.get("exactSelection"):
            task["exactSelection"] = old["exactSelection"]
        if old.get("searchRef"):
            task["searchRef"] = old["searchRef"]
    if action != "check" or task.get("budgetRefresh") or terms != old.get("terms", {}):
        task["candidates"] = []
        task.pop("references", None)
    if action in ("preview", "skip") and questions == {"ship_to": LANDING}:
        task["preview"] = True
    if old.get("forOthers") or FOR_OTHERS.search(text):
        task["forOthers"] = True
    if action != "check" or task.get("forOthers"):
        task["readOnly"] = True
    constraints = {}
    for key in sorted(terms.keys() | questions.keys()):
        source = ("automation" if task["source"] == "automation" else
                  "current" if key in delta and action != "undo" else
                  "default" if key in terms and key not in task["overrides"] else "history")
        pending = key in questions or key in PRICE and "price_scope" in questions
        if key in MATERIAL and set(terms.get(MATERIAL[0], [])) & set(terms.get(MATERIAL[1], [])):
            pending = True
        constraints[key] = dict(source=source, required=source != "default",
                                confirmed=not pending and source != "default")
    revision = old.get("revision", 0) + 1
    # 普通续问可以核对上一轮证据，但改回相同条件也必须取得新的检索证据。
    invalidated = action != "check" or task.get("budgetRefresh", False) or any(task.get(k, {}) != old.get(k, {}) for k in (
        "terms", "overrides", "questions", "feedback", "preview", "quoteEstimate"))
    task.update(taskId=old.get("taskId") or uuid4().hex, revision=revision,
                evidenceRevision=revision if invalidated else old.get("evidenceRevision", revision),
                constraints=constraints, undoStack=history[-10:], canUndo=bool(history))
    return task
