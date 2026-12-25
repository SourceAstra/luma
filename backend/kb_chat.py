"""多轮检索对话：会话与消息按用户隔离持久化；回答走与 MCP search_knowledge / ask_knowledge 同一套内核。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from kb_store import PermissionDenied, PureKBStore, _new_id, _now
from qa import answer_with_citations

NEW_CHAT_ID = "new"  # 保留 id：向它发消息即自动新建会话
UNTITLED_PREFIX = "新对话"
HISTORY_MESSAGES = 8  # 有据问答带给模型的最近消息数（用户与助手各算一条）
MAX_QUESTION_CHARS = 4000
DEFAULT_DOMAIN = "未分类"
# 落库的引用字段：只存定位与展示所需，不存页图 URL 等可派生字段
_CITATION_FIELDS = (
    "doc_id", "namespace", "revision", "title", "domain", "section_path", "excerpt", "score",
    "page_no", "bbox", "char_start", "char_end", "start_line", "end_line",
)
_CITE_RE = re.compile(r"(?<!\[)\[([1-9]\d{0,2})\](?!\]|\()")

SearchFn = Callable[..., Awaitable[dict[str, Any]]]  # (user, *, query, namespace, all_namespaces, limit) -> {"hits": [...]}


def _snippet(excerpt: str, limit: int = 180) -> str:
    """命中片段取自原文：Markdown 链接/图片降为纯文字后再截断，避免把截断在语法中间的 ](http…) 露给用户。"""
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", excerpt or "")
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return " ".join(text.split())[:limit]


def _local_reply(hits: list[dict[str, Any]]) -> str:
    """0 Token 本地模式的回答正文：逐条列出原文片段，编号即引用角标。"""
    if not hits:
        return "当前有权限检索的知识库中未找到与该问题直接相关的片段。"
    lines = [f"从已授权知识库检索到 **{len(hits)}** 条高相关原文片段（0 Token 本地检索）：", ""]
    for i, h in enumerate(hits, 1):
        loc = f"第 {h['page_no']} 页" if h.get("page_no") else f"L{h['start_line']}-{h['end_line']}"
        domain = str(h.get("domain") or "")  # 默认领域「未分类」对每条命中都一样，不写进回答
        lines.append(f"- [{i}] **《{h['title']}》**（{' · '.join([x for x in (domain, loc) if x and x != DEFAULT_DOMAIN])}）：{_snippet(h.get('excerpt'))}")
    lines += ["", "> 点击编号或右侧「参考来源」可定位原文；需要综合归纳请切换到「有据问答」。"]
    return "\n".join(lines)


def _message_view(row: Any, allowed: list[str]) -> dict[str, Any]:
    """历史消息视图；引用只放行用户此刻仍有权限的空间（授权可能事后被收回）。"""
    try:
        raw = json.loads(row["citations_json"] or "[]")
    except (TypeError, ValueError):
        raw = []
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "role": row["role"],
        "content": row["content"],
        "citations": [c for c in raw if isinstance(c, dict) and c.get("namespace") in allowed] if isinstance(raw, list) else [],
        "mode": row["mode"] or "",
        "duration_ms": int(row["duration_ms"] or 0),
        "created_at": row["created_at"],
    }


def _session_view(row: Any, allowed: list[str]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "namespace": row["namespace"] or "",
        "all_namespaces": bool(row["all_namespaces"]),
        "message_count": int(row["msg_count"] or 0),
        "accessible": bool(row["all_namespaces"]) or str(row["namespace"]) in allowed,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ChatService:
    """会话式检索：一轮 = 用户提问 + 助手回答（附引用）。compute 不落库不持锁，save 才写入，客户端取消即不留痕。"""

    def __init__(self, store: PureKBStore, *, search_fn: SearchFn | None = None) -> None:
        self.store = store
        self._search = search_fn

    async def _search_hits(self, user: dict[str, Any], query: str, **kw: Any) -> list[dict[str, Any]]:
        if self._search is not None:
            return list((await self._search(user, query=query, **kw))["hits"])
        return (await asyncio.to_thread(self.store.search, user, query, **kw))["hits"]

    def _allowed(self, user: dict[str, Any]) -> list[str]:
        allowed = self.store.allowed_space_ids(user)
        if not allowed:
            raise PermissionDenied("当前账号尚未分配任何可访问的知识库，请联系管理员授权")
        return allowed

    # ── 会话与历史 ──────────────────────────────────────────────────
    def list_sessions(self, user: dict[str, Any], *, limit: int = 50) -> list[dict[str, Any]]:
        allowed = self._allowed(user)
        with self.store.connect_meta() as db:
            rows = db.execute(
                """SELECT s.*, (SELECT COUNT(*) FROM chat_messages m WHERE m.session_id=s.id) AS msg_count
                   FROM chat_sessions s WHERE user_id=? ORDER BY updated_at DESC, created_at DESC LIMIT ?""",
                (user["id"], max(1, min(100, int(limit)))),
            ).fetchall()
        return [_session_view(r, allowed) for r in rows]

    def create_session(self, user: dict[str, Any], *, title: str = "", namespace: str = "", all_namespaces: bool = False) -> dict[str, Any]:
        allowed = self._allowed(user)
        ns = (namespace or "").strip()
        if not all_namespaces and ns not in allowed:
            ns = allowed[0]
        now = _now()
        sid = _new_id("chat_")
        with self.store.connect_meta(write=True) as db:
            db.execute(
                "INSERT INTO chat_sessions(id, user_id, title, namespace, all_namespaces, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (sid, user["id"], (title or "").strip()[:80] or f"{UNTITLED_PREFIX} {now[11:16]}", ns, 1 if all_namespaces else 0, now, now),
            )
            row = db.execute("SELECT s.*, 0 AS msg_count FROM chat_sessions s WHERE s.id=?", (sid,)).fetchone()
        return _session_view(row, allowed)

    def delete_session(self, user: dict[str, Any], sid: str) -> bool:
        with self.store.connect_meta(write=True) as db:
            cur = db.execute("DELETE FROM chat_sessions WHERE id=? AND user_id=?", (sid, user["id"]))
        return cur.rowcount > 0

    def list_messages(self, user: dict[str, Any], sid: str) -> list[dict[str, Any]]:
        allowed = self._allowed(user)
        with self.store.connect_meta() as db:
            sess = db.execute("SELECT namespace, all_namespaces FROM chat_sessions WHERE id=? AND user_id=?", (sid, user["id"])).fetchone()
            if sess is None:
                raise ValueError("对话不存在或已删除")
            if not sess["all_namespaces"] and str(sess["namespace"]) not in allowed:
                raise PermissionDenied("该对话关联的知识库已无权访问")
            rows = db.execute("SELECT * FROM chat_messages WHERE session_id=? ORDER BY rowid", (sid,)).fetchall()
        return [_message_view(r, allowed) for r in rows]

    # ── 一轮问答 ────────────────────────────────────────────────────
    async def compute(
        self,
        user: dict[str, Any],
        sid: str,
        *,
        text: str,
        namespace: str = "",
        all_namespaces: bool = False,
        local_only: bool = True,
        limit: int = 10,
    ) -> dict[str, Any]:
        """算出一轮回答但不落库（模型调用期间不持有任何数据库写锁）。"""
        query = (text or "").strip()
        if not query or len(query) > MAX_QUESTION_CHARS:
            raise ValueError(f"请输入 1-{MAX_QUESTION_CHARS} 字符的提问内容")
        allowed = self._allowed(user)
        all_ns = bool(all_namespaces)
        ns = (namespace or "").strip()
        if not all_ns and ns not in allowed:
            ns = allowed[0]
        is_new = sid == NEW_CHAT_ID
        with self.store.connect_meta() as db:
            sess = None if is_new else db.execute(
                "SELECT title FROM chat_sessions WHERE id=? AND user_id=?", (sid, user["id"])
            ).fetchone()
            if not is_new and sess is None:
                raise ValueError("对话不存在或已删除")
            history = [] if sess is None else [
                dict(r) for r in db.execute(
                    "SELECT role, content FROM chat_messages WHERE session_id=? ORDER BY rowid DESC LIMIT ?",
                    (sid, HISTORY_MESSAGES),
                ).fetchall()
            ][::-1]
        old_title = str(sess["title"]) if sess is not None else ""
        # 首问即标题；用户自己起的名字（非「新对话」前缀）保留
        title = query[:28] if (not history and (not old_title or old_title.startswith(UNTITLED_PREFIX))) else old_title

        t0 = time.perf_counter()
        scope = {"namespace": ns, "all_namespaces": all_ns, "limit": max(1, min(50, int(limit)))}
        if local_only:
            hits = await self._search_hits(user, query, **scope)
            answer, mode = _local_reply(hits), "local_search"
        else:
            res = await answer_with_citations(self.store, user, query=query, history=history, **scope)
            answer, hits, mode = res["answer"], res["citations"], res["mode"]
        duration_ms = round((time.perf_counter() - t0) * 1000)

        cited = {int(n) for n in _CITE_RE.findall(answer)}
        citations = [{"index": i, "cited": i in cited, **{k: h.get(k) for k in _CITATION_FIELDS}} for i, h in enumerate(hits, 1)]
        now = _now()
        sid = _new_id("chat_") if is_new else sid
        return {
            "session_id": sid,
            "is_new": is_new,
            "title": title,
            "namespace": ns,
            "all_namespaces": all_ns,
            "user_message": {"id": _new_id("msg_"), "session_id": sid, "role": "user", "content": query, "citations": [], "mode": "", "duration_ms": 0, "created_at": now},
            "assistant_message": {"id": _new_id("msg_"), "session_id": sid, "role": "assistant", "content": answer, "citations": citations, "mode": mode, "duration_ms": duration_ms, "created_at": now},
        }

    def save(self, user: dict[str, Any], turn: dict[str, Any]) -> dict[str, Any] | None:
        """落库一轮问答；会话在生成期间被删除则返回 None（这一轮不留痕）。"""
        sid, now = turn["session_id"], _now()
        with self.store.connect_meta(write=True) as db:
            exists = db.execute("SELECT 1 FROM chat_sessions WHERE id=?", (sid,)).fetchone()
            if not exists and not turn["is_new"]:
                return None
            if exists:
                db.execute(
                    "UPDATE chat_sessions SET title=?, namespace=?, all_namespaces=?, updated_at=? WHERE id=?",
                    (turn["title"], turn["namespace"], 1 if turn["all_namespaces"] else 0, now, sid),
                )
            else:
                db.execute(
                    "INSERT INTO chat_sessions(id, user_id, title, namespace, all_namespaces, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (sid, user["id"], turn["title"], turn["namespace"], 1 if turn["all_namespaces"] else 0, now, now),
                )
            db.executemany(
                "INSERT INTO chat_messages(id, session_id, role, content, citations_json, mode, duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?)",
                [
                    (m["id"], sid, m["role"], m["content"], json.dumps(m["citations"], ensure_ascii=False), m["mode"], m["duration_ms"], now)
                    for m in (turn["user_message"], turn["assistant_message"])
                ],
            )
            row = db.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM chat_messages m WHERE m.session_id=s.id) AS msg_count FROM chat_sessions s WHERE s.id=?",
                (sid,),
            ).fetchone()
        return {"session": _session_view(row, self._allowed(user)), "user_message": turn["user_message"], "assistant_message": turn["assistant_message"]}
