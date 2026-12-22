import pytest

from app.application.localization import response_language
from app.application.shopping_task import prepare_task
from app.infrastructure.rsi_reviewer import sensitive
from tests.test_accounts import client, site


@pytest.mark.parametrize("text,expected", [
    ("请帮我买一件", "zh-CN"), ("請幫我買一件", "zh-TW"),
    ("Please show stock", "en"), ("在庫は？", "ja"), ("가격 확인", "ko"),
    ("Quiero comprar", "es"), ("Je cherche une veste", "fr"), ("Bitte zeige mir", "de"),
    ("请进一步核对「商品」", "de"), ("P820010-S1", "de"),
])
def test_response_language(text, expected):
    assert response_language(text, "de") == expected


def test_quote_defaults():
    defaults = {"ship_to":"CN", "target_currency":"USD"}
    task = prepare_task({}, "Check P820010-S1", quote_defaults=defaults)
    assert defaults.items() <= task["terms"].items()
    task = prepare_task({}, "Ship to Japan in EUR", quote_defaults=defaults)
    assert task["terms"] == {"ship_to":"JP","target_currency":"EUR"}
    task = prepare_task({}, "寄到美国，欧元报价", quote_defaults=defaults)
    assert task["terms"]["ship_to"] == "US"
    assert task["terms"]["target_currency"] == "EUR"
    assert prepare_task({}, "OK", resume=True, quote_defaults=defaults) is None


def test_private_inputs():
    for text in ("my address", "電話番号", "비밀번호", "mi dirección", "mon adresse", "Passwort", "密碼"):
        assert sensitive(text)


async def test_language_preferences(site):
    async with client(site) as c, client(site) as other:
        prefs = dict(locale="ja", currency="USD", shipTo="CN")
        url = "account/preferences"
        assert (await c.post(url, json=prefs)).status_code == 401
        form = dict(name="language",password="testing-password")
        user = (await c.post("account/register",json=form)).json()["account"]
        assert not user["preferences"]
        c.headers["authorization"] = "Bearer " + user["binding"]
        for patch in ({"locale":"xx"},{"currency":"bad"},{"shipTo":"invalid"},{"buyer":"ops"}):
            assert (await c.post(url,json={**prefs,**patch})).status_code == 422
        assert (await c.post(url,json=prefs)).json()["account"]["preferences"] == prefs
        assert (await other.post("account/register",json={**form,"name":"second"})).json()["account"]["preferences"] is None
        await c.post("account/logout")
        assert (await c.post("account/login",json=form)).json()["account"]["preferences"] == prefs


@pytest.mark.parametrize("query", [
    "灰色連帽衛衣 M碼", "gray hoodie size M", "グレーのパーカー Mサイズ",
    "회색 후드티 M", "sudadera con capucha gris talla M", "sudadera gris con capucha talla M",
    "sweat à capuche gris taille M", "grauer Hoodie Größe M",
])
def test_apparel_query_preserves_attributes(query):
    from app.domain.catalog.apparel_language import apparel_query
    assert apparel_query(query) == "连帽卫衣 灰色 M"


def test_apparel_query_avoids_guessing():
    from app.domain.catalog.apparel_language import apparel_query
    assert apparel_query("jersey de lana") == "羊毛衫"
    assert apparel_query("pull en cachemire") == "羊绒衫"
    for original in ("no hoodie", "hoodie red or blue", "XYZ gray hoodie", "P820010-S1",
                     "hoodie L XL", "gray hoodie for kids", "hoodie under 200", "黑色连帽卫衣 M码"):
        assert apparel_query(original) == original
