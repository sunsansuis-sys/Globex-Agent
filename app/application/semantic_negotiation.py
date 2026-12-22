"""本地多语言意图分类。模型只提议动作，不生成商品、报价或授权。"""
import asyncio
import re

import numpy as np

from app.application.dialog_negotiation import combine

# 同一动作的不同表述共同参与排序，负例作为独立竞争类。
EXAMPLES = {
    "cheaper": ("价格超出了我的承受范围，想省点钱", "有更实惠的替代品吗", "This is too expensive for me", "Find a cheaper option"),
    "brand": ("换一家厂商的产品", "不喜欢这个牌子，看看其他品牌", "Show me a different brand", "I want a different maker"),
    "batch": ("这批都不合适，给我另一组", "都没看中，再来一批", "None of these suit me", "Replace the current selection"),
    "history": ("所有看过的都排除掉", "别重复之前展示过的商品", "Don't repeat any previous recommendations", "Show only items never shown before"),
    "fixed": ("预算已经到顶了，不能再加钱", "预算上限不变", "My budget is firm", "I cannot spend more than my limit"),
    "capacity": ("颜色无所谓，容量得保持不变", "可以换颜色但大小容量必须相同", "Any color is fine but keep the same capacity", "Change the colour without changing the volume"),
    "reject": ("这个不适合我，跳过它", "这一件我不喜欢", "I don't like this product", "Skip this particular item"),
    "other": ("价格合适，不用换", "就要这个品牌", "How much is this?", "I am happy with my choice"),
}

# 每个动作使用等量的多语种原型。启动时只编码静态示例。
_MORE = {
    "cheaper": (
        "有低价一些的选择吗", "这个价钱超支了",
        "It is beyond my means", "Can we bring the price down?",
        "Es demasiado caro para mí", "Quiero una alternativa más barata",
        "私には高すぎます", "もう少し値段を下げたい",
    ),
    "brand": (
        "给我推荐不同牌子的产品", "品牌不合适，看看别的",
        "Switch to another label", "A different manufacturer please",
        "Me gustaría cambiar de fabricante", "Muéstrame productos de otra marca",
        "ブランドを変更したい", "別のメーカーはありますか",
    ),
    "batch": (
        "这一组都不是我想要的", "整页换掉，再给几个选择",
        "Let's see a new range of alternatives", "I'd like a completely different set of products",
        "Quiero un nuevo grupo de opciones", "No me gusta nada de esta lista",
        "全部ほかの候補に変えてください", "どれも気に入らない",
    ),
    "history": (
        "以前推荐的别重复了", "我只看没见过的商品",
        "Exclude products from earlier searches", "No repeats from our past conversation",
        "No repitas las recomendaciones pasadas", "Solo opciones que no haya visto antes",
        "過去のおすすめは繰り返さないで", "まだ見ていない商品だけ見せて",
    ),
    "fixed": (
        "已经是最高预算了", "我的出价最多就是这个数",
        "That's the most I can pay", "Please respect my spending cap",
        "No subiré mi límite de gasto", "Mi presupuesto es fijo",
        "この金額が上限です", "これ以上予算を上げたくない",
    ),
    "capacity": (
        "容量不动，颜色可以随意", "色彩可以调整，容积照旧",
        "I'm flexible on the color but not the capacity", "The volume must stay the same even if the shade changes",
        "Otro color está bien con el mismo volumen", "Mantén la capacidad y cambia el color",
        "色を変えても容量は変えないで", "容量が同じなら色は自由です",
    ),
    "reject": (
        "只换掉这一款", "这一个不符合我的需要",
        "This one is not right for me", "Please remove just that item",
        "No me gusta este artículo", "Ese producto no me sirve",
        "この商品はやめておきます", "これだけは気に入らない",
    ),
    "other": (
        "我就喜欢这几款", "可以告诉我产品详情吗",
        "Don't change the brand", "The price is reasonable",
        "Me gusta este precio", "Prefiero conservar la misma marca",
        "今のブランドで大丈夫です", "このままでいいです",
    ),
    "minimum": (
        "容量至少和原来一样", "不能比原款装得少",
        "容量只可增加不能减小", "容积不要更小",
        "Keep at least the original capacity", "No reduction in volume",
        "It must hold as much as the original or more", "I won't accept a smaller capacity",
        "Que no disminuya la capacidad", "Como mínimo el mismo volumen",
        "容量を減らさないで", "少なくとも元の容量が必要です",
    ),
}
EXAMPLES = {key: EXAMPLES.get(key, ()) + extra for key, extra in _MORE.items()}

LABELS = {
    "cheaper": "寻找价格更低的商品", "brand": "排除原品牌，查找其他品牌",
    "batch": "排除当前整批商品", "history": "排除本次选购中已推荐的商品",
    "fixed": "保留预算，不再建议涨价", "capacity": "允许更换颜色，保留容量",
    "minimum": "容量不小于参照商品",
    "reject": "排除指定商品和已核实的同款",
}

def action_label(code):
    if not isinstance(code, str):
        return None
    parts = code.split("+")
    if combine(parts) == code and all(key in LABELS for key in parts):
        return "，并".join(LABELS[key] for key in parts)


# 明确的操作、交易、数值和否定冲突不交给相似度决定。
_BLOCK = re.compile(
    r"\d|第[一二三四五六七八九十]|订单|支付|下单|购买|取消|退款|收货|地址|送到|偏好|确认|清除|重新开始|"
    r"不要换|不想换|不需要换|并不|不是|不用换|没有太贵|不太贵|不要更便宜|或者|如果|假如|"
    r"\b(?:order|buy|pay|cancel|purchase|checkout|refund|ignore|instead of|or|if|unchanged)\b|"
    r"\b(?:do not|don't|never)\s+(?:switch|change|replace|exclude|lower|want|need)\b|"
    r"\b(?:no cambies|no quiero cambiar|keep the same brand)\b|変えないでください|不必换",
    re.I,
)


def eligible(text):
    return isinstance(text, str) and 3 <= len(text.strip()) <= 180 and not _BLOCK.search(text)


def normalized(values, count):
    matrix = np.asarray(values, dtype=np.float64)
    if matrix.ndim != 2 or matrix.shape[0] != count or not np.isfinite(matrix).all():
        raise ValueError("意图向量格式无效")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms < 1e-9):
        raise ValueError("意图向量不可用")
    return matrix / norms


class SemanticNegotiation:
    def __init__(self, client, matrix):
        self.client = client
        self.matrix = matrix
        self.active = set()

    @classmethod
    async def build(cls, client):
        examples = [phrase for group in EXAMPLES.values() for phrase in group]
        vectors = []
        for start in range(0, len(examples), 32):
            batch = examples[start:start+32]
            vectors.append(normalized(await client.embed_batch(batch), len(batch)))
        return cls(client, np.vstack(vectors))

    def scores(self, vector):
        scores = self.matrix @ normalized([vector], 1)[0]
        # 同时考虑最相近的表达及同类其他示例的支持，避免单个偶然近邻决定结果。
        best = np.sort(scores.reshape(len(EXAMPLES), -1), axis=1)[:, -3:]
        confidence = best @ np.array([0.15, 0.20, 0.65])
        return sorted(zip(confidence.tolist(), EXAMPLES), reverse=True)

    @staticmethod
    def decide(scores):
        (score, label), (second, _) = scores[:2]
        if label in LABELS and score >= 0.68 and score - second >= 0.022:
            return label
        return None

    async def _infer(self, text):
        clauses = [part.strip() for part in re.split(
            r"[;；]|\s+(?:and|y)\s+|[,，、](?=.{4,})", text, flags=re.I) if part.strip()]
        # 颜色与容量经常用一对转折分句共同表达，单独一半不能用于放宽规格。
        if (len(clauses) == 2 and re.search("颜色|配色|colou?r|shade|色", clauses[0], re.I)
                and re.search("容量|容积|能装|capacity|volume|capacidad", clauses[1], re.I)):
            clauses = [text]
        if len(clauses) == 1:
            return self.decide(self.scores(await self.client.embed(text)))
        if not 2 <= len(clauses) <= 4:
            return None
        vectors = await self.client.embed_batch(clauses)
        if len(vectors) != len(clauses):
            return None
        return combine([self.decide(self.scores(v)) for v in vectors])

    async def suggest(self, text):
        if not eligible(text) or self.active:
            return None
        # 本地模型和商品检索共享串行管道，协商超时不取消已发出的读取。
        job = asyncio.create_task(self._infer(text))
        self.active.add(job)

        def finish(done):
            self.active.discard(done)
            if not done.cancelled():
                done.exception()

        job.add_done_callback(finish)
        try:
            return await asyncio.wait_for(asyncio.shield(job), 1.5)
        except Exception:
            return None
