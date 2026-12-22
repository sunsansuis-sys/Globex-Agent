"""同源网页统一登录。角色只读取服务端名单，不接受客户端提供的业务主体或权限。"""
import asyncio
import sqlite3
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.infrastructure.accounts import Accounts, InvalidLogin, Throttled, TTL, binding

COOKIE = "globex_session"
router = APIRouter(prefix="/commerce/account")


def configure_accounts(app):
    root = app.state.rsi_data_dir
    app.state.accounts = None
    if not root:
        return
    from pathlib import Path
    path = Path(root)/"accounts.db"
    if path.is_file():
        if getattr(app.state.identity_policy,"mode",None)!="hmac" or not app.state.session_owner_binding:
            raise RuntimeError("已有账号库，必须启用签名身份和会话归属保护")
        app.state.accounts = Accounts(path)


def reply(data):
    return JSONResponse(data,headers={"Cache-Control":"no-store"})


def check(request):
    if request.headers.get("x-globex-client") != "shop" or request.headers.get("sec-fetch-site","same-origin") != "same-origin":
        raise HTTPException(403,"请从本站登录")


def profile(request, token, row):
    if not row:
        return {"enabled":True,"account":None}
    preferences = {"locale": row["locale"], "currency": row["currency"], "shipTo": row["destination"]} if row.get("locale") else None
    return {"enabled":True,"account":{"name":row["name"],"buyer":row["subject"],"preferences":preferences,
            "admin":row["subject"] in request.app.state.metrics_reader_buyers,
            "reset":bool(row["reset"]),"expires":row["expires"],"binding":binding(token)}}


@router.get("")
async def session(request: Request):
    check(request)
    store = request.app.state.accounts
    if not store:
        return reply({"enabled":False})
    token = request.cookies.get(COOKIE,"")
    return reply(profile(request,token,await asyncio.to_thread(store.session,token)))


@router.post("/preferences")
async def save_preferences(request: Request):
    from app.application.localization import DESTINATIONS, LANGUAGES
    from app.domain.catalog.money import SUPPORTED_CURRENCIES
    check(request)
    store = request.app.state.accounts
    token = request.cookies.get(COOKIE,"")
    if not store or not token or request.headers.get("authorization") != "Bearer "+binding(token):
        raise HTTPException(401, "请重新登录")
    try:
        body = await request.json()
        if (not isinstance(body, dict) or set(body) != {"locale","currency","shipTo"}
                or not all(isinstance(x,str) for x in body.values())
                or body["locale"] not in LANGUAGES or body["currency"] not in SUPPORTED_CURRENCIES
                or body["shipTo"] not in DESTINATIONS | {""}):
            raise ValueError
        await asyncio.to_thread(store.save_storefront, token, body["locale"], body["currency"], body["shipTo"])
    except InvalidLogin:
        raise HTTPException(401, "请重新登录") from None
    except ValueError:
        raise HTTPException(422, "语言、币种或配送地区无效") from None
    return reply(profile(request,token,await asyncio.to_thread(store.session,token)))


@router.post("/{action}")
async def account_action(action: str, request: Request):
    check(request)
    store = request.app.state.accounts
    if not store or action not in {"login","register","password","logout"}:
        raise HTTPException(404,"账号服务未启用")
    previous = request.cookies.get(COOKIE,"")
    if action in {"password","logout"} and request.headers.get("authorization") != "Bearer "+binding(previous):
        raise HTTPException(401,"请重新登录")
    if action == "logout":
        await asyncio.to_thread(store.logout,previous)
        response = reply({"enabled":True,"account":None})
        response.delete_cookie(COOKIE,path="/commerce")
        return response
    try:
        body = await request.json()
        fields = {"current","password"} if action=="password" else {"name","password"}
        if not isinstance(body,dict) or set(body)!=fields or any(
                not isinstance(v,str) or not 1<=len(v)<=128 for v in body.values()):
            raise ValueError()
        if action=="password":
            row = await asyncio.to_thread(store.session,previous)
            if not row:
                raise InvalidLogin()
            name = row["name"]
        else:
            name = body["name"]
        await asyncio.to_thread(store.throttle,request.client.host if request.client else "local",name)
        if action=="password":
            token = await asyncio.to_thread(store.change,previous,body["current"],body["password"])
        else:
            if action=="register":
                await asyncio.to_thread(store.create,name,body["password"])
            token = await asyncio.to_thread(store.login,name,body["password"],previous)
    except Throttled:
        raise HTTPException(429,"操作过于频繁，请 5 分钟后再试") from None
    except InvalidLogin:
        raise HTTPException(401,"账号或密码不正确，或登录已过期") from None
    except sqlite3.IntegrityError:
        raise HTTPException(409,"该账号已被使用，请换一个账号") from None
    except ValueError:
        raise HTTPException(422,"请检查账号和密码格式，新密码不能与原密码相同") from None
    response = reply(profile(request,token,await asyncio.to_thread(store.session,token)))
    response.set_cookie(COOKIE,token,max_age=TTL,httponly=True,samesite="strict",
                        secure=request.url.scheme=="https",path="/commerce")
    return response
