"""寻知 · Luma 联邦集群通信层：HMAC 内部节点鉴权、MCP 联邦 RRF 归并与流式 HTTP 路由转发。

支持方案 A（单机 standalone）、方案 B（gateway + N 个物理 node）与混合模式无缝共存：
- 通道 1（MCP 联邦检索）：并发调用各授权远程节点 /api/v1/mcp，超时熔断降级 + RRF 归并排序；
- 通道 2（流式透传）：大文件上传、原件页图缓存、图谱子图与异步任务按 namespace 流式转发；
- 安全边界：网关与节点之间采用 HMAC-SHA256 签名头 + 5 分钟防重放窗口，防止绕过网关直连节点。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Callable, Mapping

import httpx
from starlette.requests import Request
from starlette.responses import Response

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
})


def sign_node_headers(
    secret: str,
    *,
    method: str,
    path: str,
    user: dict[str, Any],
    ts: int | None = None,
) -> dict[str, str]:
    """为网关发往物理节点的内部请求生成 HMAC-SHA256 信任头。"""
    now_ts = str(int(ts if ts is not None else time.time()))
    uid = str(user.get("id") or "u_gateway")
    uname = str(user.get("username") or "gateway")
    role = str(user.get("role") or "user")
    payload = f"{now_ts}|{method.upper()}|{path}|{uid}|{uname}|{role}".encode("utf-8")
    sig = hmac.new((secret or "").encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return {
        "X-Luma-Node-Ts": now_ts,
        "X-Luma-User-Id": uid,
        "X-Luma-User-Name": uname,
        "X-Luma-User-Role": role,
        "X-Luma-Node-Sig": sig,
    }


def verify_node_headers(
    secret: str,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    max_skew_sec: int = 300,
) -> dict[str, Any] | None:
    """物理节点校验来自统一网关的 HMAC 信任头，校验通过返回可信用户上下文。"""
    if not secret:
        return None
    # Starlette Headers is case-insensitive, plain dict might not be
    lower_h = {k.lower(): v for k, v in headers.items()}
    sig = (lower_h.get("x-luma-node-sig") or "").strip()
    ts_raw = (lower_h.get("x-luma-node-ts") or "").strip()
    uid = (lower_h.get("x-luma-user-id") or "").strip()
    uname = (lower_h.get("x-luma-user-name") or "").strip()
    role = (lower_h.get("x-luma-user-role") or "").strip()
    if not (sig and ts_raw and uid and uname and role in ("superadmin", "admin", "user")):
        return None
    try:
        ts_val = int(ts_raw)
    except ValueError:
        return None
    if abs(int(time.time()) - ts_val) > max_skew_sec:
        return None
    payload = f"{ts_raw}|{method.upper()}|{path}|{uid}|{uname}|{role}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return {
        "id": uid,
        "username": uname,
        "display_name": uname,
        "role": role,
        "disabled": False,
        "auth_version": 1,
        "trusted_from_gateway": True,
    }


def rrf_merge_hits(
    per_source_hits: list[list[dict[str, Any]]],
    *,
    k: int = 60,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """倒数排名融合（Reciprocal Rank Fusion），消除多节点 BM25 分数尺度差异。"""
    merged: dict[tuple[str, str, int], dict[str, Any]] = {}
    scores: dict[tuple[str, str, int], float] = {}
    for hits in per_source_hits:
        for rank, h in enumerate(hits, start=1):
            key = (str(h.get("namespace") or ""), str(h.get("doc_id") or ""), int(h.get("char_start") or 0))
            rrf = 1.0 / float(k + rank)
            scores[key] = scores.get(key, 0.0) + rrf
            if key not in merged:
                merged[key] = dict(h)
    ordered = sorted(merged.items(), key=lambda kv: (scores[kv[0]], float(kv[1].get("score") or 0.0)), reverse=True)
    out: list[dict[str, Any]] = []
    for key, item in ordered[: max(1, int(limit))]:
        item["rrf_score"] = round(scores[key], 6)
        out.append(item)
    return out


class ClusterClient:
    """异步联邦节点客户端：负责探活、MCP 联邦检索与流式 HTTP 透传。"""

    def __init__(self, *, transport_factory: Callable[[str], httpx.AsyncBaseTransport | None] | None = None) -> None:
        self._transport_factory = transport_factory

    def _client_for(self, base_url: str, *, timeout: float) -> httpx.AsyncClient:
        clean_base = base_url.rstrip("/")
        transport = self._transport_factory(clean_base) if self._transport_factory else None
        if transport is not None:
            return httpx.AsyncClient(base_url=clean_base, transport=transport, timeout=timeout)
        return httpx.AsyncClient(base_url=clean_base, timeout=timeout)

    async def probe_node(self, base_url: str, *, secret: str = "", timeout: float = 3.0) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            async with self._client_for(base_url, timeout=timeout) as cli:
                r = await cli.get("/api/v1/health")
                latency_ms = int((time.monotonic() - t0) * 1000)
                if r.status_code != 200:
                    return {"online": False, "status": "error", "error": f"HTTP {r.status_code}", "latency_ms": latency_ms}
                data = r.json()
                return {
                    "online": bool(data.get("ok")),
                    "status": "online" if data.get("ok") else "error",
                    "app_version": str(data.get("app_version") or data.get("version") or ""),
                    "role": str((data.get("backends") or {}).get("role") or "unknown"),
                    "latency_ms": latency_ms,
                }
        except Exception as exc:
            return {
                "online": False,
                "status": "offline",
                "error": str(exc),
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }

    async def call_remote_mcp_tool(
        self,
        *,
        base_url: str,
        secret: str,
        user: dict[str, Any],
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """通过标准 MCP JSON-RPC 2.0 (tools/call) 调用远程物理节点的检索/溯源能力。"""
        path = "/api/v1/mcp"
        headers = sign_node_headers(secret, method="POST", path=path, user=user)
        headers["Content-Type"] = "application/json"
        rpc_body = {
            "jsonrpc": "2.0",
            "id": f"fed_{int(time.time() * 1000)}",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        async with self._client_for(base_url, timeout=timeout) as cli:
            resp = await cli.post(path, headers=headers, json=rpc_body)
            resp.raise_for_status()
            payload = resp.json()
        if "error" in payload and payload["error"]:
            raise RuntimeError(str(payload["error"].get("message") or payload["error"]))
        result = payload.get("result") or {}
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("text"):
            return json.loads(content[0]["text"])
        return result

    async def proxy_http(
        self,
        request: Request,
        *,
        base_url: str,
        secret: str,
        user: dict[str, Any],
        target_path: str | None = None,
        timeout: float = 120.0,
    ) -> Response:
        """流式透明转发 HTTP 请求（上传 PDF/ZIP、页图预览、图谱子图、异步任务等）至目标节点。"""
        path = target_path or request.url.path
        query = request.url.query
        url = f"{path}?{query}" if query else path
        fwd_headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS and not k.lower().startswith("x-luma-")
        }
        fwd_headers.update(sign_node_headers(secret, method=request.method, path=path, user=user))
        body = await request.body()

        async with self._client_for(base_url, timeout=timeout) as cli:
            upstream = await cli.request(
                method=request.method,
                url=url,
                headers=fwd_headers,
                content=body if body else None,
            )
            resp_headers = {
                k: v
                for k, v in upstream.headers.items()
                if k.lower() not in _HOP_BY_HOP_HEADERS
            }
            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers=resp_headers,
                media_type=upstream.headers.get("content-type"),
            )
