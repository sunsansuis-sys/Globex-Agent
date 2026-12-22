"""示意图只提供品类候选，禁止用于推断商品身份、材质、颜色或规格。"""
from app.domain.catalog.product import Product

# 两张 4×4 图集的顺序由 frontend/public/products/README.md 定义。
FAMILIES = dict(zip(
    ("backpack packing-cubes neck-pillow charger headphones power-bank usb-hub bottle "
     "lantern sleeping-bag curtain storage-box mug glass-container kettle food-bags "
     "desk-lamp laptop-stand notebook pet-carrier pet-fountain baby-towel toiletry-bottles "
     "hair-dryer camping-stool suitcase travel-set trekking-poles eye-mask earbuds passport-pouch luggage-scale").split(),
    ("背包 收纳袋 颈枕 充电器 耳机 移动电源 扩展坞 水壶 露营灯 睡袋 窗帘 收纳箱 咖啡杯 餐盒 手冲壶 保鲜袋 "
     "台灯 笔记本支架 笔记本 宠物包 宠物饮水机 毛巾 分装瓶 吹风机 折叠凳 行李箱 旅行套装 登山杖 眼罩 耳机 证件包 行李秤").split(),
    strict=True,
))
_BY_KIND = {kind: key for key, kind in FAMILIES.items() if key != "earbuds"}


def media_family(product: Product) -> str | None:
    kind = product.effective_product_type
    if kind == "耳机" and any(s in product.title.lower() for s in ("入耳", "耳塞", "earbuds")):
        return "earbuds"
    return _BY_KIND.get(kind)
