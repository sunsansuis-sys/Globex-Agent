"""F4 版本条件到 F1 规格报价的联合回归，商品和供给均为合成。"""
import pytest

from app.application.requirement_edit import RequirementEdit
from app.application.shopping_task import bind_search, prepare_task
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.application.usecases.read_supply import read_quotes
from app.domain.catalog.money import Money
from app.domain.catalog.product import Product
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.catalog.sku import Sku
from app.domain.catalog.ports.read_supply import SupplyVerify
from app.infrastructure.supply.read_only import configured_supply


@pytest.mark.parametrize("language", ["zh", "en"])
async def test_edit_quote_undo(monkeypatch, language):
    monkeypatch.setenv("GLOBEX_REQUIREMENT_EDITOR", "1")
    product = Product("P3001", "服装", "示例", "连帽卫衣", "CN", "", ships_to=["CN", "JP"],
                      skus=[Sku("P3001-S1", "黑色/M", Money.of(10000, "CNY"), 2),
                            Sku("P3001-S2", "灰色/L", Money.of(15000, "CNY"), 4)])
    first = prepare_task({}, "黑色连帽卫衣 M 码，单价不超过300元，买两件，送到中国")
    edit = RequirementEdit(taskId=first["taskId"], revision=first["revision"], action="set",
                           changes={"size": "L", "color": "灰色", "quantity": 3, "ship_to": "JP"})
    changed = prepare_task({"shoppingTask": first}, "修改条件" if language == "zh" else "update", edit=edit)
    undo = prepare_task({"shoppingTask": changed}, "撤销" if language == "zh" else "undo")
    for task, expected in [(first, ("P3001-S1", "CN", 2, 20000)), (changed, ("P3001-S2", "JP", 3, 45000)),
                           (undo, ("P3001-S1", "CN", 2, 20000))]:
        args = dict(normalized_query="连帽卫衣", required_material_tags=[], excluded_material_tags=[],
                    quantity=1, ship_to="US", sku_spec="XS", product_id=None, sku_id=None)
        bind_search(task, args)
        spec = ProductSearchSpec(**args)
        [sku] = CatalogSearchUseCase(None)._eligible_skus(product, spec)
        request = SupplyVerify(product_id=product.product_id, sku_id=sku.sku_id, currency=spec.target_currency,
                               quantity=spec.quantity, ship_to=spec.ship_to)
        mapping, gateway = await configured_supply("simulation", product, request)
        [row] = await read_quotes(product, request, mapping, gateway)
        assert (row["sku_id"], row["ship_to"], row["quantity"], row["known_minor"]) == expected
        assert row["total_minor"] is None and row["verification"] == "unverified"

