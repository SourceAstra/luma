"""寻知 Luma 双模式多用户访问控制中间件：本机免登（默认管理员） / 多账号 PBKDF2+HMAC 门禁 + IP 锁定 + 用户级 MCP Token。"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Callable

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from cluster import verify_node_headers

SESSION_COOKIE = "luma_session"
_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "testclient"})
_PUBLIC_API_PATHS = frozenset({
    "/api/v1/health",
    "/api/v1/auth/status",
    "/api/v1/auth/login",
    "/api/v1/auth/logout",
})

_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
FAIL_WINDOW_SECONDS = 60.0
FAIL_MAX_ATTEMPTS = 5


def client_ip(request: Request, *, trust_proxy: bool = False) -> str:
    if trust_proxy:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff
    return request.client.host if request.client else "unknown"


def check_login_locked(ip: str) -> int:
    now = time.monotonic()
    with _LOGIN_LOCK:
        stamps = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < FAIL_WINDOW_SECONDS]
        _LOGIN_FAILS[ip] = stamps
        if len(stamps) >= FAIL_MAX_ATTEMPTS:
            return max(1, int(FAIL_WINDOW_SECONDS - (now - stamps[0])))
    return 0


def record_login_failure(ip: str) -> None:
    now = time.monotonic()
    with _LOGIN_LOCK:
        stamps = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < FAIL_WINDOW_SECONDS]
        stamps.append(now)
        _LOGIN_FAILS[ip] = stamps


def clear_login_failures(ip: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)


class UnifiedAccessMiddleware(BaseHTTPMiddleware):
    """统一认证与身份注入中间件：将已验证用户对象写入 request.state.user。"""

    def __init__(self, app, *, store_getter: Callable, force_auth: bool = False, trust_proxy: bool = False) -> None:
        super().__init__(app)
        self.store_getter = store_getter
        self.force_auth = force_auth
        self.trust_proxy = trust_proxy

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path
        if not path.startswith("/api/") or path in _PUBLIC_API_PATHS:
            return await call_next(request)

        store = self.store_getter()
        # 物理节点模式 / 网关 HMAC 内部信任头校验（防止绕过统一网关直连节点）
        if store.settings.node_secret and request.headers.get("x-luma-node-sig"):
            trusted = verify_node_headers(
                store.settings.node_secret,
                method=request.method,
                path=path,
                headers=request.headers,
            )
            if trusted:
                request.state.user = trusted
                return await call_next(request)
            return JSONResponse({"ok": False, "error": "节点内部签名无效或已过期"}, status_code=403)
        if store.settings.role == "node":
            return JSONResponse({"ok": False, "error": "该实例为物理数据节点，请通过寻知统一网关访问"}, status_code=403)

        auth_cfg = store.get_auth_config()
        auth_required = bool(self.force_auth or auth_cfg["enabled"])

        # 模式 A：本机免登（若存在有效 Cookie 仍尊重当前登录用户，否则以本机默认管理员直通）
        if not auth_required:
            ip = client_ip(request, trust_proxy=False)
            if ip not in _LOOPBACK_IPS:
                return JSONResponse({"ok": False, "error": "非本机访问需先开启多用户登录保护"}, status_code=403)
            cookie_user = store.verify_session_token(request.cookies.get(SESSION_COOKIE, ""))
            request.state.user = cookie_user or store.get_default_admin()
            return await call_next(request)

        # 模式 B：MCP 路由支持按用户签发的独立 Bearer Token（天然继承该用户的空间 ACL）
        if path == "/api/v1/mcp":
            auth_hdr = (request.headers.get("authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                mcp_user = store.verify_mcp_bearer(auth_hdr[7:].strip())
                if mcp_user:
                    request.state.user = mcp_user
                    return await call_next(request)

        # 模式 B：校验 HttpOnly Cookie 会话
        user = store.verify_session_token(request.cookies.get(SESSION_COOKIE, ""))
        if not user:
            return JSONResponse({"ok": False, "error": "请先登录", "auth_required": True}, status_code=401)
        request.state.user = user
        return await call_next(request)


class DisconnectProbe:
    """最外层的原始 receive 旁路：请求体读完后起一个后台任务等 http.disconnect。

    BaseHTTPMiddleware 会把断连消息留在中间层，下游端点里 request.is_disconnected() 读不到；
    需要中途感知「用户点了停止」的长请求（对话生成）改看 scope 里的这个探针。
    """

    scope_key = "luma_disconnect_probe"

    def __init__(self, receive: Callable[..., Any]) -> None:
        self._receive = receive
        self.lost = asyncio.Event()
        self._watcher: asyncio.Task | None = None

    async def __call__(self) -> dict[str, Any]:
        message = await self._receive()
        if message["type"] == "http.disconnect":
            self.lost.set()
        elif message["type"] == "http.request" and not message.get("more_body") and self._watcher is None:
            # 正文已完整交给应用：这条通道上此后只会再来断连消息
            self._watcher = asyncio.get_running_loop().create_task(self._watch())
        return message

    async def _watch(self) -> None:
        if (await self._receive())["type"] == "http.disconnect":
            self.lost.set()

    def close(self) -> None:
        if self._watcher is not None and not self._watcher.done():
            self._watcher.cancel()
            self._watcher.add_done_callback(lambda t: t.cancelled() or t.exception())


class DisconnectProbeMiddleware:
    """纯 ASGI 中间件（须加在 UnifiedAccessMiddleware 之后，即最外层）：把探针放进 scope。"""

    def __init__(self, app: Callable[..., Any]) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        probe = DisconnectProbe(receive)
        scope[DisconnectProbe.scope_key] = probe
        try:
            await self.app(scope, probe, send)
        finally:
            probe.close()
