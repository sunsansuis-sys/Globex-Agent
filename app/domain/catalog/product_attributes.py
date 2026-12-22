# -*- coding: utf-8 -*-
"""保守的商品类型规范化：宽泛类目、描述中的用途词都不能充当商品事实。"""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from app.domain.catalog.product_names import CATALOG_NAMES


# 类型是有限词表；增加别名不修改商品目录，也不补造重量等商品事实。
_TYPE_ALIASES: dict[str, tuple[str, ...]] = {
    "笔记本电脑": ("笔记本电脑整机", "laptop computer", "笔电整机"),
    "智能手机": ("智能手机", "smartphone"),
    "显示器": ("外接显示器", "电脑显示器", "external monitor"),
    "空气净化器": ("空气净化器", "air purifier"),
    "电饭煲": ("电饭煲", "rice cooker"),
    "羽绒服": ("羽绒服", "羽绒衣", "down jacket"),
    "羊绒衫": ("羊绒衫", "羊绒毛衣", "cashmere sweater"),
    "风衣": ("长款风衣", "风衣"),
    "西装": ("西装", "西服"),
    "羊毛衫": ("羊毛衫", "羊毛毛衣", "羊毛针织衫", "wool sweater"),
    "针织衫": ("针织衫", "毛衣", "针织开衫"),
    "衬衫": ("衬衫", "衬衣"),
    "T恤": ("T恤", "T-shirt"),
    "阔腿裤": ("阔腿裤",),
    "牛仔裤": ("牛仔裤",),
    "连衣裙": ("连衣裙",),
    "半身裙": ("半身裙",),
    "运动鞋": ("运动鞋", "跑鞋", "running shoes"),
    "连帽卫衣": ("连帽卫衣", "hoodie"),
    "洁面乳": ("洁面乳", "洗面奶", "facial cleanser"),
    "洗发水": ("洗发水整瓶", "shampoo bottle"),
    "燕麦片": ("燕麦片", "rolled oats"),
    "咖啡豆": ("烘焙咖啡豆", "roasted coffee beans"),
    "瑜伽垫": ("瑜伽垫", "yoga mat"),
    "帐篷": ("露营帐篷", "camping tent"),
    "床单": ("纯棉床单", "cotton bedsheet"),
    "靠垫": ("沙发靠垫", "sofa cushion"),
    "键盘": ("机械键盘", "mechanical keyboard"),
    "中性笔": ("中性笔", "gel pen"),
    "背包": ("背包", "双肩包", "backpack", "daypack", "rucksack"),
    "颈枕": ("颈枕", "旅行枕", "u型枕", "neck pillow", "travel pillow"),
    "眼罩": ("眼罩", "sleep mask", "eye mask"),
    "旅行套装": ("旅行套装", "旅行三件套", "travel kit", "travel set"),
    "行李箱": ("行李箱", "旅行箱", "登机箱", "suitcase", "luggage case"),
    "腰包": ("腰包", "胸包", "waist bag", "belt bag", "fanny pack"),
    "收纳袋": ("收纳袋", "收纳包", "收纳方块", "packing cube", "storage pouch"),
    "耳机": ("耳机", "headphones", "headphone", "earbuds", "earphones"),
    "充电器": ("充电器", "charger"),
    "移动电源": ("移动电源", "充电宝", "power bank"),
    "数据线": ("数据线", "充电线", "charging cable", "usb cable"),
    "转换插头": ("转换插头", "travel adapter", "plug adapter"),
    "露营灯": ("露营灯", "营地灯", "camping lantern", "camp lantern"),
    "手电筒": ("手电筒", "手电", "flashlight", "torch"),
    "登山杖": ("登山杖", "trekking poles", "trekking pole", "hiking poles"),
    "睡袋": ("睡袋", "sleeping bag"),
    "睡袋内胆": ("睡袋内胆", "sleeping bag liner"),
    "水壶": ("水壶", "水瓶", "water bottle"),
    "咖啡杯": ("咖啡杯", "马克杯", "coffee mug", "mug"),
    "茶具套装": ("茶具套装", "tea set"),
    "餐具套装": ("餐具套装", "cutlery set"),
    "炊具套装": ("炊具套装", "cookware set"),
    "折叠凳": ("折叠凳", "露营凳", "camping stool", "folding stool"),
    "防潮垫": ("防潮垫", "sleeping pad", "camping mat"),
    "雨伞": ("雨伞", "晴雨伞", "umbrella"),
    "毛巾": ("毛巾", "towel"),
    "耳塞": ("隔音耳塞", "earplugs", "earplug"),
    "风扇": ("风扇", "neck fan", "portable fan"),
    "挂烫机": ("挂烫机", "garment steamer"),
    "外套": ("外套", "防风衣", "windbreaker", "jacket"),
}


APPAREL = frozenset({"羽绒服", "羊绒衫", "风衣", "西装", "羊毛衫", "针织衫", "衬衫", "T恤", "阔腿裤", "牛仔裤", "连衣裙", "半身裙", "连帽卫衣", "外套"})


def browse_apparel(query: str) -> bool:
    """只接受泛选购，不能把缺失的具体款式放宽为全类。"""
    if not re.search(r"衣服|服装|服饰|衣物", query) or re.search(r"不想买|不要买|不买|不想要", query):
        return False
    # 只消去浏览意图与泛类目词，残留具体品名或条件时继续走常规检索。
    remaining = re.sub(
        r"服装鞋帽|服装|衣服|衣物|服饰|穿搭|潮流|流行|热门|趋势|品类|类别|款式|当季|时尚|休闲|日常|男女|"
        r"推荐|建议|看看|逛逛|挑选|选择|随便|具体|适合|大众|新款|今年|现在|最近|购物|知道|明确|确定|哪些|"
        r"什么|几个|几种|一下|一些|但是|可以|比较|还没|[我你想买帮不要的给也还请看有吗呢和先点些了啊很，。！？、,.?\s]",
        "", query)
    return not remaining


# 同义词仅用于已知品类判断。型号、材质、尺寸、重量不由翻译推断。
_EXTRA_NAMES = {
    "背包": ("登山包", "mochila", "wanderrucksack", "sac à dos", "リュック", "rugzak", "wandelrugzak", "plecak", "ryggsäck", "zaino", "バックパック"),
    "收纳袋": ("packing cubes", "packing organizer", "packing organisers", "cubos de embalaje", "packwürfel", "cubes de rangement", "パッキングキューブ", "packkuber"),
    "颈枕": ("coussin de voyage", "almohada cervical", "nackenkissen", "ネックピロー", "reiskussen", "poduszka podróżna", "cuscino da viaggio"),
    "充电器": ("充电头", "cargador", "ladegerät", "chargeur", "充電器", "oplader", "ładowarka", "caricatore", "carregador", "laddare"),
    "耳机": ("auriculares", "kopfhörer", "ヘッドホン", "hoofdtelefoon", "słuchawki", "hörlurar", "cuffie", "fones de ouvido"),
    "移动电源": ("powerbank", "batería externa", "batterie externe", "モバイルバッテリー", "bateria externa"),
    "扩展坞": ("扩展坞", "集线器", "usb-c hub", "usb hub", "hub usb-c", "usb-c-hub", "usb-cハブ"),
    "水壶": ("保温壶", "保温杯", "borraccia", "borracce", "trinkflasche", "trinkflaschen", "drinking bottle", "insulated bottle", "thermos", "botella térmica", "isolierflasche", "gourde isotherme", "水筒", "thermosfles", "garrafa térmica"),
    "露营灯": ("lantern", "campinglampe", "campinglaterne", "lanterne de camping", "ランタン", "lampa kempingowa", "campinglantaarn"),
    "睡袋": ("saco de dormir", "schlafsack", "sac de couchage", "寝袋", "slaapzak", "śpiwór", "sovsäck", "sacco a pelo"),
    "窗帘": ("窗帘", "curtain", "curtains", "cortina", "verdunkelungsvorhang", "rideau", "カーテン", "gordijn"),
    "收纳箱": ("收纳箱", "收纳盒", "storage box", "storage bin", "caja de almacenamiento", "aufbewahrungsbox", "boîte de rangement", "収納ボックス"),
    "咖啡杯": ("陶瓷杯", "taza", "becher", "tasse", "マグカップ", "mok", "kubek", "mugg", "tazza", "caneca"),
    "餐盒": ("餐盒", "便当盒", "饭盒", "food container", "lunch box", "lunchbox", "recipiente de vidrio", "frischhaltedose", "保存容器"),
    "手冲壶": ("手冲壶", "手冲咖啡壶", "gooseneck coffee pot"),
    "保鲜袋": ("保鲜袋", "food storage bags", "freezer bags", "gefrierbeutel", "保存袋"),
    "台灯": ("台灯", "desk lamp", "reading lamp", "lampe de bureau", "schreibtischlampe", "デスクライト", "bureaulamp", "lámpara de escritorio"),
    "笔记本支架": ("笔记本支架", "电脑支架", "laptop stand", "laptopständer", "laptop-ständer", "soporte para portátil", "laptopstandaard", "ノートパソコンスタンド"),
    "笔记本": ("纸质笔记本", "记事本", "notizbuch", "cahier", "cuaderno", "ノートブック", "quaderno"),
    "宠物包": ("宠物包", "宠物背带包", "宠物航空箱", "pet carrier", "transportín", "tiertransportbox", "ペットキャリー"),
    "宠物饮水机": ("宠物饮水机", "pet water fountain", "cat fountain", "trinkbrunnen", "給水器"),
    "毛巾": ("浴巾", "bath towel", "toalla", "handtuch", "serviette de bain", "タオル"),
    "分装瓶": ("分装瓶", "toiletry bottle", "travel bottle", "reiseflasche", "詰め替えボトル"),
    "吹风机": ("吹风机", "电吹风", "hair dryer", "hairdryer", "secador de pelo", "haartrockner", "reisehaartrockner", "sèche-cheveux", "ドライヤー", "föhn", "asciugacapelli"),
    "折叠凳": ("camp stool", "folding stool", "klapphocker", "campinghocker", "tabouret pliant", "折りたたみ椅子"),
}
_INFLECTIONS = {"背包": ("plecaka", "plecaki", "plecakiem", "plecaku")}
for _names_by_type in (_EXTRA_NAMES, CATALOG_NAMES, _INFLECTIONS):
    for _kind, _names in _names_by_type.items():
        _TYPE_ALIASES[_kind] = tuple(dict.fromkeys((*_TYPE_ALIASES.get(_kind, ()), *_names)))


# 仅对类型识别统一宽窄字符和连字符。标题、编号、报价和向量文本始终使用原值。
def _normalized(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = re.sub("[‐‑‒–—−]", "-", value)
    return " ".join(value.split())


_ALIASES = {_normalized(alias): kind for kind, aliases in _TYPE_ALIASES.items() for alias in aliases}
KNOWN_PRODUCT_TYPES = frozenset(_TYPE_ALIASES)


# 这些品名也常作用途宾语，只在单独指定时识别，避免把容器、设备误判为其内容物。
_STANDALONE_TYPES = frozenset({"显示器", "洗发水", "咖啡豆", "帐篷", "床单", "靠垫", "键盘"})


def normalize_product_type(value: object) -> str | None:
    """只规范化明确且已知的类型/别名；未知类型不被猜成最近的已知类型。"""
    if not isinstance(value, str):
        return None
    name = _normalized(value)
    return name if name in _STANDALONE_TYPES else _ALIASES.get(name)


def structured_product_type(value: object) -> str | None:
    """结构化字段接受标准名，确保规范化后可再次提交。裸词识别仍沿用保守别名表。"""
    if isinstance(value, str) and value.strip() in KNOWN_PRODUCT_TYPES:
        return value.strip()
    return normalize_product_type(value)


def product_type_aliases(kind: str) -> tuple[str, ...]:
    """只提供目录词表内的同类型名称，供检索规划使用。"""
    return _TYPE_ALIASES.get(kind, ())


# 同位置优先完整短语。将词边界放在整组外层，避免每个字符重复测试数百次。
_names = sorted(_ALIASES, key=len, reverse=True)
_cjk = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_native = "|".join(re.escape(a) for a in _names if _cjk.search(a))
_latin = "|".join(re.escape(a) for a in _names if not _cjk.search(a))
_PATTERN = re.compile(rf"(?:{_native})|(?<![a-z0-9À-ž])(?:{_latin})(?![a-z0-9À-ž])")

# 不能仅凭适配对象把单卖的附件认成主商品。
_ACCESSORY = re.compile(
    r"(?:背包|双肩包|登山包).*?(?:挂件|挂饰|配件|防雨罩|雨罩|保护罩|肩带|背带)|(?:背包|双肩包)扣"
    r"|(?:颈枕|枕头).*?(?:替换套|枕套)|(?:颈枕|枕头)套"
    r"|保护套|保护壳|替换件|替换装|备用零件|专用配件|滤芯|灯罩|灯泡|耳罩|耳垫|鼠标垫|替换刀头"
    r"|杯套(?!装)|杯盖|瓶盖|背包扣|充电盒|充电仓|耳机盒|水壶套|收纳箱盖|鼠标脚贴"
    r"|充电器收纳盒|吹风机收纳架|适用(?:于)?.{0,24}(?:套|架|盒|袋|罩)"
    r"|\b(?:accessor(?:y|ies)|replacement|spare parts?|filters?|screws?|earpads?|adapters? for|sleeves?)\b"
    r"|\b(?:case|cover|holder|pouch)s? for\b|\b(?:backpacks?|pillow|headphones?|earbuds|earphones|charger|laptop|tablet|power bank)\b.{0,25}\b(?:covers?|cases?|straps?|skins?)\b"
    r"|\b(?:mug|cup|bottle|kettle|earbud|headphone|laptop stand|pet fountain) (?:lid|cap|cover|case|filter)s?\b"
    r"|\b(?:hair ?dryer|blow dryer) (?:diffuser|holder|attachment)|\bmouse pad\b"
    r"|\b(?:housse pour|funda para|hülle für|etui na|fodral till|custodia per|capa para)\b|専用ケース"
)


def _main_item(text: str) -> str:
    text = re.sub(r"\b(?:with|without) (?:a |an )?(?:rain )?(?:case|cover)\b", " ", text)
    # 在明确连接动作中，USB 外设是连接对象；单独购买外设仍走配件检查。
    if re.search(r"\bhdmi\b", text):
        text = re.sub(r"(\b(?:connect|plug in|attach)\b[^.!?;]{0,64}?\busb(?:-c)?) accessories\b(?!\s+for\b)",
                      r"\1 devices", text)
    text = re.sub(r"\b(?:with|including|and) accessories included\b|\bwith included accessories\b", " ", text)
    return re.sub(r"(?:不要|不带|无|不含|附带|自带|配有|含|配|带)(?:防雨罩|收纳盒|保护套|保护壳)", " ", text)


def is_accessory(title: str) -> bool:
    return bool(_ACCESSORY.search(_main_item(_normalized(title))))


def infer_product_type(title: str, category: str = "") -> str | None:
    """只使用标题或细分类目，不从用途、描述、同款商品或查询条件补造事实。"""
    text = _main_item(_normalized(title))
    if _ACCESSORY.search(text):
        return None
    matches = {_ALIASES[m.group()] for m in _PATTERN.finditer(text)}
    if "旅行套装" in matches and matches <= {"旅行套装", "收纳袋", "颈枕", "眼罩"}:
        return "旅行套装"
    if "睡袋内胆" in matches:
        matches.discard("睡袋")
    # notebook / notes 等可能指笔记本电脑或软件，必须另有纸张页数语境。
    if (re.search(r"\b(?:notebook|carnet|notes)\b|ノート(?!パソコン)", text)
            and re.search(r"\b(?:pages|strony)\b|ページ数", text)
            and not re.search(r"\b(?:laptop|computer|ssd|ram)\b", text)):
        matches.add("笔记本")
    if matches:
        return next(iter(matches)) if len(matches) == 1 else None
    return normalize_product_type(category)


@dataclass(frozen=True)
class QueryIntent:
    positive: str
    kind: str | None
    excluded: frozenset[str]
    contextual: bool = False
    accessory: bool = False

    @property
    def named_kind(self) -> str | None:
        """场景联想只能参与软排序，不能约束规划器或纠正显式类型。"""
        return None if self.contextual else self.kind

    @property
    def lexical_query(self) -> str:
        # 仅扩展对噪声的明确诉求，不把静音性能写进商品证据或强制推断设备类型。
        if re.search(r"(?:不想|不要|避免|不能|不希望).{0,14}(?:吵|打扰|噪声|噪音)|低噪|无声按键", self.positive):
            return self.positive + " 静音"
        return self.positive


# 只处理紧跟否定词的明确品名。“不用充电的灯”不等于排除灯。
_NEGATION = re.compile(
    r"(?:不要|不用|不想要|不需要|排除|不考虑|不买|不选|不是|不含|"
    r"\b(?:not|without|exclude|no|kein|keine|sans|sin|senza|sem)(?:\s+(?:a|an|the|any|un|une))?\s+)\s*$"
)

# 在同一短句内同时看到物品和用途词才能做联想。组合规则只参与召回和排序。
_PAIRS = {
    "耳机": (r"\bcasque\b", r"\b(?:écouter|écoute|musique|stéréo|audio|bluetooth)\b"),
    "餐具": (r"筷子?|刀叉|叉子|勺子|汤匙", r"叉子|勺子|汤匙|筷子?|便携餐具"),
    "登山杖": (r"徒步|登山|爬山|上下坡|下山", r"借力|支撑|撑着|膝盖|助行"),
    "分装瓶": (r"洗发水|护发素|洗护液|沐浴露|乳液|\b(?:shampoo|conditioner|schampo|balsam|duschgel|champú|gel douche)\b",
              r"分装|分成小|分小|装进小瓶|\b(?:bottles?|flask(?:a|or)|reseflaskor|fläschchen|botellitas|flacons?)\b"),
    "折叠凳": (r"\b(?:folding|foldable|faltbar\w*|klappbar\w*|pliable|plegable)\b",
              r"\b(?:seat|sitzgelegenheit|hocker|taburete|tabouret)\b"),
    "台灯": (r"书桌|写字台|\b(?:bureau|desk|schreibtisch|escritorio|scrivania)\b",
            r"照明|阅读灯|\b(?:lamp|light|verlichting|leuchte|licht|luz|lampada)\b"),
    "收纳袋": (r"衣物|衣服|行李", r"压缩|压小|真空收纳"),
    "笔记本支架": (
        r"笔记本电脑|笔电|电脑|ノートパソコン|\b(?:laptops?|laptopa|port[aá]til|ordinateur portable|portatile|datorn?)\b",
        r"支架|架高|增高架|スタンド|高くする台|\b(?:stand|riser|elevate|raise|support|soporte|ständer|standaard|podstawka|ställ|supporto|suporte)\b",
    ),
    "宠物包": (
        r"猫|狗|宠物|ペット|\b(?:pets?|kitten|puppy|cat|dog|mascota|katze|hund|gatos?|cachorro|perro|chien|chat|gatto|cane|animal|huisdier|zwierzęcia|husdjur|animale|animais)\b",
        r"外出包|背袋|提包|出行.{0,4}包|バッグ|\b(?:bag|carrier|bolsa|(?:reise|trage|transport)?tasche|sac|tas|torba|väska|borsa|mala)\b",
    ),
    "咖啡杯": (r"咖啡|コーヒー|\b(?:coffee|kaffee|café|caffe|caffè)\b", r"杯|カップ|\b(?:cup|cups|mugs?)\b"),
    "洁面巾": (r"洗脸|洁面|纯棉", r"棉柔|擦脸(?:用品|纸|用的)|一次性.{0,4}巾"),
    "窗帘": (r"\b(?:blackout|darken|oscurare)\b", r"\b(?:curtains?|drapes?|tende)\b"),
}
# 同一语境内同时出现物品和目的。每条独立配对，避免跨用途拼接线索。
_USE_CASES = (
    ("咖啡杯", r"\b(?:coffee|kaffee|café|caffè|koffie)\b|咖啡", r"\b(?:hot|warm|heet|hete|brûlant\w*|chaud\w*|caliente|quente|caldo)\b|保温"),
    ("睡袋", r"\b(?:sleep\w*|schlaf\w*|dorm\w*|sov[ae])\b|睡觉|保暖", r"\b(?:tents?|tente|tält\w*|zelt\w*|einrollen|barraca|tenda|camping|tienda)\b|帐篷"),
    ("晾衣架", r"\b(?:laundry|clothes|wäsche|tvätten|colada|linge|roupa|wasgoed)\b|洗濯物|衣物",
               r"\b(?:hang\w*|dry\w*|häng\w*|trockn\w*|secar|séch\w*|étendre|drogen)\b|干す|干し|晾晒"),
    ("窗帘", r"\b(?:light|sun\w*|licht|luz|soleil|słońce|dagsljus|pokój|bedroom)\b|阳光|卧室",
             r"\b(?:block\w*|dark\w*|verdunk\w*|zaciem\w*|slippa|bloquear|occult\w*)\b|遮光|暗下来|挡住"),
    ("水壶", r"\b(?:water|wasser|wod[ęay]|acqua|agua|água|eau)\b|饮水",
             r"\b(?:hiking|hike|wander\w*|escursion\w*|senderismo|wędr\w*|randonn\w*|trilha\w*)\b|徒步"),
    ("鼠标", r"\b(?:ratón|mysz(?:y|kę|ki|ka|ą)?|mouse|maus|mauszeiger|curseur|cursor|puntero|souris)\b",
             r"\b(?:wireless|bez kabla|bezprzewodow\w*|inalámbric\w*|kabellos\w*|sans fil|click\w*|déplacer|move|bewegen|pc|computer|ordenador)\b"),
    ("吹风机", r"\b(?:hair|haare?|haar|håret|capelli|cabelos?|cheveux|pelo)\b|头发|髪",
               r"\b(?:dry\w*|trockn\w*|torka|asciug\w*|secar\w*|séch\w*|drogen)\b|吹干|乾か"),
    ("移动电源", r"\b(?:phone|smartphone|mobile|handy|móvil|téléphone)\b|手机|スマホ",
                 r"\b(?:no|without|away from|sin|sans|ohne)\s+(?:an? |any )?(?:power |wall )?(?:outlets?|sockets?|enchufes?|prise|steckdose)\b|没电|找不到插座|充電が切れ"),
    ("水壶", r"\b(?:butelk\w*|bouteille|bottle|fles|botella|garrafa)\b", r"\b(?:water|wod[ęay]|eau|agua|água)\b"),
    ("扩展坞", r"\bhdmi\b", r"\busb(?:-c)?\b"),
)
_LINKS = {k: (re.compile(a), re.compile(b)) for k, (a, b) in _PAIRS.items()}

def _fold_accents(value: str) -> str:
    """只用于用途匹配，保留原查询、商品名、品牌与型号。"""
    return "".join(c for c in unicodedata.normalize("NFD", value) if not unicodedata.combining(c))


_RULES = [(k, a, b, False) for k, (a, b) in _LINKS.items()]
_RULES.extend((k, re.compile(_fold_accents(a)), re.compile(_fold_accents(b)), True)
              for k, a, b in _USE_CASES)


# 只有明确的装入/携带关系才把末尾容器作为用途；不改动原始查询和硬约束。
_CONTAINER = re.compile(
    r"(?:\b(?:do (?:plecaka|walizki)|(?:nello|nel mio) zaino|(?:in|into) (?:my |a |the )?(?:backpack|suitcase)"
    r"|dans (?:mon |le |un )?sac à dos|(?:en|dentro de) (?:la |mi )?mochila|im rucksack)"
    r"|(?:装进|放进|放入|塞进)(?:我的)?(?:背包|行李箱))\s*[.!?。！？]?$"
)


def _usage_kind(text):
    hints = set()
    for clause in re.split(r"[.。!?！？;；\n]", text):
        folded = _fold_accents(clause)
        for kind, left, right, fold in _RULES:
            segment = folded if fold else clause
            a, b = left.search(segment), right.search(segment)
            if a and b and a.start() == b.start():
                b = right.search(segment, a.end())
            if a and b and abs(a.start() - b.start()) <= 48:
                if any(_NEGATION.search(segment, 0, m.start()) for m in (a, b)):
                    continue
                hints.add(kind)
    return next(iter(hints)) if len(hints) == 1 else None


def allows_profile_match(text: str) -> bool:
    """明确品名、多品类、否定、型号或配件不由统计线索二次解释。"""
    text = _normalized(text)
    return (0 < len(text) <= 512 and not _PATTERN.search(text) and not is_accessory(text)
            and not re.search(r"\d|不要|不是|不需要|排除|不买|或者|还是|\b(?:not|no|without|except|exclude|or|kein\w*|sans|sin|senza|sem)\b", text))


def query_intent(query: str) -> QueryIntent:
    # 标题比较可忽略随附物，词法检索仍保留“配防雨罩”等原始规格词。
    text = _normalized(query)
    blocked = set()
    parts, offset = [], 0
    for match in _PATTERN.finditer(text):
        prefix = _NEGATION.search(text, max(offset, match.start() - 40), match.start())
        if prefix and not text[match.end():].startswith(("套", "罩", "配件", "保护", "滤芯", "防雨罩", "雨罩", "盒")):
            blocked.add(_ALIASES[match.group()])
            parts.append(text[offset:prefix.start()])
            offset = match.end()
    positive = " ".join([*parts, text[offset:]]).strip()
    excluded = frozenset(blocked)
    if is_accessory(positive):
        return QueryIntent(positive, None, excluded, accessory=True)
    container = _CONTAINER.search(positive)
    if container:
        head = positive[:container.start()].strip()
        kind = infer_product_type(head)
        if not kind and not _PATTERN.search(_main_item(head)):
            kind = _usage_kind(head)
        # 容器本身不足以确定买家在找什么。保留其他品类作为候选，不把推断当硬条件。
        if kind not in {"背包", "行李箱"}:
            return QueryIntent(positive, kind if kind not in excluded else None, excluded,
                               contextual=bool(kind and kind not in excluded))
    direct = infer_product_type(positive)
    if not direct:
        standalone = re.sub(r"^(?:请|帮我)?(?:推荐|想买|购买|买|搜索|找)?(?:一下|一个|一台|一件|一瓶|一款)?", "", positive).strip(" 。！?")
        if standalone in _STANDALONE_TYPES:
            direct = standalone
    # 电脑可能只是支架、背包或外设的适用对象。先识别使用场景，再判断是否在找整机。
    if not direct and re.search(r"笔记本电脑|笔电|ノートパソコン|\blaptops?\b|ordinateur portable", positive):
        usage = _usage_kind(positive)
        if usage and usage not in excluded:
            return QueryIntent(positive, usage, excluded, contextual=True)
        if (not _PATTERN.search(positive) and not re.search(
                r"适配|适用|支架|架高|垫高|配件|贴膜|电脑包|电源线|电池|维修|屏幕|显示屏|充电|不要|不买|不需要|排除|"
                r"\b(?:for|stand|case|bag|adapter|battery|charger|screen|without|not)\b", positive)):
            return QueryIntent(positive, "笔记本电脑", excluded)
    # 收纳容器可能只是使用场景或随附物。只有语义明确时才修正软排序方向。
    companion = (direct == "收纳箱" and re.search(r"(?:还要|赠送|附送|配套|搭配|另带|带个)收纳盒", positive))
    luggage = direct == "行李箱" and re.search(r"衣服|衣物", positive)
    if direct and not (companion or luggage):
        return QueryIntent(positive, direct if direct not in excluded else None, excluded)
    # 多种明确商品、组合或比较不能被弱线索强制解释成单一类型。
    if not direct and _PATTERN.search(_main_item(positive)):
        return QueryIntent(positive, None, excluded)
    kind = _usage_kind(positive)
    if direct and not ((companion and kind == "餐具") or (luggage and kind == "收纳袋")):
        return QueryIntent(positive, direct, excluded)
    return QueryIntent(positive, kind if kind not in excluded else None, excluded, contextual=bool(kind))
