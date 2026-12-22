"""部署内网关传输选择。只为本机显式指定的内置 HTTPS 网关创建独立直连客户端。"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import ipaddress
import socket
import ssl
import time
from urllib.parse import urlsplit

import httpcore
import httpx


def _certificate_error(error):
    while error:
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        error = error.__cause__ or error.__context__
    return False


class _GatewayStream(httpcore.AsyncNetworkStream):
    """在 TLS 层选择连接。此时上层尚未写入 HTTP 头、凭据或请求体。"""

    def __init__(self, backend, host, port, timeout, options):
        self.backend, self.host, self.port = backend, host, port
        self.options = options
        self.deadline = time.monotonic() + (30 if timeout is None else timeout)

    async def _handshake(self, ip, delay, context):
        if delay:
            await asyncio.sleep(delay)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise httpcore.ConnectTimeout("模型网关连接超时")
        stream = await self.backend.connect_tcp(ip, self.port, timeout=remaining, **self.options)
        try:
            return await stream.start_tls(context, self.host, max(0, self.deadline - time.monotonic()))
        except BaseException:
            await stream.aclose()
            raise

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        if server_hostname != self.host or not ssl_context.check_hostname or ssl_context.verify_mode != ssl.CERT_REQUIRED:
            raise httpcore.ConnectError("网关证书校验配置不匹配")
        try:
            async with asyncio.timeout(max(0, self.deadline - time.monotonic())):
                records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                    self.host, self.port, type=socket.SOCK_STREAM), 5)
                addresses = list(dict.fromkeys(r[4][0] for r in records))
                if not addresses or any(not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast
                                        for ip in addresses):
                    raise httpcore.ConnectError("直连策略仅适用公网模型网关")
                return await self._select(addresses[:8], ssl_context)
        except TimeoutError as error:
            raise httpcore.ConnectTimeout("模型网关连接超时") from error
        except OSError as error:
            raise httpcore.ConnectError("模型网关连接失败") from error

    async def _select(self, addresses, context):
        # 快速成功时仅连首个地址。慢地址不能独占全部时间，失败也不能重放 HTTP。
        tasks = [asyncio.create_task(self._handshake(ip, i * .15, context))
                 for i, ip in enumerate(addresses)]
        winner = None
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    exc = task.exception()
                    if exc and (_certificate_error(exc) or not isinstance(exc, (httpcore.ConnectError,
                                                                                httpcore.ConnectTimeout, OSError))):
                        raise exc
                for task in done:
                    if task.exception() is None:
                        winner = task.result()
                        return winner
            raise tasks[-1].exception()
        finally:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(s.aclose() for s in results
                                   if s is not winner and not isinstance(s, BaseException)), return_exceptions=True)


class _GatewayBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, host, port):
        self.host, self.port = host, port
        self.network = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, **options):
        if (host, port) != (self.host, self.port):
            raise httpcore.ConnectError("网关地址与已绑定连接不符")
        return _GatewayStream(self.network, host, port, timeout, options)


class DirectGatewayTransport(httpx.AsyncHTTPTransport):
    """仅供显式绑定的 HTTPS 主机使用。连接池按原始域名复用已核验的连接。"""
    def __init__(self, host, port):
        self.host, self.port = host, port
        self.backend = _GatewayBackend(host, port)
        # HTTPX 0.28 的传输层使用 httpcore 连接池，HTTP 协议与异常映射沿用原实现。
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=self.backend, retries=0, max_connections=100,
            max_keepalive_connections=20, keepalive_expiry=30,
        )

    async def handle_async_request(self, request):
        url = request.url
        if (url.scheme, url.host, url.port or 443) != ("https", self.host, self.port):
            raise httpx.UnsupportedProtocol("网关地址与已绑定连接不符", request=request)
        return await super().handle_async_request(request)


def gateway_client_options(url: str, direct_digest: str) -> dict:
    options = {"max_retries": 0}
    if not direct_digest or sha256(url.rstrip("/").encode()).hexdigest() != direct_digest:
        return options
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return options
    from openai import DefaultAsyncHttpxClient
    # 保留 SDK 超时和连接池默认值，正常校验证书，禁止将凭据随重定向转发。
    options["http_client"] = DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False,
        transport=DirectGatewayTransport(parsed.hostname, parsed.port or 443))
    return options
