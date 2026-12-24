"""跨模块共享表 DDL 统一注册与幂等初始化入口。"""

from __future__ import annotations

import re
import sqlite3
import uuid
from typing import Callable

SchemaMigrator = Callable[[sqlite3.Connection], None]

_SHARED_MIGRATORS: dict[str, SchemaMigrator] = {}
_TRIGGER_TARGETS: dict[str, tuple[str, str]] = {
    "items": ("'item:' || ", "id"),
    "item_revisions": ("'item:' || ", "item_id"),
    "item_topics": ("'item:' || ", "item_id"),
    "library_curation": ("'item:' || ", "item_id"),
    "knowledge_pages": ("'page:' || ", "id"),
    "knowledge_revisions": ("'page:' || ", "page_id"),
    "reading_item_sources": ("'report:' || ", "item_id"),
    "reading_item_external_revisions": ("'report:' || ", "item_id"),
    "reading_source_revisions": ("", "'report:*'"),
    "external_reading_reports": ("", "'report:*'"),
    "reading_reports": ("", "'report:*'"),
    "indexed_docs": ("", "doc_key"),
}


def register_shared_schema(name: str, migrator: SchemaMigrator) -> None:
    """注册跨模块共享表迁移器（按名称幂等覆盖，保持注册顺序）。"""
    clean = name.strip()
    if not clean:
        raise ValueError("shared schema name must be non-empty")
    _SHARED_MIGRATORS[clean] = migrator


def ensure_shared_schema(db: sqlite3.Connection) -> list[str]:
    """确保所有已注册的跨模块共享表均已创建，返回已执行的注册项名称列表。"""
    applied: list[str] = []
    for name, migrator in list(_SHARED_MIGRATORS.items()):
        migrator(db)
        applied.append(name)
    return applied


def _ensure_changelog_tables(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS search_generation (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)")
    db.execute("INSERT OR IGNORE INTO search_generation VALUES (1, 0)")
    db.execute("CREATE TABLE IF NOT EXISTS workspace_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("INSERT OR IGNORE INTO workspace_meta(key, value) VALUES ('workspace_epoch', ?)", (uuid.uuid4().hex,))
    db.execute(
        """CREATE TABLE IF NOT EXISTS search_changelog (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_key TEXT NOT NULL,
            op TEXT NOT NULL CHECK(op IN ('upsert','delete'))
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS search_changelog_doc_seq ON search_changelog(doc_key, seq)")


def get_workspace_epoch(db: sqlite3.Connection) -> str:
    """读取当前库实例代际标识（区分恢复旧备份后的序列重置）。"""
    try:
        row = db.execute("SELECT value FROM workspace_meta WHERE key='workspace_epoch'").fetchone()
    except sqlite3.OperationalError:
        return ""
    return str(row[0]) if row else ""


def record_search_change(db: sqlite3.Connection, doc_key: str, op: str = "upsert") -> None:
    """记录单文档检索变更事件并推进全局 generation。"""
    _ensure_changelog_tables(db)
    clean_op = "delete" if op == "delete" else "upsert"
    db.execute("UPDATE search_generation SET version=version+1 WHERE id=1")
    db.execute("INSERT INTO search_changelog(doc_key, op) VALUES (?,?)", (doc_key, clean_op))


def _trigger_doc_expr(db: sqlite3.Connection, table: str, ref: str) -> str:
    if table in _TRIGGER_TARGETS:
        prefix, col = _TRIGGER_TARGETS[table]
        return col if col.startswith("'") else f"{prefix}{ref}.{col}"
    cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if "doc_key" in cols:
        return f"{ref}.doc_key"
    if "item_id" in cols:
        return f"'item:' || {ref}.item_id"
    if "page_id" in cols:
        return f"'page:' || {ref}.page_id"
    return "'*'"


def _report_change_select(table: str, ref: str, available: set[str]) -> str:
    parts: list[str] = []
    if table == "external_reading_reports":
        parts.append(f"SELECT id AS item_id FROM items WHERE substr({ref}.revision,1,9)='original:' AND source_hash=substr({ref}.revision,10)")
        if "reading_item_external_revisions" in available:
            parts.append(f"SELECT item_id FROM reading_item_external_revisions WHERE external_revision={ref}.revision")
        if "reading_item_sources" in available:
            parts.append(f"SELECT item_id FROM reading_item_sources WHERE substr({ref}.revision,1,7)='source:' AND source_id=substr({ref}.revision,8)")
            parts.append(f"SELECT item_id FROM reading_item_sources WHERE substr({ref}.revision,1,9)='original:' AND item_source_hash=substr({ref}.revision,10)")
        if "reading_source_revisions" in available:
            parts.append(f"SELECT i.id AS item_id FROM items i JOIN item_revisions ir ON ir.revision_id=i.revision_id JOIN reading_source_revisions rs ON rs.source_hash=i.source_hash AND rs.text_hash=ir.text_hash WHERE substr({ref}.revision,1,7)='source:' AND rs.id=substr({ref}.revision,8)")
    else:
        source = f"{ref}.source_id" if table == "reading_reports" else f"{ref}.id"
        if "reading_item_sources" in available:
            parts.append(f"SELECT item_id FROM reading_item_sources WHERE source_id={source}")
        if table == "reading_source_revisions":
            parts.append(f"SELECT i.id AS item_id FROM items i JOIN item_revisions ir ON ir.revision_id=i.revision_id WHERE i.source_hash={ref}.source_hash AND ir.text_hash={ref}.text_hash")
        elif "reading_source_revisions" in available:
            parts.append(f"SELECT i.id AS item_id FROM items i JOIN item_revisions ir ON ir.revision_id=i.revision_id JOIN reading_source_revisions rs ON rs.source_hash=i.source_hash AND rs.text_hash=ir.text_hash WHERE rs.id={source}")
    return " UNION ".join(
        sql for sql in parts
        if set(re.findall(r"(?:FROM|JOIN)\s+(\w+)", sql)).issubset(available)
    )


def track_search_changes(db: sqlite3.Connection, *tables: str) -> None:
    """原事务内记录定点变更；模块建表时同步升级依赖映射与历史触发器。"""
    _ensure_changelog_tables(db)
    if any(not table.isidentifier() for table in tables):
        raise ValueError("invalid table name")
    available = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    tracked = (set(tables) | set(_TRIGGER_TARGETS)) & available
    signature = "search-doc-v4:" + ",".join(sorted(available & set(_TRIGGER_TARGETS)))
    indirect = {"reading_reports", "external_reading_reports", "reading_source_revisions"}
    for table in sorted(tracked):
        for op in ("INSERT", "UPDATE", "DELETE"):
            trg_name = f"search_{table}_{op}"
            existing = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (trg_name,)).fetchone()
            if existing and signature in str(existing[0] or ""):
                continue
            statements: list[str] = []
            refs = ("OLD", "NEW") if op == "UPDATE" else ("OLD" if op == "DELETE" else "NEW",)
            for ref in refs:
                if table in indirect:
                    select = _report_change_select(table, ref, available)
                    if select:
                        statements.append(f"INSERT INTO search_changelog(doc_key, op) SELECT 'report:' || item_id, 'upsert' FROM ({select});")
                else:
                    doc_expr = _trigger_doc_expr(db, table, ref)
                    log_op = "delete" if op == "DELETE" and table in {"items", "knowledge_pages"} else "upsert"
                    statements.append(f"INSERT INTO search_changelog(doc_key, op) VALUES ({doc_expr}, '{log_op}');")
            db.execute(f"DROP TRIGGER IF EXISTS {trg_name}")
            db.execute(f"""CREATE TRIGGER {trg_name} AFTER {op} ON {table}
                BEGIN
                    -- {signature}
                    UPDATE search_generation SET version=version+1 WHERE id=1;
                    {''.join(statements)}
                END""")


def _ensure_workspace_settings(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS workspace_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            revision_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )


def _ensure_paper_downloads(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS paper_downloads (
            candidate_id TEXT PRIMARY KEY REFERENCES feed_candidates(id) ON DELETE CASCADE,
            source_hash TEXT NOT NULL,
            item_id TEXT REFERENCES items(id) ON DELETE SET NULL
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS paper_downloads_item ON paper_downloads(item_id)")


def _ensure_item_topics(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS item_topics (
            item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            topic TEXT NOT NULL,
            is_primary INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            PRIMARY KEY (item_id, topic)
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS item_topics_topic ON item_topics(topic, item_id)")


# 专题清单兼「专题→领域」绑定：领域只在任务画像里定义，专题必须挂在某个领域下。
def _ensure_library_topics(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS library_topics (
            topic TEXT PRIMARY KEY,
            domain TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )


register_shared_schema("workspace_settings", _ensure_workspace_settings)
register_shared_schema("paper_downloads", _ensure_paper_downloads)
register_shared_schema("item_topics", _ensure_item_topics)
register_shared_schema("library_topics", _ensure_library_topics)
