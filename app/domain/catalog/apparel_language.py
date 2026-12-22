"""仅规范目录检索用的短品类词。未知限定、否定、复合需求保持原样。"""
import re
import unicodedata

_NAMES = {
    "连帽卫衣": "連帽衛衣|連帽衫|hoodie|hooded sweatshirt|パーカー|フーディー|후드티|후드 티셔츠|sudadera con capucha|sweat à capuche|kapuzenpullover",
    "羽绒服": "羽絨服|down jacket|ダウンジャケット|패딩 재킷|chaqueta de plumas|doudoune|daunenjacke",
    "羊毛衫": "羊毛衫|羊毛毛衣|wool sweater|ウールセーター|울 스웨터|jersey de lana|suéter de lana|pull en laine|wollpullover",
    "羊绒衫": "羊絨衫|cashmere sweater|カシミヤセーター|캐시미어 스웨터|jersey de cachemira|pull en cachemire|kaschmirpullover",
    "针织衫": "針織衫|knit sweater|ニットセーター|니트 스웨터|jersey de punto|pull en maille|strickpullover",
    "风衣": "風衣|trench coat|トレンチコート|트렌치코트|gabardina|trench-coat|trenchcoat",
    "西装": "西裝|business suit|スーツ|정장|traje|costume de ville|anzug",
    "衬衫": "襯衫|dress shirt|シャツ|셔츠|camisa|chemise|hemd",
    "T恤": "T恤|T-shirt|Tシャツ|티셔츠|camiseta|tee-shirt",
    "阔腿裤": "闊腿褲|wide leg pants|ワイドパンツ|와이드 팬츠|pantalones anchos|pantalon large|weite hose",
    "牛仔裤": "牛仔褲|jeans|ジーンズ|청바지|vaqueros|pantalones vaqueros|jean",
    "连衣裙": "連衣裙|dress|ワンピース|원피스|vestido|robe|kleid",
    "半身裙": "半身裙|skirt|スカート|치마|falda|jupe|damenrock",
    "运动鞋": "運動鞋|running shoes|ランニングシューズ|운동화|zapatillas deportivas|chaussures de sport|sportschuhe",
}
_COLORS = {
    "灰色":"灰色|gray|grey|グレー|회색|gris|grise|grau|grauer|graues|graue",
    "黑色":"黑色|black|ブラック|黒|검정|negro|negra|noir|noire|schwarz",
    "白色":"白色|white|ホワイト|白|흰색|blanco|blanca|blanc|blanche|weiß",
    "蓝色":"藍色|blue|ブルー|青|파란색|azul|bleu|bleue|blau",
    "红色":"紅色|red|レッド|赤|빨간색|rojo|roja|rouge|rot",
}


def _index(groups):
    return {name.casefold():kind for kind, aliases in groups.items() for name in [kind,*aliases.split("|")]}


_NAMES_BY_TERM = _index(_NAMES)
_COLORS_BY_TERM = _index(_COLORS)
_COLOR = re.compile(r"(?<![a-z])(?:"+"|".join(map(re.escape,_COLORS_BY_TERM))+r")(?![a-z])")
_SIZE = re.compile(r"(?<![a-z])(?:(?:size|talla|taille|größe|grösse|サイズ|사이즈)\s*)?(xxs|xs|s|m|l|xl|xxl)(?:\s*(?:碼|码|サイズ|사이즈))?(?![a-z])")


def apparel_query(query: str) -> str:
    """只转换一个完整品类加可选颜色和尺码，不把属性、品牌或多品类查询截短。"""
    if len(query) > 100 or not re.search(r"[a-zA-Zぁ-ヿ가-힣]|[衛絨織襯闊褲連風裝運]",query):
        return query
    value = unicodedata.normalize("NFKC", query).casefold()
    colors = _COLOR.findall(value)
    sizes = _SIZE.findall(value)
    if len(colors) > 1 or len(sizes) > 1:
        return query
    name = " ".join(_SIZE.sub(" ", _COLOR.sub(" ", value)).split())
    if colors and value.startswith(colors[0]+"の"):
        name = name.removeprefix("の").strip()
    kind = _NAMES_BY_TERM.get(name)
    if not kind or name == kind.casefold():
        return query
    return " ".join([kind,*(_COLORS_BY_TERM[c] for c in colors),*(s.upper() for s in sizes)])
