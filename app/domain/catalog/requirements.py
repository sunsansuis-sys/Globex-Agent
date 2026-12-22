"""只从结构化型号和同一销售规格取证，查询原文不进入共享缓存。"""
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
import re
import unicodedata

from app.domain.catalog.product_attributes import product_type_aliases


_DIGITS = dict(zip("零一二三四五六七八九", range(10)), 两=2, 双=2, 单=1)
_SCALE = {"十":10, "百":100, "千":1000, "万":10000}
_NUM = r"(?:\d{1,9}(?:\.\d{1,4})?|[零一二两三四五六七八九十百千万双单]{1,10})"
_UNITS = {
    "ml":"毫升", "毫升":"毫升", "l":"毫升", "升":"毫升", "mah":"毫安时", "毫安时":"毫安时",
    "w":"瓦", "瓦":"瓦", "瓦特":"瓦", "口":"接口数", "个口":"接口数", "个接口":"接口数",
    "件套":"套装件数", "件":"套装件数", "流明":"流明", "lm":"流明", "cm":"厘米","厘米":"厘米",
    "°c":"摄氏度","摄氏度":"摄氏度","度":"摄氏度","层过滤":"过滤层数","档":"档位",
}
_AMOUNT = re.compile(r"(?<![\d.])(?P<minus>零下|负|-)?(?P<n>"+_NUM+r")\s*(?P<u>"+
                     "|".join(sorted(_UNITS,key=len,reverse=True))+r")(?![a-z])")
_CRI = re.compile(r"(?:显色指数|cri)(?:必须|至少|达到|为|≥|\s)*("+_NUM+r")")
_HDMI = re.compile(r"(双|单个?|两个?)?\s*hdmi")
_FEATURES = {
    "防雨罩":r"防雨罩", "独立水袋仓":r"独立水袋仓", "双层压缩":r"双层压缩",
    "干湿分离":r"干湿分离", "全球插脚":r"全球插脚", "千兆网口":r"千兆网口",
    "网口":r"(?<!千兆)网口", "自带USB-C线":r"自带\s*(?:usb[- ]?)?c\s*(?:口)?线",
    "鬓角修剪":r"鬓角修剪器?|修剪鬓角", "缺水断电":r"缺水(?:自动)?断电",
    "旋转底座":r"旋转底座", "负离子":r"负离子", "双电压":r"双电压",
    "主动降噪":r"主动降噪", "无线充电":r"无线充电", "防风帽":r"防风帽",
    "4K60Hz":r"4k\s*60\s*hz",
}
_FEATURES = {k:re.compile(v) for k,v in _FEATURES.items()}


def _number(text):
    if text[0].isdigit():
        return Decimal(text)
    total = part = digit = 0
    for char in text:
        if char in _DIGITS:
            digit = digit * 10 + _DIGITS[char]
        elif char == "万":
            total += (part + digit or 1) * 10000
            part = digit = 0
        else:
            part += (digit or 1) * _SCALE[char]
            digit = 0
    return Decimal(total + part + digit)


def _operator(prefix, suffix):
    if re.search(r"(?:至少|不低于|不少于|>=|≥|at least)\s*$",prefix) or suffix.startswith("以上"):
        return "≥"
    if re.search(r"(?:最多|不超过|至多|<=|≤|at most)\s*$",prefix) or suffix.startswith("以下"):
        return "≤"
    if re.search(r"(?:不要|排除|不能是|不是|不带|不含|无|without|不要带|不要有|不支持|没有|不具备|不需要|禁止)\s*$",prefix):
        return "≠"
    return "="


@dataclass(frozen=True)
class Requirement:
    key: str
    op: str
    value: Decimal

    def label(self):
        if self.key.startswith("检测:"):
            return "检测功能"
        if self.key in _FEATURES:
            return ("有" if self.value else "无") + self.key
        return f"{self.key}{self.op}{self.value:f}"

    def accepts(self, actual):
        return {"=":actual==self.value, "≠":actual!=self.value,
                "≥":actual>=self.value, "≤":actual<=self.value}[self.op]


def parse(text, *, query=True):
    text = unicodedata.normalize("NFKC",text).casefold()
    result = []
    # 检测目标也必须在规格里有对应能力，不能用同主题的日用品替代检测仪。
    for m in re.finditer(r"\btest\b[^.,;]{0,60}\bfor ([a-z]+)|(?:检测|测量)(?:水中|饮用水中)?([\u3400-\u9fff]{1,8})含量",text):
        result.append(Requirement("检测:"+ (m[1] or m[2]),"=",Decimal(1)))
    for m in _AMOUNT.finditer(text):
        raw, unit = m["n"], m["u"]
        if query and unit=="件":  # 买三件并不要求三件套
            continue
        if unit=="度" and "舒适温" not in text:
            continue
        if raw in ("双","单") and unit not in ("口","层过滤"):
            continue
        value = _number(raw)
        if unit in ("升","l"):
            value *= 1000
        if m["minus"]:
            value = -value
        op = _operator(text[:m.start()],text[m.end():])
        result.append(Requirement(_UNITS[unit],op,value))
    for m in _CRI.finditer(text):
        result.append(Requirement("显色指数",_operator(text[:m.start(1)],text[m.end():]),_number(m[1])))
    for m in _HDMI.finditer(text):
        if m[1] or not query:
            result.append(Requirement("HDMI数量","=",Decimal(2 if m[1] in ("双","两","两个") else 1)))
    for name, pattern in _FEATURES.items():
        for m in pattern.finditer(text):
            present = _operator(text[:m.start()],"")!="≠"
            result.append(Requirement(name,"=",Decimal(present)))
    return tuple(dict.fromkeys(result))


@lru_cache(maxsize=8192)
def _facts(model, sku):
    facts = {}
    for r in parse(model,query=False)+parse(sku,query=False):
        facts.setdefault(r.key,set()).add(r.value)
    if facts.get("千兆网口")=={1}:
        facts.setdefault("网口",set()).add(Decimal(1))
    return facts


def check(product, sku, requirements):
    # 跨平台映射冲突仍禁止跨记录取证。正式套装名在本条目内可独立核对件数，
    # 仍须和本条目的型号、SKU 一致，其他参数一律不使用此例外。
    bundle_names = [alias for alias in product_type_aliases(product.effective_product_type)
                    if alias.endswith("件套") and alias in product.title] if any(
                        r.key == "套装件数" for r in requirements) else []
    if product.mapping_conflict and (not bundle_names or any(r.key != "套装件数" for r in requirements)):
        return "requirement_conflict"
    model = product.model_spec
    if isinstance(model, dict):
        model = f"{model.get('value','')} {model.get('unit','')}"
    model = model if isinstance(model,str) else ""
    for alias in bundle_names:
        model += " " + alias
    facts = _facts(model,sku.spec)
    missing = False
    for r in requirements:
        values = facts.get(r.key)
        if not values:
            missing = True
        elif len(values)>1:
            return "requirement_conflict"
        elif not r.accepts(next(iter(values))):
            return "requirement_mismatch"
    return "requirement_unknown" if missing else None
