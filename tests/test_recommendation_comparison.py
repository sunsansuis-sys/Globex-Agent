"""用同一组商品验证从 F2 卡片到 F3 重查的条件、证据与决策边界。"""
import pytest

from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.application.usecases.comparison import Candidate, Comparison, decide
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.catalog.ports.read_supply import SupplyVerify
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.presentation.comparison import _load
from tests.test_recommendation_evidence import item


@pytest.mark.parametrize("count", [2, 3])
async def test_card_to_comparison(monkeypatch, count):
    monkeypatch.setenv("GLOBEX_RECOMMENDATION_EVIDENCE", "1")
    products = [item(i, 100 + i * 20) for i in range(1, count + 1)]
    for index, product in enumerate(products):
        product.brand = "Brand" + str(index)
    repo = InMemoryProductRepository(products)
    spec = ProductSearchSpec("长袖黑色 M 码衬衫", ship_to="CN", price_scope="landed",
                             price_max_major=500, quantity=2)
    result = await CatalogSearchUseCase(repo).execute(spec)
    assert len(result["hits"]) == count
    items = []
    for card in result["hits"]:
        quote = card["pricing"]
        assert card["recommendation"]["offer_id"] == quote["quote_id"]
        items.append(Candidate(product_id=card["product_id"], sku_id=quote["sku_id"]))
    params = dict(quantity=2, ship_to="CN", currency="CNY")
    request = Comparison(items=items, same_model=False, preferences=[products[-1].brand],
                         budget_minor=50000, size="M", color="黑色", **params)
    loaded = [await _load(repo, "off", SupplyVerify(**pair.model_dump(), **params)) for pair in items]
    cheap = decide(request, loaded)
    assert cheap["comparable"] and cheap["winner_ids"] == [products[0].product_id]
    assert all(row["total_minor"] == round(card["pricing"]["landed_total_major"] * 100)
               for row, card in zip(cheap["rows"], result["hits"], strict=True))
    match = decide(request.model_copy(update={"priority": "match"}), loaded)
    assert match["winner_ids"] == [products[-1].product_id]
    assert match["decision_id"] != cheap["decision_id"] and match["delta"][-1]["gains"]
    mismatch = decide(request.model_copy(update={"size": "L"}), loaded)
    assert not mismatch["comparable"] and not mismatch["winner_ids"]
    simulation = [await _load(repo, "simulation", SupplyVerify(**pair.model_dump(), **params)) for pair in items]
    assert not decide(request, simulation)["comparable"]

