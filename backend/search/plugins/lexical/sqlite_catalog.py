"""独立可再生索引库 search_index.db 元数据与定位存储层（不存正文副本，10W 篇约 1.2-1.5GB）。"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from core.schema import track_search_changes
from search.port import ChunkSpec, IndexDocument, WeightedConcept
from search.primitives import norm_title_key

SUPPORTS_CONTENTLESS_DELETE = sqlite3.sqlite_version_info >= (3, 43, 0)
SCHEMA_VERSION = "2"
_DERIVED_TABLES = (
    "doc_vectors",
    "chunk_vectors",
    "doc_relations",
    "topic_cluster_cache",
    "doc_key_concepts",
    "doc_concepts",
    "concept_stats",
    "chunk_fts",
    "chunks",
    "doc_fts",
    "doc_domains",
    "indexed_docs",
)
PRIMARY_DOMAIN_SQL = (  # 强制走 doc_key 索引：主键是 (namespace, domain, doc_key)，按主键前缀查会退化成逐行扫描
    "(SELECT domain FROM doc_domains dd INDEXED BY idx_doc_domains_doc "
    "WHERE dd.doc_key=d.doc_key AND dd.namespace=d.namespace ORDER BY domain LIMIT 1)"
)


from core.primitives import now_iso as _now


class SqliteCatalogStore:
    """独占管理 search_index.db 的连接、Pragma、不变 Schema 与基础元数据操作。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._write_lock = threading.RLock()
        self._opened = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA mmap_size=268435456")
        conn.execute("PRAGMA cache_size=-65536")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._opened:
            self.open()
        if write:
            with self._write_lock:
                conn = self._connect()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
        else:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def open(self) -> None:
        with self._write_lock:
            if self._opened and self.db_path.exists():
                return
            conn = self._connect()
            try:
                has_meta = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_meta'"
                ).fetchone()
                cur_ver = ""
                if has_meta:
                    vrow = conn.execute(
                        "SELECT value FROM index_meta WHERE key='schema_version'"
                    ).fetchone()
                    cur_ver = str(vrow["value"]) if vrow else ""
                if cur_ver and cur_ver != SCHEMA_VERSION:
                    for tbl in _DERIVED_TABLES:
                        conn.execute(f"DROP TABLE IF EXISTS {tbl}")
                    conn.execute("DELETE FROM index_meta WHERE key IN ('schema_version', 'index_fingerprint', 'index_signature', 'last_synced_seq', 'workspace_epoch')")
                    conn.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('backfill_status', 'pending')")
                fts_opts = (
                    "content='', contentless_delete=1, tokenize='unicode61'"
                    if SUPPORTS_CONTENTLESS_DELETE
                    else "tokenize='unicode61'"
                )
                conn.executescript(
                    f"""
                    CREATE TABLE IF NOT EXISTS indexed_docs (
                        doc_rowid       INTEGER PRIMARY KEY AUTOINCREMENT,
                        doc_key         TEXT NOT NULL UNIQUE,
                        work_key        TEXT NOT NULL,
                        namespace       TEXT NOT NULL DEFAULT 'default',
                        source_type     TEXT NOT NULL,
                        source_id       TEXT NOT NULL,
                        source_item_id  TEXT NOT NULL DEFAULT '',
                        revision_id     TEXT NOT NULL,
                        text_hash       TEXT NOT NULL DEFAULT '',
                        disposition     TEXT NOT NULL DEFAULT 'keep',
                        trust_tier      TEXT NOT NULL DEFAULT 'archived_vault',
                        visibility      TEXT NOT NULL DEFAULT 'local_only',
                        acl_json        TEXT NOT NULL DEFAULT '[]',
                        knowledge_delta TEXT NOT NULL DEFAULT '',
                        title           TEXT NOT NULL,
                        norm_title_key  TEXT NOT NULL DEFAULT '',
                        summary         TEXT NOT NULL DEFAULT '',
                        updated_at      TEXT NOT NULL,
                        embed_model     TEXT NOT NULL DEFAULT '',
                        embed_status    TEXT NOT NULL DEFAULT 'skipped'
                    );
                    CREATE INDEX IF NOT EXISTS idx_docs_ns_active
                        ON indexed_docs(namespace, disposition, visibility, updated_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_docs_work
                        ON indexed_docs(namespace, work_key, source_type);

                    CREATE TABLE IF NOT EXISTS doc_domains (
                        namespace      TEXT NOT NULL DEFAULT 'default',
                        domain         TEXT NOT NULL,
                        doc_key        TEXT NOT NULL REFERENCES indexed_docs(doc_key) ON DELETE CASCADE,
                        PRIMARY KEY (namespace, domain, doc_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_doc_domains_doc ON doc_domains(doc_key);

                    CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
                        title, headings, summary_tokens, concepts_tokens,
                        {fts_opts}
                    );

                    CREATE TABLE IF NOT EXISTS chunks (
                        chunk_id       INTEGER PRIMARY KEY AUTOINCREMENT,
                        doc_key        TEXT NOT NULL REFERENCES indexed_docs(doc_key) ON DELETE CASCADE,
                        chunk_index    INTEGER NOT NULL,
                        section_path   TEXT NOT NULL DEFAULT '',
                        char_start     INTEGER NOT NULL,
                        char_end       INTEGER NOT NULL,
                        passage_id     TEXT NOT NULL DEFAULT '',
                        passage_end_id TEXT NOT NULL DEFAULT '',
                        page_start     INTEGER,
                        page_end       INTEGER,
                        chunk_hash     TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_key, chunk_index);

                    CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
                        section_path, tokens,
                        {fts_opts}
                    );

                    CREATE TABLE IF NOT EXISTS concept_stats (
                        namespace      TEXT NOT NULL DEFAULT 'default',
                        concept        TEXT NOT NULL,
                        df             INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (namespace, concept)
                    );
                    CREATE TABLE IF NOT EXISTS doc_key_concepts (
                        namespace      TEXT NOT NULL DEFAULT 'default',
                        doc_key        TEXT NOT NULL REFERENCES indexed_docs(doc_key) ON DELETE CASCADE,
                        work_key       TEXT NOT NULL,
                        concept        TEXT NOT NULL,
                        weight         REAL NOT NULL,
                        PRIMARY KEY (namespace, doc_key, concept)
                    );
                    CREATE INDEX IF NOT EXISTS idx_doc_key_concepts_work
                        ON doc_key_concepts(namespace, work_key, concept);
                    CREATE TABLE IF NOT EXISTS doc_concepts (
                        namespace      TEXT NOT NULL DEFAULT 'default',
                        concept        TEXT NOT NULL,
                        work_key       TEXT NOT NULL,
                        weight         REAL NOT NULL,
                        PRIMARY KEY (namespace, concept, work_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_doc_concepts_work ON doc_concepts(namespace, work_key);

                    CREATE TABLE IF NOT EXISTS doc_relations (
                        namespace        TEXT NOT NULL DEFAULT 'default',
                        src_work_key     TEXT NOT NULL,
                        dst_work_key     TEXT NOT NULL,
                        score            REAL NOT NULL,
                        lex_score        REAL NOT NULL DEFAULT 0.0,
                        vec_score        REAL NOT NULL DEFAULT 0.0,
                        relation_kind    TEXT NOT NULL DEFAULT 'same_topic',
                        shared_concepts  TEXT NOT NULL DEFAULT '[]',
                        evidence_chunks  TEXT NOT NULL DEFAULT '[]',
                        updated_at       TEXT NOT NULL,
                        PRIMARY KEY (namespace, src_work_key, dst_work_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_doc_rel_src
                        ON doc_relations(namespace, src_work_key, score DESC);

                    CREATE TABLE IF NOT EXISTS topic_cluster_cache (
                        cache_key      TEXT PRIMARY KEY,
                        payload_json   TEXT NOT NULL,
                        doc_count      INTEGER NOT NULL,
                        updated_at     TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS index_meta (
                        key            TEXT PRIMARY KEY,
                        value          TEXT NOT NULL
                    );

                    -- Phase 2 可选模型预留表（默认 0 字节，开启即用、零迁表）
                    CREATE TABLE IF NOT EXISTS doc_vectors (
                        work_key       TEXT PRIMARY KEY,
                        model_id       TEXT NOT NULL,
                        dim            INTEGER NOT NULL,
                        scale          REAL NOT NULL,
                        vec_i8         BLOB NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS chunk_vectors (
                        chunk_id       INTEGER PRIMARY KEY REFERENCES chunks(chunk_id) ON DELETE CASCADE,
                        model_id       TEXT NOT NULL,
                        dim            INTEGER NOT NULL,
                        scale          REAL NOT NULL,
                        vec_i8         BLOB NOT NULL
                    );
                    """
                )
                try:
                    conn.execute("INSERT INTO chunk_fts(chunk_fts, rank) VALUES('automerge', 8)")
                    conn.execute("INSERT INTO doc_fts(doc_fts, rank) VALUES('automerge', 8)")
                except sqlite3.Error:
                    pass
                conn.execute(
                    "INSERT OR IGNORE INTO index_meta(key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
                track_search_changes(conn, "indexed_docs")
                conn.commit()
                self._opened = True
            finally:
                conn.close()

    def set_meta(self, key: str, value: str) -> None:
        with self.connection(write=True) as db:
            db.execute(
                "INSERT INTO index_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self.connection() as db:
            row = db.execute("SELECT value FROM index_meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def upsert_doc_metadata(
        self,
        db: sqlite3.Connection,
        doc: IndexDocument,
        chunks: list[ChunkSpec],
        concepts: list[WeightedConcept],
    ) -> tuple[int, list[int], list[int]]:
        """在单个写事务内更新文档元数据、域映射、chunks 偏移与概念 DF 统计。

        返回 (doc_rowid, inserted_chunk_ids, deleted_chunk_ids)。
        """
        existing = db.execute(
            "SELECT doc_rowid, work_key, namespace FROM indexed_docs WHERE doc_key=?",
            (doc.doc_key,),
        ).fetchone()
        deleted_chunk_ids: list[int] = []
        if existing is not None:
            deleted_chunk_ids = [
                int(r["chunk_id"])
                for r in db.execute(
                    "SELECT chunk_id FROM chunks WHERE doc_key=?", (doc.doc_key,)
                ).fetchall()
            ]
            db.execute("DELETE FROM chunks WHERE doc_key=?", (doc.doc_key,))
            db.execute("DELETE FROM doc_domains WHERE doc_key=?", (doc.doc_key,))
            db.execute(
                """UPDATE indexed_docs SET
                    work_key=?, namespace=?, source_type=?, source_id=?, source_item_id=?,
                    revision_id=?, text_hash=?, disposition=?, trust_tier=?, visibility=?,
                    acl_json=?, knowledge_delta=?, title=?, norm_title_key=?, summary=?,
                    updated_at=?
                   WHERE doc_key=?""",
                (
                    doc.work_key,
                    doc.namespace,
                    doc.source_type,
                    doc.source_id,
                    doc.source_item_id,
                    doc.revision_id,
                    doc.text_hash,
                    doc.disposition,
                    doc.trust_tier,
                    doc.visibility,
                    json.dumps(list(doc.acl_tags), ensure_ascii=False),
                    doc.knowledge_delta,
                    doc.title,
                    norm_title_key(doc.title),
                    doc.summary[:600],
                    doc.updated_at or _now(),
                    doc.doc_key,
                ),
            )
            doc_rowid = int(existing["doc_rowid"])
        else:
            cur = db.execute(
                """INSERT INTO indexed_docs(
                    doc_key, work_key, namespace, source_type, source_id, source_item_id,
                    revision_id, text_hash, disposition, trust_tier, visibility, acl_json,
                    knowledge_delta, title, norm_title_key, summary, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    doc.doc_key,
                    doc.work_key,
                    doc.namespace,
                    doc.source_type,
                    doc.source_id,
                    doc.source_item_id,
                    doc.revision_id,
                    doc.text_hash,
                    doc.disposition,
                    doc.trust_tier,
                    doc.visibility,
                    json.dumps(list(doc.acl_tags), ensure_ascii=False),
                    doc.knowledge_delta,
                    doc.title,
                    norm_title_key(doc.title),
                    doc.summary[:600],
                    doc.updated_at or _now(),
                ),
            )
            doc_rowid = int(cur.lastrowid)

        domains = tuple(dict.fromkeys(d.strip() for d in doc.domains if (d or "").strip())) or ("未分类",)
        db.executemany(
            "INSERT OR IGNORE INTO doc_domains(namespace, domain, doc_key) VALUES (?,?,?)",
            [(doc.namespace, dom, doc.doc_key) for dom in domains],
        )

        inserted_chunk_ids: list[int] = []
        for ch in chunks:
            cur = db.execute(
                """INSERT INTO chunks(
                    doc_key, chunk_index, section_path, char_start, char_end,
                    passage_id, passage_end_id, page_start, page_end, chunk_hash
                ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    doc.doc_key,
                    ch.chunk_index,
                    ch.section_path,
                    ch.char_start,
                    ch.char_end,
                    ch.passage_id,
                    ch.passage_end_id or ch.passage_id,
                    ch.page_start,
                    ch.page_end if ch.page_end is not None else ch.page_start,
                    ch.chunk_hash,
                ),
            )
            inserted_chunk_ids.append(int(cur.lastrowid))

        # 按 doc_key 分别存储后归并至 work_key，避免同 work 兄弟文档互相覆盖概念
        db.execute(
            "DELETE FROM doc_key_concepts WHERE namespace=? AND doc_key=?",
            (doc.namespace, doc.doc_key),
        )
        dedup_concepts: dict[str, float] = {}
        for c in concepts:
            dedup_concepts[c.concept] = max(dedup_concepts.get(c.concept, 0.0), float(c.weight))
        if dedup_concepts:
            db.executemany(
                "INSERT INTO doc_key_concepts(namespace, doc_key, work_key, concept, weight) VALUES (?,?,?,?,?)",
                [(doc.namespace, doc.doc_key, doc.work_key, k, w) for k, w in dedup_concepts.items()],
            )
        if existing is not None and str(existing["work_key"]) != doc.work_key:
            self._resync_work_concepts_from_docs(db, str(existing["namespace"]), str(existing["work_key"]))
        self._resync_work_concepts_from_docs(db, doc.namespace, doc.work_key)
        return doc_rowid, inserted_chunk_ids, deleted_chunk_ids

    @classmethod
    def _resync_work_concepts_from_docs(
        cls, db: sqlite3.Connection, namespace: str, work_key: str
    ) -> None:
        agg_rows = db.execute(
            """SELECT concept, MAX(weight) AS weight
               FROM doc_key_concepts c JOIN indexed_docs d ON d.doc_key=c.doc_key
               WHERE c.namespace=? AND c.work_key=? AND d.disposition NOT IN ('archive','merge')
               GROUP BY concept""",
            (namespace, work_key),
        ).fetchall()
        merged = [WeightedConcept(str(r["concept"]), float(r["weight"])) for r in agg_rows]
        cls._sync_work_concepts(db, namespace, work_key, merged)

    @staticmethod
    def _sync_work_concepts(
        db: sqlite3.Connection,
        namespace: str,
        work_key: str,
        concepts: list[WeightedConcept],
    ) -> None:
        old_rows = db.execute(
            "SELECT concept, weight FROM doc_concepts WHERE namespace=? AND work_key=?",
            (namespace, work_key),
        ).fetchall()
        old_map = {str(r["concept"]): float(r["weight"]) for r in old_rows}
        new_map = {c.concept: float(c.weight) for c in concepts}

        removed = set(old_map) - set(new_map)
        added = set(new_map) - set(old_map)

        for c in removed:
            db.execute(
                "DELETE FROM doc_concepts WHERE namespace=? AND concept=? AND work_key=?",
                (namespace, c, work_key),
            )
            db.execute(
                "UPDATE concept_stats SET df = MAX(0, df - 1) WHERE namespace=? AND concept=?",
                (namespace, c),
            )
        for c in added:
            db.execute(
                "INSERT INTO doc_concepts(namespace, concept, work_key, weight) VALUES (?,?,?,?)",
                (namespace, c, work_key, new_map[c]),
            )
            db.execute(
                """INSERT INTO concept_stats(namespace, concept, df) VALUES (?,?,1)
                   ON CONFLICT(namespace, concept) DO UPDATE SET df = df + 1""",
                (namespace, c),
            )
        for c in set(old_map) & set(new_map):
            if abs(old_map[c] - new_map[c]) > 1e-6:
                db.execute(
                    "UPDATE doc_concepts SET weight=? WHERE namespace=? AND concept=? AND work_key=?",
                    (new_map[c], namespace, c, work_key),
                )

    def delete_doc_metadata(
        self, db: sqlite3.Connection, doc_key: str
    ) -> tuple[int | None, list[int], str, str]:
        row = db.execute(
            "SELECT doc_rowid, work_key, namespace FROM indexed_docs WHERE doc_key=?",
            (doc_key,),
        ).fetchone()
        if row is None:
            return None, [], "", "default"
        doc_rowid = int(row["doc_rowid"])
        work_key = str(row["work_key"])
        namespace = str(row["namespace"])
        chunk_ids = [
            int(r["chunk_id"])
            for r in db.execute("SELECT chunk_id FROM chunks WHERE doc_key=?", (doc_key,)).fetchall()
        ]
        db.execute("DELETE FROM indexed_docs WHERE doc_key=?", (doc_key,))
        # 仅当同一 work_key 已无任何关联文档（原件+知识页均删除）时清理概念与关联边
        remain = db.execute(
            "SELECT 1 FROM indexed_docs WHERE namespace=? AND work_key=? LIMIT 1",
            (namespace, work_key),
        ).fetchone()
        if remain is None:
            self._sync_work_concepts(db, namespace, work_key, [])
            db.execute(
                "DELETE FROM doc_relations WHERE namespace=? AND (src_work_key=? OR dst_work_key=?)",
                (namespace, work_key, work_key),
            )
        else:
            self._resync_work_concepts_from_docs(db, namespace, work_key)
        return doc_rowid, chunk_ids, work_key, namespace

    def invalidate(self) -> dict[str, Any]:
        """彻底清空并重建空索引库（用于备份恢复防幽灵索引或手动重建）。"""
        with self._write_lock:
            self._opened = False
            removed_bytes = 0
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(self.db_path) + suffix)
                if p.exists():
                    try:
                        removed_bytes += p.stat().st_size
                        p.unlink()
                    except OSError:
                        pass
            self.open()
            return {"invalidated": True, "reclaimed_bytes": removed_bytes}

    def estimate_size(self) -> dict[str, Any]:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                total += p.stat().st_size
        with self.connection() as db:
            docs = int(db.execute("SELECT COUNT(*) FROM indexed_docs").fetchone()[0])
            chunks = int(db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
            rels = int(db.execute("SELECT COUNT(*) FROM doc_relations").fetchone()[0])
        return {"bytes": total, "docs": docs, "chunks": chunks, "relations": rels}
