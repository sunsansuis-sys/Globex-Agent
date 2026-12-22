"""默认拒绝未经审核的入口，不解析请求体，不启动流式响应。"""
from starlette.responses import JSONResponse


class PilotBoundary:
    allowed = frozenset({
        ("GET", "/commerce/product-media"), ("GET", "/livez"), ("GET", "/readyz"), ("GET", "/commerce/access"),
        ("POST", "/commerce/catalog/visual-search"),
        ("POST", "/commerce/confirmations/quote"),
    })

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in {"http", "websocket"} and getattr(scope["app"].state, "pilot_read_only", False):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            if (scope["method"], scope["path"]) not in self.allowed:
                await JSONResponse({"detail": "只读试点仅开放商品检索与核价"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
