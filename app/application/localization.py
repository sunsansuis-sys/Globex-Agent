"""界面语言、回答语言与交易条件各自独立。只有受控枚举可以参与指令。"""
import re

LANGUAGES = {"zh-CN":"简体中文", "zh-TW":"繁體中文", "en":"English", "ja":"日本語",
             "ko":"한국어", "es":"español", "fr":"français", "de":"Deutsch"}
DESTINATIONS = {"CN","US","EU","SG","JP"}


def response_language(text, locale):
    fallback = locale if locale in LANGUAGES else "zh-CN"
    # 按钮和编号本身没有买家的语言信号。
    if text.startswith(("请进一步核对「", "仅继续核对", "买家已提交本轮", "沿用其他条件，改找", "采纳选购建议", "忽略选购建议")):
        return fallback
    if re.search(r"[ぁ-ヿ]", text):
        return "ja"
    if re.search(r"[가-힣]", text):
        return "ko"
    if re.search(r"[一-鿿]", text):
        if re.search("[這麽麼個幫買價貨幣請運費預顏選類]", text):
            return "zh-TW"
        return "zh-TW" if fallback == "zh-TW" else "zh-CN"
    words = re.findall(r"[^\W\d_]+", text.lower())
    for code, hints in (("de","bitte ich möchte suche preis kosten für einen zeige mir wie viel"),
                        ("es","quiero necesito busco precio cuánto por favor comprar recomiéndame una"),
                        ("fr","cherche veux voudrais prix combien pour une des avec acheter montre moi"),
                        ("en","show price buy how please need looking want find check stock shipping under")):
        if set(words).intersection(hints.split()):
            return code
    return fallback


def language_hint(text, locale):
    language = LANGUAGES[response_language(text, locale)]
    return (f"本轮界面语言为{LANGUAGES.get(locale,'简体中文')}，回答语言参考：{language}。"
            "以本轮买家实际使用的语言为准，明确要求的语言优先。按钮生成的中文核验指令或仅有编号时按界面语言回答。"
            "保持编号、规格、币种、数值和收货地区不变。检索本地目录时将检索关键词规范为对应中文品类，"
            "保留指定品牌与型号。查询或再次确认库存、价格时，本轮必须重新调用 product_search_tool，"
            "不得用历史报价代替本轮查询。没有本轮结果时明确告知未核实。不得从语言推定收货地或货币，不改变审批要求。")
