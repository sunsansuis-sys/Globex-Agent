"""评测故障保护。记录暂停事件，只允许前进到下一个场景，不重写历史样本。"""
import asyncio
from datetime import datetime, timezone
import json
from urllib.parse import urlsplit

import httpx

from app.infrastructure.model_transport import gateway_client_options


_TRANSPORT = frozenset({"APIConnectionError", "APITimeoutError", "ConnectTimeout", "ConnectError",
                        "ReadTimeout", "RemoteProtocolError", "RateLimitError", "InternalServerError",
                        "GatewayUnavailable"})
_AUTH = frozenset({"AuthenticationError", "PermissionDeniedError"})


async def probe_models(settings):
    """仅查询同网关模型目录，不提交买家内容，不发起额外推理或改变计费分母。"""
    base = settings.llm_base_url.rstrip("/")
    parsed = urlsplit(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        return "unsupported"
    client = gateway_client_options(base, settings.llm_direct_gateway_sha256).get("http_client")
    try:
        async with (client or httpx.AsyncClient(follow_redirects=False)) as session:
            response = await session.get(base + "/models", timeout=8,
                                         headers={"Authorization": "Bearer " + settings.llm_api_key})
            if response.status_code in {401, 403}:
                return "unauthorized"
            if response.status_code != 200:
                return "unavailable"
            data = response.json()
            models = data.get("data") if isinstance(data, dict) else None
            if isinstance(models, list) and any(isinstance(row, dict) and row.get("id") == settings.llm_model
                                                for row in models):
                return "listed"
            return "model_unknown"
    except (httpx.HTTPError, ValueError, OSError):
        return "unavailable"


class OutageGuard:
    def __init__(self, folder, settings, *, probe=probe_models, sleep=asyncio.sleep):
        self.path = folder / "gateway_events.jsonl"
        self.settings, self.probe, self.sleep = settings, probe, sleep
        self.consecutive = 0
        self.probes = 0

    def record(self, state, **counts):
        event = {"time": datetime.now(timezone.utc).isoformat(), "state": state,
                 "consecutive": self.consecutive, **counts}
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(event) + "\n")

    def after(self, row):
        reason = row.get("error")
        if reason in _AUTH:
            self.record("authentication_failed")
            return "authentication_failed"
        if reason not in _TRANSPORT:
            self.consecutive = self.probes = 0
            return None
        self.consecutive += 1
        return "pause" if self.consecutive >= 3 else None

    async def wait_for_gateway(self):
        # 目录健康不等价于推理成功。下一个正式场景仍失败时，沿用剩余探测次数。
        self.record("paused")
        for delay in (15, 30, 60)[self.probes:]:
            self.probes += 1
            await self.sleep(delay)
            outcome = await self.probe(self.settings)
            self.record(outcome, attempt=self.probes, waited_seconds=delay)
            if outcome == "listed":
                self.record("next_case")
                return True
            if outcome in {"unauthorized", "unsupported"}:
                break
        self.record("stopped")
        return False
