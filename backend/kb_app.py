"""寻知 Luma Starlette 主应用：物理分库 + 上传审核工作流 + 多用户 RBAC + MCP 统一检索协议 + 静态前端托管。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from backends import APP_VERSION
from auth import (
    SESSION_COOKIE,
    DisconnectProbe,
    DisconnectProbeMiddleware,
    UnifiedAccessMiddleware,
    check_login_locked,
    clear_login_failures,
    client_ip,
    record_login_failure,
)
import httpx
from ingest.html_clean import strip_html_tags
from ingest.ocr_and_render import crop_page_image_bytes, ocr_capabilities, peek_document_header
from kb_mcp import PureKBMCPService
from backends import RuntimeSettings
from kb_chat import ChatService
from cluster import ClusterClient, rrf_merge_hits
from kb_store import PermissionDenied, PureKBStore
from qa import answer_with_citations


T = TypeVar("T")


async def run_until_client_gone(request: Request, coro: Coroutine[Any, Any, T]) -> tuple[T | None, bool]:
    """等待长请求出结果；客户端先断开（用户点了停止）就取消它并返回 (None, True)，不白等模型跑完。"""
    probe: DisconnectProbe | None = request.scope.get(DisconnectProbe.scope_key)
    task = asyncio.ensure_future(coro)
    lost = asyncio.ensure_future(probe.lost.wait()) if probe is not None else None
    try:
        await asyncio.wait([t for t in (task, lost) if t is not None], return_when=asyncio.FIRST_COMPLETED)
        if lost is not None and lost.done() and not task.done():
            return None, True
        return task.result(), False
    finally:
        for t in (lost, task):
            if t is not None and not t.done():
                t.cancel()
                t.add_done_callback(lambda d: d.cancelled() or d.exception())


def create_kb_app(
    *,
    data_root: Path | None = None,
    frontend_dir: Path | None = None,
    force_auth: bool = False,
    trust_proxy: bool = False,
    settings: RuntimeSettings | None = None,
    cluster_client: ClusterClient | None = None,
) -> Starlette:
    root_dir = Path(__file__).resolve().parents[1]
    data_dir = Path(
        data_root or os.environ.get("LUMA_DATA") or (root_dir / ".data")
    ).expanduser().resolve()
    fe_dir = Path(frontend_dir or (root_dir / "frontend")).expanduser().resolve()

    runtime_settings = settings or RuntimeSettings.from_env()
    store = PureKBStore(data_dir, settings=runtime_settings)
    cluster = cluster_client or ClusterClient()
    mcp_svc = PureKBMCPService(store)
    log_file = store.logs_dir / "runtime.log"

    def _append_log(body: str, src: str) -> None:
        try:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with log_file.open("a", encoding="utf-8") as f:
                f.write(f"\n── {ts} · {src} ──\n{body.rstrip()}\n")
        except Exception:
            pass

    def _require_superadmin(request: Request) -> dict[str, Any]:
        u = request.state.user
        if u.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可执行此操作")
        return u

    def _require_manager(request: Request) -> dict[str, Any]:
        u = request.state.user
        if u.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("普通用户仅拥有检索与阅读权限，无权访问此功能")
        return u

    async def _on_permission_denied(_: Request, exc: PermissionDenied) -> JSONResponse:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)

    async def _maybe_proxy_space(
        request: Request,
        user: dict[str, Any],
        ns_id: str,
        *,
        write: bool = False,
    ) -> Response | None:
        """网关空间路由：本机空间返回 None 走内存直调，远程空间先鉴权再流式转发至目标节点。"""
        if user.get("trusted_from_gateway") or store.settings.role == "node":
            return None
        clean = (ns_id or "").strip()
        if not clean:
            return None
        allowed = store.allowed_space_ids(user, require_write=write)
        if clean not in allowed:
            raise PermissionDenied(f"无权{'写入' if write else '访问'}知识库 '{clean}'")
        route = store.get_namespace_route(clean)
        if write and route["read_only"]:
            return JSONResponse({"ok": False, "error": f"知识空间 '{clean}' 当前处于只读维护/迁移冻结状态"}, status_code=423)
        if route["node_id"] == "local":
            return None
        node = route.get("node")
        if not node or not node.get("enabled"):
            return JSONResponse({"ok": False, "error": f"远程物理节点 '{route['node_id']}' 未启用或不存在"}, status_code=503)
        try:
            return await cluster.proxy_http(
                request,
                base_url=node["base_url"],
                secret=node["secret"],
                user=user,
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"远程节点 '{node['name']}' 通信失败: {exc}"}, status_code=502)

    async def _federated_search(
        user: dict[str, Any],
        *,
        query: str,
        namespace: str = "",
        all_namespaces: bool = False,
        domains: tuple[str, ...] = (),
        limit: int = 12,
    ) -> dict[str, Any]:
        """方案 A/B 统一检索引擎：本机空间内存直调 + 远程节点 MCP 并发 Fan-Out + RRF 归并 + 超时降级。"""
        allowed = store.allowed_space_ids(user)
        if all_namespaces:
            targets = allowed
        else:
            ns = (namespace or "").strip() or (allowed[0] if allowed else "")
            if not ns or ns not in allowed:
                raise PermissionDenied(f"无权访问知识库 '{ns}'")
            targets = [ns]

        local_ids: list[str] = []
        remote_targets: list[tuple[str, dict[str, Any]]] = []
        degraded: list[dict[str, str]] = []
        for nid in targets:
            route = store.get_namespace_route(nid)
            if route["node_id"] == "local":
                local_ids.append(nid)
            else:
                node = route.get("node")
                if not node or not node.get("enabled"):
                    degraded.append({"node_id": route["node_id"], "name": route["node_id"], "namespace": nid, "error": "节点已停用"})
                else:
                    remote_targets.append((nid, node))

        per_source_hits: list[list[dict[str, Any]]] = []
        if local_ids:
            def _run_local() -> list[list[dict[str, Any]]]:
                return [store.get_space(nid).search_hits(query, domains=domains, limit=limit) for nid in local_ids]

            per_source_hits.extend(await run_in_threadpool(_run_local))

        if remote_targets:
            timeout = store.settings.federation_timeout_sec

            async def _call_one(nid: str, node: dict[str, Any]) -> list[dict[str, Any]]:
                try:
                    res = await cluster.call_remote_mcp_tool(
                        base_url=node["base_url"],
                        secret=node["secret"],
                        user=user,
                        tool_name="search_knowledge",
                        arguments={"query": query, "namespace": nid, "limit": limit, "domains": list(domains)},
                        timeout=timeout,
                    )
                    return list(res.get("hits") or [])
                except Exception as exc:
                    degraded.append({"node_id": node["id"], "name": node["name"], "namespace": nid, "error": str(exc)})
                    return []

            remote_lists = await asyncio.gather(*(_call_one(nid, nd) for nid, nd in remote_targets))
            per_source_hits.extend(remote_lists)

        if len(per_source_hits) <= 1:
            hits = (per_source_hits[0] if per_source_hits else [])[:limit]
        else:
            hits = rrf_merge_hits(per_source_hits, limit=limit)

        return {
            "query": query,
            "namespaces": targets,
            "hits": hits,
            "degraded_nodes": degraded,
        }

    # 对话检索与前端原检索台共用同一联邦入口（本机直调 + 远程节点 Fan-Out）
    chat_svc = ChatService(store, search_fn=_federated_search)

    async def index_page(_: Request) -> Response:
        idx = fe_dir / "index.html"
        if idx.is_file():
            return HTMLResponse(idx.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>寻知 Luma</h1><p>前端文件未找到。</p>", status_code=404)

    def _asset(name: str, media_type: str):
        # 与 index.html 同目录的前端单文件资源（kg.js / md.js / md.css / logo.svg）
        async def _serve(_: Request) -> Response:
            p = fe_dir / name
            return FileResponse(p, media_type=media_type) if p.is_file() else Response("Not found", status_code=404)

        return _serve

    async def runtime_log(request: Request) -> JSONResponse:
        raw = (await request.body()).decode("utf-8", errors="ignore")[:8000]
        await run_in_threadpool(_append_log, raw, client_ip(request, trust_proxy=trust_proxy))
        return JSONResponse({"ok": True})

    async def health(_: Request) -> JSONResponse:
        auth_cfg = store.get_auth_config()
        sys_h = store.system_health()
        return JSONResponse({
            "ok": True,
            "app": "luma",
            "brand": "寻知 Luma",
            "version": sys_h["app_version"],
            "app_version": sys_h["app_version"],
            "meta_schema_version": sys_h["meta_schema_version"],
            "space_schema_version": sys_h["space_schema_version"],
            "active_jobs": sys_h["active_jobs"],
            "backends": sys_h["backends"],
            "isolation": "physical_per_space",
            "access_mode": "auth_required" if (force_auth or auth_cfg["enabled"]) else "local_only",
            "ocr": ocr_capabilities(),
        })

    # ── 认证与个人账户路由 ────────────────────────────────────────────
    async def auth_status(request: Request) -> JSONResponse:
        cfg = store.get_auth_config()
        required = bool(force_auth or cfg["enabled"])
        cookie_user = store.verify_session_token(request.cookies.get(SESSION_COOKIE, ""))
        user = cookie_user if required else (cookie_user or store.get_default_admin())
        pending_count = store.pending_submission_count(user) if user else 0
        return JSONResponse({
            "ok": True,
            "auth_required": required,
            "authenticated": bool(user),
            "user": user,
            "username": user["username"] if user else "",
            "role": user["role"] if user else "",
            "pending_count": pending_count,
            "is_default_creds": cfg["is_default_creds"],
        })

    async def auth_login(request: Request) -> JSONResponse:
        ip = client_ip(request, trust_proxy=trust_proxy)
        locked = check_login_locked(ip)
        if locked > 0:
            return JSONResponse({"ok": False, "error": f"连续失败过多，请 {locked} 秒后再试"}, status_code=429)
        body = await request.json()
        u = str(body.get("username") or "").strip()
        p = str(body.get("password") or "")
        user = await run_in_threadpool(store.verify_credentials, u, p)
        if not user:
            record_login_failure(ip)
            return JSONResponse({"ok": False, "error": "用户名或密码错误（或账号已禁用）"}, status_code=401)
        clear_login_failures(ip)
        token = await run_in_threadpool(store.sign_session_token, user)
        resp = JSONResponse({"ok": True, "user": user})
        resp.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=30 * 86400,
            httponly=True,
            samesite="lax",
            secure=(request.url.scheme == "https"),
            path="/",
        )
        return resp

    async def auth_logout(_: Request) -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    async def auth_me(request: Request) -> JSONResponse:
        user = request.state.user
        if request.method == "GET":
            return JSONResponse({"ok": True, "user": user})
        body = await request.json()
        try:
            updated = await run_in_threadpool(
                store.update_user,
                user["id"],
                display_name=body.get("display_name"),
                new_password=body.get("new_password") or None,
                rotate_mcp_token=bool(body.get("rotate_mcp_token", False)),
                revoke_mcp_token=bool(body.get("revoke_mcp_token", False)),
            )
            resp = JSONResponse({"ok": True, "user": updated, "mcp_token": updated.get("mcp_token", "")})
            if body.get("new_password"):
                tok = await run_in_threadpool(store.sign_session_token, updated)
                resp.set_cookie(
                    SESSION_COOKIE,
                    tok,
                    max_age=30 * 86400,
                    httponly=True,
                    samesite="lax",
                    secure=(request.url.scheme == "https"),
                    path="/",
                )
            return resp
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def settings_auth(request: Request) -> JSONResponse:
        _require_superadmin(request)
        if request.method == "GET":
            cfg = store.get_auth_config()
            cfg["force_auth"] = force_auth
            return JSONResponse({"ok": True, **cfg})
        body = await request.json()
        cfg = await run_in_threadpool(
            store.update_global_auth,
            enabled=body.get("enabled"),
            revoke_all=bool(body.get("revoke_all", False)),
        )
        return JSONResponse({"ok": True, **cfg})

    # ── 分级用户管理（超级管理员管全部角色；管理员仅可管理普通用户及自身管辖空间） ──
    def _filter_spaces_for_actor(actor: dict[str, Any], spaces: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if spaces is None or actor.get("role") == "superadmin":
            return spaces
        allowed = set(store.allowed_space_ids(actor))
        out = []
        for sp in spaces:
            nid = str(sp.get("namespace_id") or "").strip()
            if nid and nid not in allowed:
                raise PermissionDenied(f"管理员只能分配自己管辖范围内的知识库（无权分配 '{nid}'）")
            if nid:
                out.append({"namespace_id": nid, "can_write": False})
        return out

    async def users_collection(request: Request) -> JSONResponse:
        actor = _require_manager(request)
        if request.method == "GET":
            all_u = await run_in_threadpool(store.list_users)
            if actor.get("role") != "superadmin":
                all_u = [u for u in all_u if u["role"] == "user"]
            return JSONResponse({"ok": True, "users": all_u})
        body = await request.json()
        req_role = str(body.get("role") or "user")
        if actor.get("role") != "superadmin" and req_role != "user":
            raise PermissionDenied("管理员仅可创建普通用户，创建管理员需超级管理员权限")
        spaces = _filter_spaces_for_actor(actor, body.get("spaces") if isinstance(body.get("spaces"), list) else None)
        try:
            created = await run_in_threadpool(
                store.create_user,
                username=str(body.get("username") or ""),
                password=str(body.get("password") or ""),
                role=req_role,
                display_name=str(body.get("display_name") or ""),
                spaces=spaces,
            )
            return JSONResponse({"ok": True, "user": created})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def user_detail(request: Request) -> JSONResponse:
        actor = _require_manager(request)
        uid = request.path_params["uid"]
        target = await run_in_threadpool(store.get_user_by_id, uid)
        if not target:
            return JSONResponse({"ok": False, "error": "用户不存在"}, status_code=404)
        if actor.get("role") != "superadmin" and target["role"] != "user":
            raise PermissionDenied("管理员仅可管理普通用户账号")
        if request.method == "DELETE":
            try:
                ok = await run_in_threadpool(store.delete_user, uid)
                return JSONResponse({"ok": ok})
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        body = await request.json()
        req_role = body.get("role")
        if actor.get("role") != "superadmin" and req_role is not None and req_role != "user":
            raise PermissionDenied("管理员无权提升用户角色")
        spaces = _filter_spaces_for_actor(actor, body.get("spaces") if isinstance(body.get("spaces"), list) else None)
        try:
            updated = await run_in_threadpool(
                store.update_user,
                uid,
                display_name=body.get("display_name"),
                role=req_role,
                disabled=body.get("disabled"),
                new_password=body.get("new_password") or None,
                spaces=spaces,
                revoke_sessions=bool(body.get("revoke_sessions", False)),
                rotate_mcp_token=bool(body.get("rotate_mcp_token", False)),
                revoke_mcp_token=bool(body.get("revoke_mcp_token", False)),
            )
            return JSONResponse({"ok": True, "user": updated, "mcp_token": updated.get("mcp_token", "")})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    # ── 知识空间、上传审核与入库路由 ──────────────────────────────────
    async def namespaces_collection(request: Request) -> JSONResponse:
        user = request.state.user
        if request.method == "GET":
            return JSONResponse({"ok": True, "namespaces": await run_in_threadpool(store.list_namespaces, user)})
        body = await request.json()
        try:
            ns = await run_in_threadpool(
                store.create_namespace,
                user,
                name=str(body.get("name") or ""),
                description=str(body.get("description") or ""),
                ns_id=str(body.get("id") or ""),
            )
            return JSONResponse({"ok": True, "namespace": ns})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def namespace_delete(request: Request) -> JSONResponse:
        user = request.state.user
        try:
            ok = await run_in_threadpool(store.delete_namespace, user, request.path_params["ns_id"])
            return JSONResponse({"ok": ok})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_peek(request: Request) -> JSONResponse:
        form = await request.form()
        up = form.get("file")
        if up is None or not hasattr(up, "read"):
            return JSONResponse({"ok": False, "error": "缺少上传文件 file"}, status_code=400)
        data = await up.read()
        try:
            info = await run_in_threadpool(peek_document_header, str(getattr(up, "filename", "doc")), data)
            return JSONResponse({"ok": True, **info})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_import(request: Request) -> JSONResponse:
        """超级管理员直接入库；管理员上传进入待审队列；普通用户禁止导入（403）。"""
        user = _require_manager(request)
        replace_id = request.query_params.get("replace_id", "")
        revision = request.query_params.get("revision", "")
        if replace_id:
            _require_superadmin(request)
            if not revision.isdecimal() or len(revision) > 18 or int(revision) < 1:
                return JSONResponse({"ok": False, "error": "请提供当前文档版本"}, status_code=400)
        await request.body()
        ctype = (request.headers.get("content-type") or "").lower()
        if "multipart/form-data" in ctype:
            form = await request.form()
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                return JSONResponse({"ok": False, "error": "缺少上传文件 file"}, status_code=400)
            data = await up.read()
            file_name = str(getattr(up, "filename", "document.txt"))
            ns = str(form.get("namespace") or "")
            title = str(form.get("title") or "")
            domain = str(form.get("domain") or "auto")
            raw_tags = str(form.get("tags") or "")
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
            run_ocr = str(form.get("run_ocr") or "1") != "0"
            relative_path = str(form.get("relative_path") or "")
            batch_id = str(form.get("batch_id") or "")
            unpack_zip = str(form.get("unpack_zip") or "1") != "0"
        else:
            body = await request.json()
            text = str(body.get("text") or "")
            file_name = str(body.get("file_name") or f"{body.get('title') or 'note'}.md")
            data = text.encode("utf-8")
            ns = str(body.get("namespace") or "")
            title = str(body.get("title") or "")
            domain = str(body.get("domain") or "auto")
            tags = list(body.get("tags") or [])
            run_ocr = bool(body.get("run_ocr", True))
            relative_path = str(body.get("relative_path") or "")
            batch_id = str(body.get("batch_id") or "")
            unpack_zip = False

        async_mode = (request.query_params.get("async") == "1") or (
            "multipart/form-data" in ctype and str(form.get("async") or "") == "1"
        )
        # ZIP 档案包自动安全拆包批量入库 / 批量送审（支持 async=1 后台异步队列）
        if not replace_id and unpack_zip and Path(file_name).suffix.lower() == ".zip":
            try:
                if async_mode:
                    job = store.submit_async_zip_job(
                        user,
                        ns,
                        data,
                        zip_name=file_name,
                        domain=domain,
                        tags=tags,
                        run_ocr=run_ocr,
                    )
                    return JSONResponse({"ok": True, "queued": True, "job": job}, status_code=202)
                res = await run_in_threadpool(
                    store.ingest_zip_archive,
                    user,
                    namespace=ns,
                    zip_bytes=data,
                    default_domain=domain,
                    tags=tags,
                    run_ocr=run_ocr,
                    batch_id=batch_id,
                )
                return JSONResponse({"ok": True, **res}, status_code=202 if res.get("pending") else 200)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        # 管理员上传 -> 暂存待审队列，需超级管理员审核入库
        if user.get("role") != "superadmin":
            try:
                sub = await run_in_threadpool(
                    store.submit_pending_document,
                    user,
                    namespace=ns,
                    file_name=file_name,
                    data=data,
                    title=title,
                    domain=domain,
                    tags=tags,
                    run_ocr=run_ocr,
                    batch_id=batch_id,
                    relative_path=relative_path,
                )
                return JSONResponse({"ok": True, "pending": True, "submission": sub}, status_code=202)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        # 超级管理员直传：若目标空间挂载在远程节点，先鉴权再流式转发
        proxied = await _maybe_proxy_space(request, user, ns, write=True)
        if proxied is not None:
            return proxied
        sp = store.require_space(user, ns, write=True)
        try:
            res = await run_in_threadpool(
                sp.import_document,
                replace_id=replace_id,
                expected_revision=int(revision) if replace_id else 0,
                file_name=file_name,
                data=data,
                title=title,
                domain=domain,
                tags=tags,
                run_ocr=run_ocr,
                relative_path=relative_path,
            )
            return JSONResponse({"ok": True, "pending": False, **res})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_import_url(request: Request) -> JSONResponse:
        user = _require_manager(request)
        body = await request.json()
        url = str(body.get("url") or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return JSONResponse({"ok": False, "error": "请输入以 http:// 或 https:// 开头的有效网址"}, status_code=400)
        ns = str(body.get("namespace") or "")
        domain = str(body.get("domain") or "网页资料")
        title = str(body.get("title") or "").strip()
        tags = list(body.get("tags") or [])
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0 (compatible; LumaKB/1.0)"})
                resp.raise_for_status()
                html = resp.text
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"网页抓取失败: {exc}"}, status_code=400)
        cleaned = strip_html_tags(html)
        if not cleaned.strip():
            return JSONResponse({"ok": False, "error": "未能从该网页提取到有效正文"}, status_code=400)
        if not title:
            import re as _re
            m = _re.search(r"<title[^>]*>(.*?)</title>", html, _re.IGNORECASE | _re.DOTALL)
            title = (m.group(1).strip()[:80] if m else url)
        md_bytes = f"# {title}\n\n> 来源：{url}\n\n{cleaned}".encode("utf-8")
        fname = f"{title[:40]}.md"
        if user.get("role") != "superadmin":
            sub = await run_in_threadpool(
                store.submit_pending_document,
                user,
                namespace=ns,
                file_name=fname,
                data=md_bytes,
                title=title,
                domain=domain,
                tags=tags,
                run_ocr=False,
            )
            return JSONResponse({"ok": True, "pending": True, "submission": sub}, status_code=202)
        sp = store.require_space(user, ns, write=True)
        res = await run_in_threadpool(sp.import_document, file_name=fname, data=md_bytes, title=title, domain=domain, tags=tags, run_ocr=False)
        return JSONResponse({"ok": True, "pending": False, **res})

    async def kb_submissions_batch(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        body = await request.json()
        ids = body.get("ids") if isinstance(body.get("ids"), list) else []
        if not ids:
            return JSONResponse({"ok": False, "error": "请选择至少一条待审记录"}, status_code=400)
        try:
            res = await run_in_threadpool(
                store.batch_review_submissions,
                user,
                sub_ids=[str(i) for i in ids],
                action=str(body.get("action") or "approve"),
                review_note=str(body.get("review_note") or ""),
                override_domain=str(body.get("override_domain") or ""),
            )
            return JSONResponse({"ok": True, **res})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_space_sync_config(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        ns_id = request.path_params["ns_id"]
        if request.method == "GET":
            return JSONResponse({"ok": True, **(await run_in_threadpool(store.get_sync_source, user, ns_id))})
        body = await request.json()
        try:
            cfg = await run_in_threadpool(
                store.set_sync_source,
                user,
                ns_id,
                folder_path=str(body.get("folder_path") or ""),
                enabled=bool(body.get("enabled", True)),
            )
            return JSONResponse({"ok": True, **cfg})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_space_sync_run(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        ns_id = request.path_params["ns_id"]
        async_mode = request.query_params.get("async") == "1"
        try:
            if async_mode:
                job = store.submit_async_sync_job(user, ns_id)
                return JSONResponse({"ok": True, "queued": True, "job": job}, status_code=202)
            res = await run_in_threadpool(store.sync_space_folder, user, ns_id)
            return JSONResponse({"ok": True, **res})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_jobs_list(request: Request) -> JSONResponse:
        user = _require_manager(request)
        limit = max(1, min(100, int(request.query_params.get("limit") or 30)))
        jobs = await run_in_threadpool(store.list_jobs, user, limit=limit)
        return JSONResponse({"ok": True, "jobs": jobs})

    async def kb_job_detail(request: Request) -> JSONResponse:
        user = _require_manager(request)
        job = await run_in_threadpool(store.get_job, user, request.path_params["job_id"])
        if not job:
            return JSONResponse({"ok": False, "error": "任务不存在"}, status_code=404)
        return JSONResponse({"ok": True, "job": job})

    async def admin_backup(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        tag = ""
        try:
            body = await request.json()
            tag = str(body.get("tag") or "")
        except Exception:
            pass
        manifest = await run_in_threadpool(store.backup_all, user, tag=tag)
        return JSONResponse({"ok": True, "backup": manifest})

    async def kb_submissions_list(request: Request) -> JSONResponse:
        user = _require_manager(request)
        qp = request.query_params
        items = await run_in_threadpool(
            store.list_submissions,
            user,
            status=qp.get("status") or "",
            namespace=qp.get("namespace") or "",
        )
        return JSONResponse({"ok": True, "submissions": items})

    async def kb_submission_approve(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        sub_id = request.path_params["sub_id"]
        note = ""
        try:
            body = await request.json()
            if isinstance(body, dict):
                note = str(body.get("review_note") or "")
        except Exception:
            pass
        try:
            res = await run_in_threadpool(store.approve_submission, user, sub_id, review_note=note)
            return JSONResponse({"ok": True, **res})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_submission_reject(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        sub_id = request.path_params["sub_id"]
        note = ""
        try:
            body = await request.json()
            if isinstance(body, dict):
                note = str(body.get("review_note") or "")
        except Exception:
            pass
        try:
            sub = await run_in_threadpool(store.reject_submission, user, sub_id, review_note=note)
            return JSONResponse({"ok": True, "submission": sub})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kb_docs_list(request: Request) -> JSONResponse:
        user = _require_manager(request)
        qp = request.query_params
        domain = qp.get("domain") or ""
        q = qp.get("q") or ""
        page = max(1, int(qp.get("page") or 1))
        page_size = max(1, min(500, int(qp.get("page_size") or qp.get("limit") or 50)))
        if qp.get("all_namespaces") == "1":
            def _list_all() -> dict[str, Any]:
                out: list[dict[str, Any]] = []
                total = 0
                for nid in store.allowed_space_ids(user):
                    pg = store.get_space(nid).list_documents_paged(domain=domain, q=q, page=1, page_size=page_size)
                    out.extend(pg["items"])
                    total += pg["total"]
                out.sort(key=lambda d: d.get("updated_at", ""), reverse=True)
                return {"items": out[:page_size], "total": total, "page": 1, "page_size": page_size, "total_pages": max(1, (total + page_size - 1) // page_size), "domains": []}

            pg = await run_in_threadpool(_list_all)
        else:
            proxied = await _maybe_proxy_space(request, user, qp.get("namespace") or "", write=False)
            if proxied is not None:
                return proxied
            sp = store.require_space(user, qp.get("namespace") or "")
            pg = await run_in_threadpool(sp.list_documents_paged, domain=domain, q=q, page=page, page_size=page_size)
        return JSONResponse({
            "ok": True,
            "docs": pg["items"],
            "total": pg["total"],
            "page": pg["page"],
            "page_size": pg["page_size"],
            "total_pages": pg["total_pages"],
            "domains": pg["domains"],
        })

    async def kb_doc_detail(request: Request) -> Response:
        user = request.state.user
        doc_id = request.path_params["doc_id"]
        ns = request.query_params.get("namespace") or ""
        if ns:
            is_write = request.method in ("PATCH", "DELETE")
            if is_write:
                _require_superadmin(request) if request.method == "DELETE" else _require_manager(request)
            proxied = await _maybe_proxy_space(request, user, ns, write=is_write)
            if proxied is not None:
                return proxied
        need_write = request.method in ("PATCH", "DELETE")
        sp = await run_in_threadpool(store.resolve_doc_space, user, doc_id, namespace=ns, write=need_write)
        if not sp:
            return JSONResponse({"ok": False, "error": "文档不存在或无权访问"}, status_code=404)
        if request.method == "GET":
            doc = await run_in_threadpool(sp.get_document, doc_id)
            if not doc:
                return JSONResponse({"ok": False, "error": "文档不存在"}, status_code=404)
            return JSONResponse({"ok": True, "doc": doc})
        if request.method == "PATCH":
            body = await request.json()
            doc = await run_in_threadpool(
                sp.update_document,
                doc_id,
                title=body.get("title"),
                domain=body.get("domain"),
                tags=body.get("tags"),
            )
            if not doc:
                return JSONResponse({"ok": False, "error": "文档不存在"}, status_code=404)
            return JSONResponse({"ok": True, "doc": doc})
        _require_superadmin(request)
        ok = await run_in_threadpool(sp.delete_document, doc_id)
        return JSONResponse({"ok": ok})

    async def kb_doc_page_image(request: Request) -> Response:
        user = request.state.user
        doc_id = request.path_params["doc_id"]
        ns = request.query_params.get("namespace") or ""
        if ns:
            proxied = await _maybe_proxy_space(request, user, ns, write=False)
            if proxied is not None:
                return proxied
        sp = await run_in_threadpool(store.resolve_doc_space, user, doc_id, namespace=ns)
        if not sp:
            return JSONResponse({"ok": False, "error": "页图不存在或无权访问"}, status_code=404)
        p = await run_in_threadpool(sp.get_page_image_path, doc_id, int(request.path_params["page_no"]))
        if not p:
            return JSONResponse({"ok": False, "error": "页图不存在"}, status_code=404)
        return FileResponse(p, media_type="image/jpeg")

    async def kb_doc_page_crop(request: Request) -> Response:
        user = request.state.user
        doc_id = request.path_params["doc_id"]
        ns = request.query_params.get("namespace") or ""
        sp = await run_in_threadpool(store.resolve_doc_space, user, doc_id, namespace=ns)
        if not sp:
            return JSONResponse({"ok": False, "error": "页图不存在或无权访问"}, status_code=404)
        p = await run_in_threadpool(sp.get_page_image_path, doc_id, int(request.path_params["page_no"]))
        if not p:
            return JSONResponse({"ok": False, "error": "页图不存在"}, status_code=404)
        raw_box = (request.query_params.get("box") or "").split(",")
        try:
            box = [float(v) for v in raw_box]
            if len(box) != 4:
                raise ValueError
        except Exception:
            return JSONResponse({"ok": False, "error": "box 需为 x0,y0,x1,y1"}, status_code=400)
        jpg = await run_in_threadpool(crop_page_image_bytes, p, box)
        return Response(jpg, media_type="image/jpeg")

    async def kb_doc_ocr(request: Request) -> JSONResponse:
        user = request.state.user
        doc_id = request.path_params["doc_id"]
        ns = request.query_params.get("namespace") or ""
        _require_manager(request)
        try:
            body = await request.json() if await request.body() else {}
            if not isinstance(body, dict):
                raise ValueError
            page_no = int(body["page_no"]) if body.get("page_no") is not None else None
            if page_no is not None and page_no < 1:
                raise ValueError
            ns = ns or str(body.get("namespace") or "")
        except (ValueError, TypeError):
            return JSONResponse({"ok": False, "error": "识别请求或页码无效"}, status_code=400)
        if ns:
            proxied = await _maybe_proxy_space(request, user, ns, write=True)
            if proxied is not None:
                return proxied
        sp = await run_in_threadpool(store.resolve_doc_space, user, doc_id, namespace=ns, write=True)
        if not sp:
            return JSONResponse({"ok": False, "error": "文档不存在或无写入权限"}, status_code=404)
        try:
            res = await run_in_threadpool(sp.rerun_doc_ocr, doc_id, page_no)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    # ── 检索、插件状态与按需问答 ──────────────────────────────────────
    async def search_query(request: Request) -> JSONResponse:
        user = request.state.user
        body = await request.json()
        res = await _federated_search(
            user,
            query=str(body.get("query") or ""),
            namespace=str(body.get("namespace") or ""),
            all_namespaces=bool(body.get("all_namespaces", False)),
            domains=tuple(body.get("domains") or ()),
            limit=int(body.get("limit") or 12),
        )
        return JSONResponse({"ok": True, **res})

    async def search_plugins_status(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, **store.storage_status(request.state.user)})

    async def search_reindex(request: Request) -> JSONResponse:
        user = request.state.user
        ns = request.query_params.get("namespace") or ""
        return JSONResponse(await run_in_threadpool(store.rebuild_indexes, user, ns))

    async def qa_ask(request: Request) -> JSONResponse:
        user = request.state.user
        body = await request.json()
        res = await answer_with_citations(
            store,
            user,
            query=str(body.get("query") or ""),
            namespace=str(body.get("namespace") or ""),
            all_namespaces=bool(body.get("all_namespaces", False)),
            domains=body.get("domains") or None,
            limit=int(body.get("limit") or 8),
        )
        return JSONResponse({"ok": True, **res})

    # ── 显式语义图谱路由 ──────────────────────────────────────────────
    async def kg_graph(request: Request) -> JSONResponse:
        user = _require_manager(request)
        qp = request.query_params
        limit_nodes = max(10, min(1000, int(qp.get("limit") or 200)))
        q = qp.get("q") or ""
        strand = qp.get("strand") or ""
        kind = qp.get("kind") or ""
        if qp.get("all_namespaces") == "1":
            def _merge_kg() -> dict[str, Any]:
                nodes, edges = [], []
                total_nodes = total_edges = 0
                for nid in store.allowed_space_ids(user):
                    g = store.get_space(nid).get_kg_graph(limit_nodes=max(20, limit_nodes // 2), query=q, strand=strand, kind=kind)
                    nodes.extend(g["nodes"])
                    edges.extend(g["edges"])
                    total_nodes += g.get("total_nodes", len(g["nodes"]))
                    total_edges += g.get("total_edges", len(g["edges"]))
                return {"nodes": nodes[:limit_nodes], "edges": edges, "total_nodes": total_nodes, "total_edges": total_edges, "truncated": total_nodes > len(nodes[:limit_nodes]), "strands": []}

            g = await run_in_threadpool(_merge_kg)
        else:
            proxied = await _maybe_proxy_space(request, user, qp.get("namespace") or "", write=False)
            if proxied is not None:
                return proxied
            sp = store.require_space(user, qp.get("namespace") or "")
            g = await run_in_threadpool(sp.get_kg_graph, limit_nodes=limit_nodes, query=q, strand=strand, kind=kind)
        return JSONResponse({"ok": True, **g})

    async def kg_trace(request: Request) -> Response:
        user = _require_manager(request)
        qp = request.query_params
        proxied = await _maybe_proxy_space(request, user, qp.get("namespace") or "", write=False)
        if proxied is not None:
            return proxied
        sp = store.require_space(user, qp.get("namespace") or "")
        res = await run_in_threadpool(
            sp.trace_kg_node,
            qp.get("node_id") or "",
            depth=int(qp.get("depth") or 2),
            limit=max(10, min(300, int(qp.get("limit") or 80))),
        )
        return JSONResponse({"ok": True, **res})

    async def kg_nodes_create(request: Request) -> JSONResponse:
        user = _require_manager(request)
        body = await request.json()
        sp = store.require_space(user, str(body.get("namespace") or ""), write=True)
        try:
            node = await run_in_threadpool(
                sp.upsert_kg_node,
                kind=str(body.get("kind") or "concept"),
                label=str(body.get("label") or ""),
                strand=str(body.get("strand") or "未分类"),
                node_id=str(body.get("id") or ""),
                ref_id=str(body.get("ref_id") or ""),
            )
            return JSONResponse({"ok": True, "node": node})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kg_edges_create(request: Request) -> JSONResponse:
        user = _require_manager(request)
        body = await request.json()
        sp = store.require_space(user, str(body.get("namespace") or ""), write=True)
        try:
            edge = await run_in_threadpool(
                sp.add_kg_edge,
                src=str(body.get("src") or ""),
                dst=str(body.get("dst") or ""),
                rel=str(body.get("rel") or "CUSTOM"),
                note=str(body.get("note") or ""),
            )
            return JSONResponse({"ok": True, "edge": edge})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def kg_edge_delete(request: Request) -> JSONResponse:
        user = _require_manager(request)
        eid = request.path_params["eid"]
        ns = request.query_params.get("namespace") or ""
        if ns:
            sp = store.require_space(user, ns, write=True)
            ok = await run_in_threadpool(sp.delete_kg_edge, eid)
        else:
            def _del_any() -> bool:
                for nid in store.allowed_space_ids(user, require_write=True):
                    if store.get_space(nid).delete_kg_edge(eid):
                        return True
                return False

            ok = await run_in_threadpool(_del_any)
        return JSONResponse({"ok": ok})

    # ── MCP 统一协议端点（前端搜索台与外部 Agent 共用） ────────────────
    async def mcp_endpoint(request: Request) -> JSONResponse:
        payload = await request.json()
        user = request.state.user
        if payload.get("method") == "tools/call":
            params = payload.get("params") or {}
            tname = str(params.get("name") or "")
            args = dict(params.get("arguments") or {})
            try:
                if tname == "search_knowledge":
                    import json as _json
                    res = await _federated_search(
                        user,
                        query=str(args.get("query") or ""),
                        namespace=str(args.get("namespace") or ""),
                        all_namespaces=bool(args.get("all_namespaces", False)),
                        domains=(str(args["domain"]),) if args.get("domain") else tuple(args.get("domains") or ()),
                        limit=int(args.get("limit") or 12),
                    )
                    return JSONResponse({
                        "jsonrpc": "2.0",
                        "id": payload.get("id"),
                        "result": {
                            "content": [{"type": "text", "text": _json.dumps(res, ensure_ascii=False)}],
                            "structuredContent": res,
                        },
                    })
                if tname in ("get_knowledge", "get_evidence", "trace_relations"):
                    ns = str(args.get("namespace") or "")
                    if ns:
                        route = store.get_namespace_route(ns)
                        if route["node_id"] != "local" and route.get("node"):
                            allowed = store.allowed_space_ids(user)
                            if ns not in allowed:
                                raise PermissionDenied(f"无权访问知识库 '{ns}'")
                            if tname == "trace_relations" and user.get("role") not in ("superadmin", "admin"):
                                raise PermissionDenied("普通用户无权访问知识图谱溯源")
                            import json as _json
                            res = await cluster.call_remote_mcp_tool(
                                base_url=route["node"]["base_url"],
                                secret=route["node"]["secret"],
                                user=user,
                                tool_name=tname,
                                arguments=args,
                                timeout=store.settings.federation_timeout_sec,
                            )
                            return JSONResponse({
                                "jsonrpc": "2.0",
                                "id": payload.get("id"),
                                "result": {
                                    "content": [{"type": "text", "text": _json.dumps(res, ensure_ascii=False)}],
                                    "structuredContent": res,
                                },
                            })
            except PermissionDenied as exc:
                return JSONResponse({"jsonrpc": "2.0", "id": payload.get("id"), "error": {"code": -32003, "message": str(exc)}})
        resp = await mcp_svc.async_handle_jsonrpc(payload, user=user)
        return JSONResponse(resp)

    # ── 集群节点与空间路由管理（超级管理员专属） ───────────────────────
    async def cluster_nodes_collection(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        if request.method == "GET":
            return JSONResponse({"ok": True, "role": store.settings.role, "nodes": store.list_nodes(user)})
        body = await request.json()
        try:
            node = store.upsert_node(
                user,
                node_id=str(body.get("id") or ""),
                name=str(body.get("name") or ""),
                base_url=str(body.get("base_url") or ""),
                secret=str(body.get("secret") or ""),
                enabled=bool(body.get("enabled", True)),
            )
            return JSONResponse({"ok": True, "node": node})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def cluster_node_delete(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        try:
            ok = store.delete_node(user, request.path_params["node_id"])
            return JSONResponse({"ok": ok})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def cluster_node_probe(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        nid = request.path_params["node_id"]
        node = store.get_node_internal(nid)
        if not node:
            return JSONResponse({"ok": False, "error": "节点不存在"}, status_code=404)
        res = await cluster.probe_node(node["base_url"], secret=node["secret"], timeout=store.settings.federation_timeout_sec)
        store.update_node_health(nid, status=res.get("status") or "offline", app_version=res.get("app_version") or "")
        return JSONResponse({"ok": True, "node_id": nid, **res})

    async def namespace_routing_update(request: Request) -> JSONResponse:
        user = _require_superadmin(request)
        ns_id = request.path_params["ns_id"]
        body = await request.json()
        try:
            updated = store.update_namespace_routing(
                user,
                ns_id,
                node_id=body.get("node_id") if "node_id" in body else None,
                read_only=bool(body["read_only"]) if "read_only" in body else None,
            )
            return JSONResponse({"ok": True, "namespace": updated})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def settings_models(request: Request) -> JSONResponse:
        if request.method == "GET":
            cfg = store.get_model_config()
            cfg.pop("api_key", None)
            return JSONResponse({"ok": True, **cfg})
        body = await request.json()
        return JSONResponse({"ok": True, **(await run_in_threadpool(store.save_model_config, request.state.user, body))})

    async def settings_storage(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, **store.storage_status(request.state.user)})

    # ── 多轮检索对话（会话与消息按用户隔离，随 meta.sqlite 一同热备份） ──
    async def chat_sessions_collection(request: Request) -> JSONResponse:
        user = request.state.user
        if request.method == "GET":
            return JSONResponse({"ok": True, "sessions": await run_in_threadpool(chat_svc.list_sessions, user)})
        body = await request.json()
        return JSONResponse({"ok": True, "session": await run_in_threadpool(
            chat_svc.create_session,
            user,
            title=str(body.get("title") or ""),
            namespace=str(body.get("namespace") or ""),
            all_namespaces=bool(body.get("all_namespaces", False)),
        )})

    async def chat_suggestions(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "prompts": await run_in_threadpool(store.chat_suggestions, request.state.user)})

    async def chat_session_detail(request: Request) -> JSONResponse:
        ok = await run_in_threadpool(chat_svc.delete_session, request.state.user, request.path_params["sid"])
        return JSONResponse({"ok": ok})

    async def chat_session_messages(request: Request) -> JSONResponse:
        user = request.state.user
        sid = request.path_params["sid"]
        if request.method == "GET":
            try:
                return JSONResponse({"ok": True, "messages": await run_in_threadpool(chat_svc.list_messages, user, sid)})
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        body = await request.json()
        try:
            # 用户点「停止」即断开请求：取消生成，这一轮不落库（输入框恢复原问题）
            turn, gone = await run_until_client_gone(
                request,
                chat_svc.compute(
                    user,
                    sid,
                    text=str(body.get("text") or ""),
                    namespace=str(body.get("namespace") or ""),
                    all_namespaces=bool(body.get("all_namespaces", False)),
                    local_only=bool(body.get("local_only", True)),
                    limit=int(body.get("limit") or 10),
                ),
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if gone:
            return JSONResponse({"ok": False, "error": "客户端已取消，本轮未保存"}, status_code=499)
        saved = await run_in_threadpool(chat_svc.save, user, turn)
        return JSONResponse({"ok": True, "saved": saved is not None, **(saved or {})})

    app = Starlette(
        routes=[
            Route("/", index_page),
            Route("/kg.js", _asset("kg.js", "application/javascript")),
            Route("/md.js", _asset("md.js", "application/javascript")),
            Route("/md.css", _asset("md.css", "text/css")),
            Route("/logo.svg", _asset("logo.svg", "image/svg+xml")),
            Route("/__log", runtime_log, methods=["POST"]),
            Route("/api/v1/health", health),
            Route("/api/v1/auth/status", auth_status),
            Route("/api/v1/auth/login", auth_login, methods=["POST"]),
            Route("/api/v1/auth/logout", auth_logout, methods=["POST"]),
            Route("/api/v1/auth/me", auth_me, methods=["GET", "PUT"]),
            Route("/api/v1/settings/auth", settings_auth, methods=["GET", "PUT"]),
            Route("/api/v1/users", users_collection, methods=["GET", "POST"]),
            Route("/api/v1/users/{uid}", user_detail, methods=["PUT", "DELETE"]),
            Route("/api/v1/kb/namespaces", namespaces_collection, methods=["GET", "POST"]),
            Route("/api/v1/kb/namespaces/{ns_id}", namespace_delete, methods=["DELETE"]),
            Route("/api/v1/kb/peek", kb_peek, methods=["POST"]),
            Route("/api/v1/kb/import", kb_import, methods=["POST"]),
            Route("/api/v1/kb/import_url", kb_import_url, methods=["POST"]),
            Route("/api/v1/kb/submissions", kb_submissions_list, methods=["GET"]),
            Route("/api/v1/kb/submissions/batch", kb_submissions_batch, methods=["POST"]),
            Route("/api/v1/kb/spaces/{ns_id}/sync", kb_space_sync_config, methods=["GET", "PUT"]),
            Route("/api/v1/kb/spaces/{ns_id}/sync/run", kb_space_sync_run, methods=["POST"]),
            Route("/api/v1/kb/submissions/{sub_id}/approve", kb_submission_approve, methods=["POST"]),
            Route("/api/v1/kb/submissions/{sub_id}/reject", kb_submission_reject, methods=["POST"]),
            Route("/api/v1/kb/docs", kb_docs_list, methods=["GET"]),
            Route("/api/v1/kb/docs/{doc_id}", kb_doc_detail, methods=["GET", "PATCH", "DELETE"]),
            Route("/api/v1/kb/docs/{doc_id}/pages/{page_no:int}/image", kb_doc_page_image),
            Route("/api/v1/kb/docs/{doc_id}/pages/{page_no:int}/crop", kb_doc_page_crop),
            Route("/api/v1/kb/docs/{doc_id}/ocr", kb_doc_ocr, methods=["POST"]),
            Route("/api/v1/search/query", search_query, methods=["POST"]),
            Route("/api/v1/search/plugins", search_plugins_status, methods=["GET"]),
            Route("/api/v1/search/plugins/reindex", search_reindex, methods=["POST"]),
            Route("/api/v1/qa/ask", qa_ask, methods=["POST"]),
            Route("/api/v1/kg/graph", kg_graph, methods=["GET"]),
            Route("/api/v1/kg/trace", kg_trace, methods=["GET"]),
            Route("/api/v1/kg/nodes", kg_nodes_create, methods=["POST"]),
            Route("/api/v1/kg/edges", kg_edges_create, methods=["POST"]),
            Route("/api/v1/kg/edges/{eid}", kg_edge_delete, methods=["DELETE"]),
            Route("/api/v1/mcp", mcp_endpoint, methods=["POST"]),
            Route("/api/v1/chat/sessions", chat_sessions_collection, methods=["GET", "POST"]),
            Route("/api/v1/chat/suggestions", chat_suggestions, methods=["GET"]),
            Route("/api/v1/chat/sessions/{sid}", chat_session_detail, methods=["DELETE"]),
            Route("/api/v1/chat/sessions/{sid}/messages", chat_session_messages, methods=["GET", "POST"]),
            Route("/api/v1/kb/jobs", kb_jobs_list, methods=["GET"]),
            Route("/api/v1/kb/jobs/{job_id}", kb_job_detail, methods=["GET"]),
            Route("/api/v1/admin/backup", admin_backup, methods=["POST"]),
            Route("/api/v1/cluster/nodes", cluster_nodes_collection, methods=["GET", "POST"]),
            Route("/api/v1/cluster/nodes/{node_id}", cluster_node_delete, methods=["DELETE"]),
            Route("/api/v1/cluster/nodes/{node_id}/probe", cluster_node_probe, methods=["POST"]),
            Route("/api/v1/kb/namespaces/{ns_id}/routing", namespace_routing_update, methods=["PATCH"]),
            Route("/api/v1/settings/models", settings_models, methods=["GET", "PUT"]),
            Route("/api/v1/settings/storage", settings_storage, methods=["GET"]),
        ],
        exception_handlers={PermissionDenied: _on_permission_denied},
    )
    if (fe_dir / "vendor").is_dir():
        app.mount("/vendor", StaticFiles(directory=fe_dir / "vendor"), name="vendor")  # 本地第三方资源（KaTeX），不走 CDN
    app.state.store = store
    app.state.mcp = mcp_svc
    app.state.chat = chat_svc
    app.add_middleware(
        UnifiedAccessMiddleware,
        store_getter=lambda: app.state.store,
        force_auth=force_auth,
        trust_proxy=trust_proxy,
    )
    app.add_middleware(DisconnectProbeMiddleware)  # 最后添加 = 最外层，才能看到原始的断连消息
    return app
