"""寻知 Luma 只读 MCP 服务：8 个标准原语（含 search_knowledge / ask_knowledge / trace_relations），供前端检索台与外部 Agent 统一调用。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from backends import APP_VERSION
from kb_store import PermissionDenied, PureKBStore
from qa import answer_with_citations

MCP_TOOLS = [
    {
        "name": "search_knowledge",
        "description": "检索当前用户有权访问的本地知识库片段，支持知识空间（namespace）与领域（domain）过滤，返回原文行号与原件页码。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "namespace": {"type": "string"},
                "all_namespaces": {"type": "boolean", "default": False},
                "domain": {"type": "string"},
                "domains": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "ask_knowledge",
        "description": "基于当前用户有权访问的知识库检索片段执行有据问答（无大模型配置时自动降级为 0 Token 原文引用聚合）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "namespace": {"type": "string"},
                "all_namespaces": {"type": "boolean", "default": False},
                "domain": {"type": "string"},
                "limit": {"type": "integer", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_knowledge",
        "description": "读取指定文档完整正文、元信息、自动相似文档与显式上下游关系（仅限有权访问的知识空间）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "revision": {"type": "integer", "minimum": 1, "description": "可选，按历史版本读取正文快照"},
                "namespace": {"type": "string"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "get_evidence",
        "description": "根据文档 ID 获取原件页图索引、OCR 引擎状态与字符偏移范围。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "evidence_id": {"type": "string"},
                "namespace": {"type": "string"},
            },
            "required": ["evidence_id"],
        },
    },
    {
        "name": "list_changes",
        "description": "按游标读取指定知识空间的增量变更流（seq 递增）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_cursor": {"type": "integer", "default": 0},
                "namespace": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "get_domain_brief",
        "description": "获取指定空间与领域最近更新的文档摘要清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string"},
                "namespace": {"type": "string"},
                "max_items": {"type": "integer", "default": 8},
            },
            "required": ["domain"],
        },
    },
    {
        "name": "verify_statement",
        "description": "基于当前用户有权访问的知识库检索证据核验给定陈述（supported / unknown）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statement": {"type": "string"},
                "namespace": {"type": "string"},
                "all_namespaces": {"type": "boolean", "default": False},
                "domain": {"type": "string"},
            },
            "required": ["statement"],
        },
    },
    {
        "name": "trace_relations",
        "description": "沿显式有向语义图谱双向溯源指定节点（doc:<id> / cpt:<id> / dom:<ns>:<name>）的前置依赖与后续演进。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "namespace": {"type": "string"},
                "depth": {"type": "integer", "default": 2},
            },
            "required": ["node_id"],
        },
    },
]


class PureKBMCPService:
    """实现 MCP 2024-11-05 JSON-RPC 2.0 协议的只读知识库服务（按用户 RBAC 强制隔离）。"""

    def __init__(self, store: PureKBStore) -> None:
        self.store = store

    def call_tool(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        user: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        actor = user or self.store.get_default_admin()
        a = args or {}
        ns = str(a.get("namespace") or "")

        if name == "search_knowledge":
            domains = [str(a["domain"])] if a.get("domain") else None
            return self.store.search(
                actor,
                str(a.get("query") or ""),
                namespace=ns,
                all_namespaces=bool(a.get("all_namespaces", False)),
                domains=domains or a.get("domains"),
                limit=int(a.get("limit") or 10),
            )
        if name == "ask_knowledge":
            domains = [str(a["domain"])] if a.get("domain") else None
            return asyncio.run(
                answer_with_citations(
                    self.store,
                    actor,
                    query=str(a.get("query") or ""),
                    namespace=ns,
                    all_namespaces=bool(a.get("all_namespaces", False)),
                    domains=domains,
                    limit=int(a.get("limit") or 8),
                )
            )
        if name == "get_knowledge":
            doc_id = str(a.get("id") or "").removeprefix("doc:")
            sp = self.store.resolve_doc_space(actor, doc_id, namespace=ns)
            if not sp:
                return {"error": "文档不存在或无访问权限"}
            doc = sp.get_document(doc_id, revision=a.get("revision"))
            return doc if doc else {"error": "文档不存在"}
        if name == "get_evidence":
            doc_id = str(a.get("evidence_id") or "").removeprefix("doc:")
            sp = self.store.resolve_doc_space(actor, doc_id, namespace=ns)
            if not sp:
                return {"error": "证据文档不存在或无访问权限"}
            doc = sp.get_document(doc_id, include_text=False)
            if not doc:
                return {"error": "证据文档不存在"}
            return {
                "doc_id": doc["id"],
                "namespace": doc["namespace"],
                "title": doc["title"],
                "file_name": doc["file_name"],
                "content_hash": doc["content_hash"],
                "page_count": doc["page_count"],
                "revision": doc["revision"],
                "extraction_status": doc["extraction_status"],
                "ocr_engines": doc["ocr_engines"],
                "pages": doc["pages"],
            }
        if name == "list_changes":
            sp = self.store.require_space(actor, ns)
            return sp.list_changes(
                since_cursor=int(a.get("since_cursor") or 0),
                limit=int(a.get("limit") or 20),
            )
        if name == "get_domain_brief":
            sp = self.store.require_space(actor, ns)
            docs = sp.list_documents(
                domain=str(a.get("domain") or ""),
                limit=int(a.get("max_items") or 8),
            )
            return {"namespace": sp.namespace, "domain": a.get("domain"), "count": len(docs), "items": docs}
        if name == "verify_statement":
            stmt = str(a.get("statement") or "").strip()
            domains = [str(a["domain"])] if a.get("domain") else None
            res = self.store.search(
                actor,
                stmt,
                namespace=ns,
                all_namespaces=bool(a.get("all_namespaces", False)),
                domains=domains,
                limit=5,
            )
            hits = res["hits"]
            verdict = "supported" if (hits and hits[0]["score"] >= 0.25) else "unknown"
            return {"statement": stmt, "verdict": verdict, "evidence": hits[:3]}
        if name == "trace_relations":
            if actor.get("role") not in ("superadmin", "admin"):
                raise PermissionDenied("普通用户无权访问语义图谱")
            sp = self.store.require_space(actor, ns)
            return sp.trace_kg_node(
                str(a.get("node_id") or ""),
                depth=int(a.get("depth") or 2),
            )
        raise KeyError(f"未知 MCP 工具: {name}")

    async def async_handle_jsonrpc(self, payload: dict[str, Any], *, user: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") or {}
        actor = user or self.store.get_default_admin()
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "luma", "version": APP_VERSION},
                    "capabilities": {"tools": {}},
                }
            elif method == "tools/list":
                result = {"tools": MCP_TOOLS}
            elif method == "tools/call":
                tname = str(params.get("name") or "")
                targs = params.get("arguments") or {}
                if tname == "ask_knowledge":
                    domains = [str(targs["domain"])] if targs.get("domain") else None
                    out = await answer_with_citations(
                        self.store,
                        actor,
                        query=str(targs.get("query") or ""),
                        namespace=str(targs.get("namespace") or ""),
                        all_namespaces=bool(targs.get("all_namespaces", False)),
                        domains=domains,
                        limit=int(targs.get("limit") or 8),
                    )
                else:
                    out = await asyncio.to_thread(self.call_tool, tname, targs, user=actor)
                result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "structuredContent": out}
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except PermissionDenied as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32003, "message": str(exc)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

    def handle_jsonrpc(self, payload: dict[str, Any], *, user: dict[str, Any] | None = None) -> dict[str, Any]:
        return asyncio.run(self.async_handle_jsonrpc(payload, user=user))


def _resolve_stdio_user(store: PureKBStore) -> dict[str, Any]:
    token = (os.environ.get("LUMA_MCP_TOKEN") or "").strip()
    if token:
        u = store.verify_mcp_bearer(token)
        if u:
            return u
    uname = (os.environ.get("LUMA_USER") or "").strip()
    if uname:
        for u in store.list_users():
            if u["username"] == uname and not u["disabled"]:
                return u
    return store.get_default_admin()


def main() -> None:
    data_dir = Path(os.environ.get("LUMA_DATA") or str(Path.home() / ".luma"))
    store = PureKBStore(data_dir)
    svc = PureKBMCPService(store)
    stdio_user = _resolve_stdio_user(store)
    for line in sys.stdin:
        s = line.strip()
        if not s:
            continue
        try:
            req = json.loads(s)
        except Exception:
            continue
        if req.get("method") == "notifications/initialized":
            continue
        resp = svc.handle_jsonrpc(req, user=stdio_user)
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
