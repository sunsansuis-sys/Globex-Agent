"""管理端独立凭证。买家演示环境也不信任 URL 中的账号或角色。"""
import os
from fastapi import HTTPException, Request
from app.infrastructure.identity import IdentityPolicy, IdentityError
from app.presentation.identity import identity_policy, require_metrics_reader, _token


async def require_admin(request: Request) -> str:
    if identity_policy(request).mode == "hmac":
        return await require_metrics_reader(request)
    if (identity_policy(request).mode == "demo" and os.getenv("DEV_LOCAL_ADMIN") == "1"
            and request.client and request.client.host in {"127.0.0.1", "::1"}
            and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
            and not any(k in request.headers for k in ("forwarded", "x-forwarded-for", "x-real-ip"))):
        return "ops-admin"
    secret = os.getenv("GLOBEX_ADMIN_SECRET", "")
    if len(secret.encode()) < 32:
        raise HTTPException(403, "尚未启用管理登录")
    policy = IdentityPolicy("hmac", secret, audience="globex-admin")
    try:
        actor = policy.verify(_token(request))
    except IdentityError as exc:
        raise HTTPException(401, "请使用有效的管理凭证登录") from exc
    if actor not in {x.strip() for x in os.getenv("GLOBEX_ADMIN_READERS", "").split(",")}:
        raise HTTPException(403, "当前账号没有管理权限")
    return actor
