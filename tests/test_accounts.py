import secrets
import sqlite3
import httpx
import pytest
from fastapi import FastAPI, Request
from app.infrastructure.accounts import Accounts
from app.infrastructure.identity import IdentityPolicy
from app.presentation.accounts import configure_accounts,router
from app.presentation.identity import require_buyer
from app.presentation.rsi import register_rsi_routes


@pytest.fixture
def site(tmp_path,monkeypatch):
    app=FastAPI()
    app.include_router(router)
    register_rsi_routes(app)
    app.state.identity_policy=IdentityPolicy("hmac",secrets.token_hex(32))
    app.state.session_owner_binding=True
    app.state.rsi_data_dir=tmp_path
    app.state.metrics_reader_buyers=("ops",)
    monkeypatch.setenv("RSI_REVIEWER_BUYERS","ops")
    Accounts(tmp_path/"accounts.db").create("admin","temporary-test",subject="ops",reset=True)
    configure_accounts(app)

    @app.get("/commerce/own")
    async def own(request:Request,buyer:str):
        return await require_buyer(request,buyer)
    return app


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://test/commerce/",
                             headers={"X-Globex-Client":"shop"})


async def test_buyer_registration_and_ownership(site):
    async with client(site) as c:
        form={"name":"ops","password":"testing-password"}
        for field in ("subject","admin","role","buyer_id"):
            r=await c.post("account/register",json={**form,field:"ops"})
            assert r.status_code==422 and form["password"] not in r.text
        r=await c.post("account/register",json=form)
        assert all(k in r.headers["set-cookie"].lower() for k in ["httponly","samesite=strict","secure"])
        buyer=r.json()["account"]
        assert buyer["buyer"]!="ops" and not buyer["admin"]
        c.headers["authorization"]="Bearer "+buyer["binding"]
        assert (await c.get("own?buyer="+buyer["buyer"])).status_code==200
        assert (await c.get("own?buyer=ops")).status_code==403
        assert (await c.get("rsi/access")).status_code==403
        assert (await c.get("rsi/traces")).status_code==403
        assert (await c.post("account/register",json=form)).status_code==409
        assert (await c.post("account/logout")).status_code==200
        assert (await c.get("own?buyer="+buyer["buyer"])).status_code==401


async def test_admin_reset_logout_and_expiry(site):
    async with client(site) as c, client(site) as old:
        form=dict(name="admin",password="temporary-test")
        r=await c.post("account/login",json=form)
        assert r.json()["account"]["reset"]
        c.headers["authorization"]="Bearer "+r.json()["account"]["binding"]
        old.cookies.update(c.cookies)
        old.headers.update(c.headers)
        assert (await c.get("rsi/access")).status_code==401
        r=await c.post("account/password",json={"current":form["password"],"password":"new-test-secret"})
        assert not r.json()["account"]["reset"]
        c.headers["authorization"]="Bearer "+r.json()["account"]["binding"]
        assert (await c.get("rsi/access")).json()["canReview"]
        assert (await old.get("rsi/access")).status_code==401
        assert (await old.post("account/login",json=form)).status_code==401
        old.headers.update(c.headers)
        assert (await old.get("rsi/access")).status_code==401
        old.cookies.update(c.cookies)
        assert (await old.get("rsi/access")).status_code==200
        await c.post("account/logout")
        assert (await old.get("rsi/access")).status_code==401
        assert (await old.get("account")).json()["account"] is None


async def test_account_expiration_and_configuration(site):
    site.state.session_owner_binding=False
    with pytest.raises(RuntimeError):
        configure_accounts(site)
    site.state.session_owner_binding=True
    configure_accounts(site)
    async with client(site) as c:
        r=await c.post("account/register",json=dict(name="alice",password="initial-password"))
        subject=r.json()["account"]["buyer"]
        c.headers["authorization"]="Bearer "+r.json()["account"]["binding"]
        assert (await c.get("own?buyer="+subject)).status_code==200
        with sqlite3.connect(site.state.accounts.path) as db:
            db.execute("UPDATE logins SET expires=0")
        assert (await c.get("own?buyer="+subject)).status_code==401
        assert (await c.get("account")).json()["account"] is None


async def test_login_boundary(site):
    async with client(site) as c:
        assert (await c.get("account",headers={"sec-fetch-site":"cross-site"})).status_code==403
        form=dict(name="unknown",password="not-a-password")
        assert (await c.post("account/login",json=form,headers={"sec-fetch-site":"same-site"})).status_code==403
        for _ in range(10):
            site.state.accounts.throttle("127.0.0.1","unknown")
        assert (await c.post("account/login",json=form)).status_code==429
    site.state.identity_policy=IdentityPolicy()
    with pytest.raises(RuntimeError):
        configure_accounts(site)
