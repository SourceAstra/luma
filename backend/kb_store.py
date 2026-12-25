"""物理隔离多空间知识库主存储：每空间独立目录/SQLite/索引/CAS/页图 + 全局多用户 RBAC 授权。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import os
import threading
import time
import zipfile
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from backends import (
    APP_VERSION,
    META_SCHEMA_VERSION,
    SPACE_SCHEMA_VERSION,
    RuntimeSettings,
    apply_sqlite_pragmas,
    backup_sqlite_file,
    build_lexical_plugin,
    build_relation_plugin,
    build_vector_plugin,
)
from ingest.ocr_and_render import (
    SUPPORTED_EXTS as SUPPORTED_UPLOAD_EXTS,
    ingest_document_bytes,
    ocr_capabilities,
    ocr_single_image_bytes,
    render_single_pdf_page,
)
from search.pipeline import RetrievalPipeline
from search.plugins.lexical.sqlite_catalog import SqliteCatalogStore
from search.plugins.processor.default_text import DefaultTextProcessor
from search.plugins.ranker.builtin import Bm25BusinessRanker, MmrDiversityRanker
from search.port import IndexDocument, RetrievalFilter


def _infer_domain_from_relpath(relative_path: str, fallback: str = "未分类") -> str:
    clean_fb = (fallback or "").strip()
    if clean_fb and clean_fb not in ("未分类", "auto", "自动", "自动识别"):
        return clean_fb
    parts = [seg.strip() for seg in (relative_path or "").replace("\\", "/").split("/") if seg.strip() and seg.strip() not in (".", "..")]
    if len(parts) >= 2:
        parent = parts[-2]
        if parent and not parent.startswith(".") and parent != "__MACOSX":
            return parent[:40]
    return clean_fb if (clean_fb and clean_fb not in ("auto", "自动", "自动识别")) else "未分类"


def _infer_title_from_text_or_name(title: str, file_name: str, text: str) -> str:
    t = (title or "").strip()
    if t:
        return t
    if Path(file_name).suffix.lower() not in (".md", ".markdown", ".txt"):
        return Path(file_name or "未命名文档").stem
    for ln in (text or "").splitlines()[:12]:
        s = ln.strip()
        if s.startswith("#"):
            h = s.lstrip("#").strip()
            if 2 <= len(h) <= 90:
                return h
    return Path(file_name or "未命名文档").stem

VALID_KG_RELS = ("PREREQ", "DEPENDS", "APPLIES", "CONTRASTS", "SUPERSEDES", "CONTAINS", "RELATED", "MENTIONS", "CUSTOM")
AUTO_KG_RELS = ("RELATED", "MENTIONS")  # 由检索内核派生、可随时重算的自动边；人工边 source='user' 永不受影响
AUTO_CONCEPT_PREFIX = "cpt:"  # 自动概念节点 id；人工新建的为 cpt_，互不冲突
_KG_PROJECTION_BATCH = 300  # 每批投影的文档数（SQLite 单语句变量上限约束）
_REL_KIND_LABELS = {"same_topic": "同主题", "cross_domain": "跨领域", "counter_evidence": "反例"}
_SAFE_NS_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def _dir_bytes(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def _lone_default_domain_id(db: sqlite3.Connection) -> str:
    """库里只有默认领域「未分类」时返回其节点 id：它连向全部文档、区分不了任何东西，图谱与溯源都不画它。"""
    rows = db.execute("SELECT id, label FROM kg_nodes WHERE kind='domain'").fetchall()
    return str(rows[0]["id"]) if len(rows) == 1 and rows[0]["label"] == "未分类" else ""


def _batches(values: Sequence[Any], size: int = 400) -> Iterator[list[Any]]:
    """切分长 IN 列表，规避 SQLite 单语句变量数上限。"""
    items = list(values)
    for i in range(0, len(items), size):
        yield items[i : i + size]


class PermissionDenied(Exception):
    """越权访问异常，由路由层统一映射为 HTTP 403。"""


class SpaceStore:
    """单个知识空间的完全物理独立存储：spaces/<ns_id>/{runtime.sqlite, search_index.db, objects/, pages/}。"""

    def __init__(self, namespace: str, space_dir: Path, *, settings: RuntimeSettings | None = None) -> None:
        self.namespace = namespace
        self.space_dir = space_dir.resolve()
        self.settings = settings or RuntimeSettings.from_env()
        self.db_path = self.space_dir / "runtime.sqlite"
        self.index_db_path = self.space_dir / "search_index.db"
        self.objects_dir = self.space_dir / "objects"
        self.pages_dir = self.space_dir / "pages"
        self.page_cache_dir = self.space_dir / "page_cache"
        self._lock = threading.RLock()
        self._cache_lock = threading.Lock()

        for d in (self.space_dir, self.objects_dir, self.pages_dir, self.page_cache_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._init_schema()
        self._init_search_runtime()
        self._run_space_migrations()

    def _init_search_runtime(self) -> None:
        self.catalog = SqliteCatalogStore(self.index_db_path)
        self.catalog.open()
        self.processor = DefaultTextProcessor()
        self.lexical = build_lexical_plugin(self.catalog, self.settings)
        self.vector = build_vector_plugin(self.catalog, self.settings)
        self.rankers = [Bm25BusinessRanker(max_chunks_per_work=2), MmrDiversityRanker()]
        self.relation = build_relation_plugin(self.catalog, self.settings)
        self.pipeline = RetrievalPipeline(
            processor=self.processor,
            lexical=self.lexical,
            vector=self.vector,
            rankers=self.rankers,
            relation=self.relation,
            text_loader=self._load_cas_text,
        )

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        def _open() -> sqlite3.Connection:
            conn = sqlite3.connect(str(self.db_path), timeout=max(20.0, self.settings.sqlite_busy_timeout_ms / 1000.0), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            apply_sqlite_pragmas(conn, self.settings)
            return conn

        if write:
            with self._lock:
                conn = _open()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
        else:
            conn = _open()
            try:
                yield conn
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self.connect(write=True) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS kb_docs (
                    id           TEXT PRIMARY KEY,
                    title        TEXT NOT NULL,
                    file_name    TEXT NOT NULL,
                    file_type    TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    text_hash    TEXT NOT NULL,
                    raw_hash     TEXT NOT NULL DEFAULT '',
                    domain       TEXT NOT NULL DEFAULT '未分类',
                    tags_json    TEXT NOT NULL DEFAULT '[]',
                    summary      TEXT NOT NULL DEFAULT '',
                    page_count   INTEGER NOT NULL DEFAULT 0,
                    ocr_engines  TEXT NOT NULL DEFAULT '[]',
                    revision     INTEGER NOT NULL DEFAULT 1,
                    seq          INTEGER NOT NULL DEFAULT 0,
                    created_at   TEXT NOT NULL,
                    updated_at   TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_kb_docs_hash ON kb_docs(content_hash);
                CREATE INDEX IF NOT EXISTS idx_kb_docs_dom ON kb_docs(domain, updated_at DESC);

                CREATE TABLE IF NOT EXISTS doc_pages (
                    id           TEXT PRIMARY KEY,
                    doc_id       TEXT NOT NULL REFERENCES kb_docs(id) ON DELETE CASCADE,
                    page_no      INTEGER NOT NULL,
                    image_path   TEXT NOT NULL,
                    ocr_engine   TEXT NOT NULL DEFAULT '',
                    width        INTEGER NOT NULL DEFAULT 0,
                    height       INTEGER NOT NULL DEFAULT 0,
                    char_start   INTEGER NOT NULL DEFAULT 0,
                    char_end     INTEGER NOT NULL DEFAULT 0,
                    blocks_json  TEXT NOT NULL DEFAULT '[]',
                    image_bboxes TEXT NOT NULL DEFAULT '[]',
                    created_at   TEXT NOT NULL,
                    UNIQUE(doc_id, page_no)
                );
                CREATE INDEX IF NOT EXISTS idx_doc_pages_doc ON doc_pages(doc_id, page_no);

                CREATE TABLE IF NOT EXISTS kg_nodes (
                    id         TEXT PRIMARY KEY,
                    kind       TEXT NOT NULL,
                    label      TEXT NOT NULL,
                    strand     TEXT NOT NULL DEFAULT '',
                    ref_id     TEXT NOT NULL DEFAULT '',
                    meta_json  TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_kg_nodes_kind ON kg_nodes(kind);

                CREATE TABLE IF NOT EXISTS kg_edges (
                    id         TEXT PRIMARY KEY,
                    src        TEXT NOT NULL,
                    dst        TEXT NOT NULL,
                    rel        TEXT NOT NULL,
                    weight     REAL NOT NULL DEFAULT 1.0,
                    source     TEXT NOT NULL DEFAULT 'user',
                    note       TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(src, dst, rel)
                );
                CREATE INDEX IF NOT EXISTS idx_kg_edges_src ON kg_edges(src);
                CREATE INDEX IF NOT EXISTS idx_kg_edges_dst ON kg_edges(dst);

                CREATE TABLE IF NOT EXISTS space_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """
            )
            db.execute("INSERT OR IGNORE INTO space_kv(k, v) VALUES ('change_seq', '0')")
            db.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version    INTEGER PRIMARY KEY,
                    name       TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )"""
            )

    def _run_space_migrations(self) -> None:
        """幂等、非破坏性空间库自动迁移（旧版数据目录零改造平滑升级）。"""
        now = _now()
        with self.connect() as db:
            applied = {int(r["version"]) for r in db.execute("SELECT version FROM schema_migrations").fetchall()}
        if 3 not in applied:
            # V3：为历史文档补投影强关联与桥接概念（投影自开写事务，须在下方写事务之外执行）
            self._project_kg(*self._doc_work_keys())
        with self.connect(write=True) as db:
            if 4 not in applied:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS doc_sources (
                        source_key TEXT PRIMARY KEY,
                        doc_id TEXT UNIQUE NOT NULL REFERENCES kb_docs(id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS doc_history (
                        doc_id TEXT NOT NULL REFERENCES kb_docs(id) ON DELETE CASCADE,
                        revision INTEGER NOT NULL, title TEXT NOT NULL, domain TEXT NOT NULL,
                        tags_json TEXT NOT NULL, file_name TEXT NOT NULL, file_type TEXT NOT NULL,
                        raw_hash TEXT NOT NULL, text_hash TEXT NOT NULL, updated_at TEXT NOT NULL,
                        PRIMARY KEY(doc_id, revision)
                    );
                    CREATE TRIGGER IF NOT EXISTS archive_doc BEFORE UPDATE OF revision ON kb_docs
                    WHEN NEW.revision > OLD.revision BEGIN
                        INSERT INTO doc_history VALUES (
                            OLD.id, OLD.revision, OLD.title, OLD.domain, OLD.tags_json,
                            OLD.file_name, OLD.file_type, OLD.raw_hash, OLD.text_hash, OLD.updated_at
                        );
                    END;
                """)
                db.execute("INSERT OR IGNORE INTO schema_migrations VALUES (4, 'document_history', ?)", (now,))
            if 1 not in applied:
                db.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (1, 'v1_baseline', ?)", (now,))
            if 2 not in applied:
                db.executescript(
                    """
                    CREATE INDEX IF NOT EXISTS idx_kb_docs_updated ON kb_docs(updated_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_kb_docs_raw_hash ON kb_docs(raw_hash);
                    CREATE INDEX IF NOT EXISTS idx_kg_nodes_strand_kind ON kg_nodes(strand, kind);
                    CREATE INDEX IF NOT EXISTS idx_kg_nodes_label ON kg_nodes(label);
                    """
                )
                row = db.execute("SELECT v FROM space_kv WHERE k='storage_bytes'").fetchone()
                if not row:
                    initial_bytes = _dir_bytes(self.space_dir)
                    db.execute("INSERT OR REPLACE INTO space_kv(k, v) VALUES ('storage_bytes', ?)", (str(initial_bytes),))
                db.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (2, 'v2_scale_indexes_and_o1_stats', ?)", (now,))
            if 3 not in applied:
                db.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (3, 'v3_kg_semantic_projection', ?)", (now,))

    def _adjust_storage_bytes(self, db: sqlite3.Connection, delta: int) -> None:
        row = db.execute("SELECT v FROM space_kv WHERE k='storage_bytes'").fetchone()
        cur = int(row["v"]) if row else 0
        nxt = max(0, cur + int(delta))
        db.execute("INSERT OR REPLACE INTO space_kv(k, v) VALUES ('storage_bytes', ?)", (str(nxt),))

    # ── CAS 对象库（空间私有） ────────────────────────────────────────
    def _cas_path(self, digest: str, suffix: str = ".txt") -> Path:
        sub = self.objects_dir / digest[:2]
        sub.mkdir(parents=True, exist_ok=True)
        return sub / f"{digest}{suffix}"

    def _put_cas_text(self, text: str) -> str:
        raw = (text or "").encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        p = self._cas_path(digest, ".txt")
        if not p.exists():
            p.write_bytes(raw)
        return digest

    def _put_cas_raw(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        p = self._cas_path(digest, ".bin")
        if not p.exists():
            p.write_bytes(data)
        return digest

    def _load_cas_text(self, doc_key: str, text_hash: str) -> str:
        if text_hash:
            p = self._cas_path(text_hash, ".txt")
            if p.is_file():
                return p.read_text(encoding="utf-8", errors="ignore")
        doc_id = doc_key.removeprefix("doc:")
        with self.connect() as db:
            row = db.execute("SELECT text_hash FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
        if row and row["text_hash"]:
            p = self._cas_path(str(row["text_hash"]), ".txt")
            if p.is_file():
                return p.read_text(encoding="utf-8", errors="ignore")
        return ""

    def _next_seq(self, db: sqlite3.Connection) -> int:
        row = db.execute("SELECT v FROM space_kv WHERE k='change_seq'").fetchone()
        nxt = int(row["v"]) + 1 if row else 1
        db.execute("INSERT OR REPLACE INTO space_kv(k, v) VALUES ('change_seq', ?)", (str(nxt),))
        return nxt

    def _format_doc(self, row: dict[str, Any]) -> dict[str, Any]:
        engines = json.loads(row.get("ocr_engines") or "[]")
        state = "ready"
        if "ocr_failed" in engines:
            state = "ocr_failed"
        elif "needs_ocr" in engines or (row["file_type"] == "image" and "none" in engines):
            state = "needs_ocr"
        elif row.get("text_hash") == hashlib.sha256(b"").hexdigest():
            state = "empty"
        return {
            "id": row["id"],
            "namespace": self.namespace,
            "extraction_status": state,
            "title": row["title"],
            "file_name": row["file_name"],
            "relative_path": row.get("relative_path") or "",
            "file_type": row["file_type"],
            "content_hash": row["content_hash"],
            "domain": row["domain"],
            "tags": json.loads(row.get("tags_json") or "[]"),
            "summary": row["summary"],
            "page_count": int(row["page_count"]),
            "ocr_engines": engines,
            "revision": int(row["revision"]),
            "seq": int(row["seq"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _index_doc(self, row: dict[str, Any], text: str, *, defer_relation: bool = False) -> None:
        doc_id = str(row["id"])
        tags = json.loads(row.get("tags_json") or "[]")
        dom = str(row.get("domain") or "未分类").strip() or "未分类"
        idoc = IndexDocument(
            doc_key=f"doc:{doc_id}",
            work_key=f"doc:{doc_id}",
            source_type="item",
            source_id=doc_id,
            revision_id=f"rev:{row.get('revision', 1)}",
            title=str(row["title"]),
            text=text,
            summary=str(row.get("summary") or "")[:500],
            text_hash=str(row["text_hash"]),
            source_item_id=doc_id,
            domains=(dom,),
            disposition="keep",
            trust_tier="human_verified",
            visibility="public_source",
            concepts=tuple(str(t).strip() for t in tags if str(t).strip())[:24],
            updated_at=str(row["updated_at"]),
            namespace=self.namespace,
            pdf_page_count=int(row.get("page_count") or 0),
            markdown=row["file_type"] in ("md", "markdown"),
        )
        chunks = self.processor.chunk(idoc)
        concepts = self.processor.extract_concepts(idoc)
        headings_raw = " ".join(c.section_path for c in chunks if c.section_path)
        concepts_raw = " ".join(c.concept for c in concepts)
        self.lexical.upsert_doc(
            idoc,
            chunks,
            title_tokens=self.processor.tokenize(idoc.title),
            headings_tokens=self.processor.tokenize(headings_raw),
            summary_tokens=self.processor.tokenize(idoc.summary),
            concepts_tokens=self.processor.tokenize(concepts_raw),
            concepts=concepts,
        )
        if not defer_relation:
            self.relation.update_for_work(idoc.work_key, namespace=self.namespace)
            self._project_kg(idoc.work_key)

    def _doc_work_keys(self) -> list[str]:
        with self.connect() as db:
            return [f"doc:{r['id']}" for r in db.execute("SELECT id FROM kb_docs").fetchall()]

    def _project_kg(self, *work_keys: str) -> None:
        """把检索内核算好的强关联与桥接概念投影为图谱自动边：先清后插、可重入；人工边（source='user'）不受影响。"""
        now = _now()
        for batch in _batches(work_keys, _KG_PROJECTION_BATCH):
            batch = list(dict.fromkeys(batch))
            pairs, concepts = self.relation.semantic_links(tuple(batch), namespace=self.namespace)
            with self.connect(write=True) as db:
                # 只挂到仍存在的文档节点上；work_key 与图谱文档节点 id 同形（doc:<id>）
                strands: dict[str, str] = {}
                for part in _batches([*batch, *(wk for pair in pairs for wk in pair[:2]), *(c[0] for c in concepts)]):
                    ph = ",".join("?" for _ in part)
                    strands.update({r["id"]: str(r["strand"]) for r in db.execute(
                        f"SELECT id, strand FROM kg_nodes WHERE id IN ({ph})", part)})

                # 本批文档现挂的旧概念端点一并纳入清除范围：概念退化为非桥接后不能留残留边
                bph = ",".join("?" for _ in batch)
                concept_scope = {r[0] for r in db.execute(
                    f"SELECT DISTINCT src FROM kg_edges WHERE source='auto' AND rel='MENTIONS' AND dst IN ({bph})", batch)}
                concept_scope.update(c[1] for c in concepts)
                db.execute(
                    f"DELETE FROM kg_edges WHERE source='auto' AND rel='RELATED' AND (src IN ({bph}) OR dst IN ({bph}))",
                    [*batch, *batch],
                )
                for part in _batches(concept_scope):
                    ph = ",".join("?" for _ in part)
                    db.execute(f"DELETE FROM kg_edges WHERE source='auto' AND rel='MENTIONS' AND src IN ({ph})", part)

                members: dict[str, list[str]] = {}
                edges: list[tuple[Any, ...]] = []
                for wk, cpt, weight, df in concepts:
                    if wk not in strands:
                        continue
                    members.setdefault(cpt, []).append(strands[wk])
                    edges.append((_new_id("ke_"), f"{AUTO_CONCEPT_PREFIX}{self.namespace}:{cpt}", wk, "MENTIONS", weight, f"被 {df} 篇文档引用"))
                for cpt, strs in members.items():
                    db.execute(
                        """INSERT INTO kg_nodes(id, kind, label, strand, ref_id, meta_json, updated_at)
                           VALUES (?, 'concept', ?, ?, '', ?, ?)
                           ON CONFLICT(id) DO UPDATE SET label=excluded.label, strand=excluded.strand,
                                                         meta_json=excluded.meta_json, updated_at=excluded.updated_at""",
                        (f"{AUTO_CONCEPT_PREFIX}{self.namespace}:{cpt}", cpt, Counter(strs).most_common(1)[0][0],
                         json.dumps({"doc_count": len(strs)}, ensure_ascii=False), now),
                    )
                for a, b, score, kind, shared in pairs:
                    if a in strands and b in strands:
                        note = f"{_REL_KIND_LABELS.get(kind, kind)}：{'、'.join(shared)}"
                        edges += [(_new_id("ke_"), a, b, "RELATED", score, note), (_new_id("ke_"), b, a, "RELATED", score, note)]
                db.executemany(
                    "INSERT OR IGNORE INTO kg_edges(id, src, dst, rel, weight, source, note, updated_at) VALUES (?, ?, ?, ?, ?, 'auto', ?, ?)",
                    [(eid, src, dst, rel, weight, note, now) for eid, src, dst, rel, weight, note in edges],
                )
                # 自动概念节点失去全部边即成孤儿，随 GC 清理（人工概念节点 id 前缀为 cpt_，不受影响）
                db.execute(
                    f"DELETE FROM kg_nodes WHERE kind='concept' AND id LIKE '{AUTO_CONCEPT_PREFIX}%' "
                    "AND NOT EXISTS (SELECT 1 FROM kg_edges e WHERE e.src=kg_nodes.id OR e.dst=kg_nodes.id)"
                )

    def refresh_relations(self, work_keys: list[str] | None = None) -> None:
        """批量导入或全量重建后统一刷新 IDF 关联，消除逐篇写放大。"""
        keys = work_keys if work_keys is not None else self._doc_work_keys()
        for wk in keys:
            try:
                self.relation.update_for_work(wk, namespace=self.namespace)
            except Exception:
                pass
        self._project_kg(*keys)

    def import_document(
        self,
        *,
        file_name: str,
        data: bytes,
        title: str = "",
        domain: str = "未分类",
        tags: list[str] | None = None,
        run_ocr: bool = True,
        relative_path: str = "",
        defer_relation: bool = False,
        source_key: str = "",
        replace_id: str = "",
        expected_revision: int = 0,
    ) -> dict[str, Any]:
        content_hash = hashlib.sha256(data).hexdigest()
        with self.connect() as db:
            if source_key:
                link = db.execute("SELECT doc_id FROM doc_sources WHERE source_key=?", (source_key,)).fetchone()
                replace_id = link["doc_id"] if link else ""
            old = db.execute("SELECT * FROM kb_docs WHERE id=?", (replace_id,)).fetchone() if replace_id else None
            if replace_id and (not old or (expected_revision and old["revision"] != expected_revision)):
                raise ValueError("文档已变更，请刷新后重试")
            dup = old if old else db.execute("SELECT * FROM kb_docs WHERE content_hash=?", (content_hash,)).fetchone()
            if dup and dup["content_hash"] == content_hash:
                return {"duplicate": True, "doc": self._format_doc(dict(dup))}

        doc_id = replace_id or _new_id("doc_")
        page_dir = f"{doc_id}/{uuid.uuid4().hex}" if old else doc_id
        parsed = ingest_document_bytes(
            doc_id=page_dir,
            file_name=file_name,
            data=data,
            pages_root=self.pages_dir,
            run_ocr=run_ocr,
            lazy_render=self.settings.lazy_pdf_render,
        )
        text = str(parsed.get("text") or "")
        text_hash = self._put_cas_text(text)
        raw_hash = self._put_cas_raw(data)
        clean_title = _infer_title_from_text_or_name(title, file_name, text)
        clean_domain = _infer_domain_from_relpath(relative_path, domain)
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        if not old and not clean_tags and text.strip():
            probe = IndexDocument(
                doc_key=f"doc:{doc_id}", work_key=f"doc:{doc_id}", source_type="item",
                source_id=doc_id, revision_id="rev:1", title=clean_title, domains=(clean_domain,),
                namespace=self.namespace, text=text[:600],
            )
            clean_tags = [c.concept for c in self.processor.extract_concepts(probe)
                          if 2 <= len(c.concept) <= 24][:5]
        if old:
            clean_title, clean_domain = old["title"], old["domain"]
            clean_tags = json.loads(old["tags_json"])
        summary = next((ln.strip()[:260] for ln in text.splitlines() if len(ln.strip()) >= 8), clean_title)
        now = _now()

        with self.connect(write=True) as db:
            seq = self._next_seq(db)
            values = (clean_title, file_name, parsed["file_type"], content_hash, text_hash, raw_hash,
                      clean_domain, json.dumps(clean_tags, ensure_ascii=False), summary,
                      int(parsed.get("page_count") or 0), json.dumps(parsed.get("engines") or []), seq, now)
            if old:
                changed = db.execute(
                    """UPDATE kb_docs SET title=?, file_name=?, file_type=?, content_hash=?, text_hash=?,
                       raw_hash=?, domain=?, tags_json=?, summary=?, page_count=?, ocr_engines=?, seq=?,
                       updated_at=?, revision=revision+1 WHERE id=? AND revision=?""",
                    (*values, doc_id, old["revision"]),
                )
                if not changed.rowcount:
                    raise ValueError("文档已变更，请刷新后重试")
                db.execute("DELETE FROM doc_pages WHERE doc_id=?", (doc_id,))
            else:
                db.execute(
                    """INSERT INTO kb_docs(title, file_name, file_type, content_hash, text_hash, raw_hash,
                       domain, tags_json, summary, page_count, ocr_engines, seq, updated_at, id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*values, doc_id, now),
                )
                if source_key:
                    db.execute("INSERT INTO doc_sources VALUES (?, ?)", (source_key, doc_id))
            for pg in parsed.get("pages") or []:
                db.execute(
                    """INSERT INTO doc_pages(
                        id, doc_id, page_no, image_path, ocr_engine, width, height,
                        char_start, char_end, blocks_json, image_bboxes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        _new_id("pg_"), doc_id, int(pg["page_no"]), f"{page_dir}/{pg['image_rel']}",
                        str(pg.get("ocr_engine") or ""), int(pg.get("width") or 0), int(pg.get("height") or 0),
                        int(pg.get("char_start") or 0), int(pg.get("char_end") or 0),
                        json.dumps(pg.get("blocks") or [], ensure_ascii=False),
                        json.dumps(pg.get("image_bboxes") or [], ensure_ascii=False),
                        now,
                    ),
                )
            dom_nid = f"dom:{self.namespace}:{clean_domain}"
            doc_nid = f"doc:{doc_id}"
            db.execute(
                """INSERT INTO kg_nodes(id, kind, label, strand, ref_id, meta_json, updated_at)
                   VALUES (?, 'domain', ?, ?, '', '{}', ?)
                   ON CONFLICT(id) DO UPDATE SET label=excluded.label, updated_at=excluded.updated_at""",
                (dom_nid, clean_domain, clean_domain, now),
            )
            db.execute(
                """INSERT INTO kg_nodes(id, kind, label, strand, ref_id, meta_json, updated_at)
                   VALUES (?, 'doc', ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET label=excluded.label, strand=excluded.strand, updated_at=excluded.updated_at""",
                (doc_nid, clean_title, clean_domain, doc_id, json.dumps({"file_type": parsed["file_type"], "page_count": parsed.get("page_count", 0)}, ensure_ascii=False), now),
            )
            db.execute(
                """INSERT OR IGNORE INTO kg_edges(id, src, dst, rel, weight, source, note, updated_at)
                   VALUES (?, ?, ?, 'CONTAINS', 1.0, 'auto', '领域归属', ?)""",
                (_new_id("ke_"), dom_nid, doc_nid, now),
            )
            added_bytes = len(data) + len(text.encode("utf-8", errors="ignore"))
            self._adjust_storage_bytes(db, added_bytes)
            row = dict(db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone())

        self._index_doc(row, text, defer_relation=defer_relation)
        return {"duplicate": False, "updated": bool(old), "doc": self._format_doc(row)}

    def doc_count(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0])

    def has_document(self, doc_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM kb_docs WHERE id=?", (doc_id,)).fetchone() is not None

    def list_documents(self, *, domain: str = "", limit: int = 200) -> list[dict[str, Any]]:
        return self.list_documents_paged(domain=domain, page=1, page_size=max(1, min(1000, int(limit))))["items"]

    def list_documents_paged(
        self,
        *,
        domain: str = "",
        q: str = "",
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """服务端分页与筛选（适配单空间 5W+ 篇文档快速浏览）。"""
        pno = max(1, int(page or 1))
        psize = max(1, min(500, int(page_size or 50)))
        where = ["1=1"]
        params: list[Any] = []
        if domain:
            where.append("domain=?")
            params.append(domain)
        clean_q = (q or "").strip()
        if clean_q:
            like = f"%{clean_q}%"
            where.append("(title LIKE ? OR file_name LIKE ? OR tags_json LIKE ?)")
            params.extend([like, like, like])
        where_sql = " AND ".join(where)
        with self.connect() as db:
            total = int(db.execute(f"SELECT COUNT(*) FROM kb_docs WHERE {where_sql}", params).fetchone()[0])
            offset = (pno - 1) * psize
            rows = db.execute(
                f"SELECT * FROM kb_docs WHERE {where_sql} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                [*params, psize, offset],
            ).fetchall()
            dom_rows = db.execute(
                "SELECT domain, COUNT(*) AS cnt FROM kb_docs GROUP BY domain ORDER BY cnt DESC LIMIT 100"
            ).fetchall()
        total_pages = max(1, (total + psize - 1) // psize)
        return {
            "items": [self._format_doc(dict(r)) for r in rows],
            "total": total,
            "page": pno,
            "page_size": psize,
            "total_pages": total_pages,
            "domains": [{"domain": str(r["domain"]), "count": int(r["cnt"])} for r in dom_rows],
        }

    def get_document(self, doc_id: str, *, include_text: bool = True, revision: int | None = None) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return None
            if revision is not None and revision != row["revision"]:
                snap = db.execute("SELECT * FROM doc_history WHERE doc_id=? AND revision=?", (doc_id, revision)).fetchone()
                if not snap:
                    return None
                path = self._cas_path(snap["text_hash"])
                if not path.is_file():
                    raise ValueError("历史版本正文缺失")
                return {"id": doc_id, "namespace": self.namespace, "revision": revision,
                        "title": snap["title"], "domain": snap["domain"], "tags": json.loads(snap["tags_json"]),
                        "file_name": snap["file_name"], "file_type": snap["file_type"],
                        "content_hash": snap["raw_hash"], "updated_at": snap["updated_at"],
                        "text": path.read_text(encoding="utf-8") if include_text else ""}
            history = [dict(r) for r in db.execute(
                "SELECT revision, updated_at, title FROM doc_history WHERE doc_id=? ORDER BY revision DESC", (doc_id,)
            )]
            pages = [
                {
                    "page_no": int(p["page_no"]),
                    "ocr_engine": p["ocr_engine"],
                    "width": int(p["width"]),
                    "height": int(p["height"]),
                    "char_start": int(p["char_start"]),
                    "char_end": int(p["char_end"]),
                    "image_url": f"/api/v1/kb/docs/{doc_id}/pages/{p['page_no']}/image?namespace={self.namespace}",
                    "image_bboxes": json.loads(p["image_bboxes"] or "[]"),
                }
                for p in db.execute("SELECT * FROM doc_pages WHERE doc_id=? ORDER BY page_no ASC", (doc_id,)).fetchall()
            ]
        doc = self._format_doc(dict(row))
        doc["history"] = history
        doc["pages"] = pages
        if include_text:
            doc["text"] = self._load_cas_text(f"doc:{doc_id}", str(row["text_hash"]))
        rel_works = self.relation.related_works(f"doc:{doc_id}", RetrievalFilter(namespace=self.namespace), limit=6)
        doc["related_docs"] = [
            {
                "doc_id": rw.source_id,
                "namespace": self.namespace,
                "title": rw.title,
                "domain": rw.domain,
                "score": round(float(rw.score), 3),
                "shared_concepts": list(rw.shared_concepts),
            }
            for rw in rel_works
        ]
        doc["kg_trace"] = self.trace_kg_node(f"doc:{doc_id}", depth=1)
        return doc

    def update_document(self, doc_id: str, *, title: str | None = None, domain: str | None = None, tags: list[str] | None = None) -> dict[str, Any] | None:
        now = _now()
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return None
            new_title = (title or "").strip() if title is not None else row["title"]
            new_domain = (domain or "未分类").strip() if domain is not None else row["domain"]
            new_tags = json.dumps([str(t).strip() for t in tags if str(t).strip()], ensure_ascii=False) if tags is not None else row["tags_json"]
            seq = self._next_seq(db)
            db.execute(
                "UPDATE kb_docs SET title=?, domain=?, tags_json=?, revision=revision+1, seq=?, updated_at=? WHERE id=?",
                (new_title, new_domain, new_tags, seq, now, doc_id),
            )
            db.execute("UPDATE kg_nodes SET label=?, strand=?, updated_at=? WHERE id=?", (new_title, new_domain, now, f"doc:{doc_id}"))
            updated = dict(db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone())
        self._index_doc(updated, self._load_cas_text(f"doc:{doc_id}", str(updated["text_hash"])))
        return self._format_doc(updated)

    def delete_document(self, doc_id: str) -> bool:
        nid = f"doc:{doc_id}"
        with self.connect(write=True) as db:
            row = db.execute("SELECT id, raw_hash, text_hash FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return False
            freed = 0
            for d in (self.pages_dir / doc_id, self.page_cache_dir / doc_id):
                if d.is_dir():
                    freed += _dir_bytes(d)
            # 强关联邻居与共享桥接概念的文档，须在索引更新后重算图谱投影
            linked = [str(r[0]) for r in db.execute(
                """SELECT e2.dst FROM kg_edges e1 JOIN kg_edges e2 ON e2.src=e1.src
                        WHERE e1.dst=? AND e1.rel='MENTIONS' AND e2.rel='MENTIONS' AND e2.dst<>?
                   UNION
                   SELECT CASE WHEN src=? THEN dst ELSE src END FROM kg_edges
                        WHERE rel='RELATED' AND (src=? OR dst=?)""",
                (nid, nid, nid, nid, nid),
            )]
            db.execute("DELETE FROM kg_edges WHERE src=? OR dst=?", (nid, nid))
            db.execute("DELETE FROM kg_nodes WHERE id=?", (nid,))
            db.execute("DELETE FROM kb_docs WHERE id=?", (doc_id,))
            if freed > 0:
                self._adjust_storage_bytes(db, -freed)
        self.lexical.delete_doc(nid)
        self._project_kg(*linked)
        for d in (self.pages_dir / doc_id, self.page_cache_dir / doc_id):
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
        return True

    def _evict_page_cache_if_needed(self) -> None:
        """LRU 页图缓存淘汰：当单空间缓存超过 LUMA_PAGE_CACHE_MB 时淘汰最久未访问页图。"""
        limit_bytes = max(64, int(self.settings.page_cache_mb)) * 1024 * 1024
        with self._cache_lock:
            files: list[tuple[float, int, Path]] = []
            total = 0
            for f in self.page_cache_dir.rglob("*.jpg"):
                try:
                    st = f.stat()
                    files.append((st.st_mtime, st.st_size, f))
                    total += st.st_size
                except OSError:
                    continue
            if total <= limit_bytes:
                return
            files.sort(key=lambda x: x[0])
            target = int(limit_bytes * 0.85)
            for _, sz, fp in files:
                if total <= target:
                    break
                try:
                    fp.unlink(missing_ok=True)
                    total -= sz
                except OSError:
                    pass

    def get_page_image_path(self, doc_id: str, page_no: int) -> Path | None:
        """获取原件页图：优先兼容老库预渲染页图，其次命中 LRU 缓存，未命中时从 CAS 原件 PDF 按需实时渲染。"""
        with self.connect() as db:
            row = db.execute("SELECT image_path FROM doc_pages WHERE doc_id=? AND page_no=?", (doc_id, int(page_no))).fetchone()
            doc_row = db.execute("SELECT file_type, raw_hash FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
        if not row:
            return None
        legacy = self.pages_dir / str(row["image_path"])
        if legacy.is_file():
            return legacy
        cached = self.page_cache_dir / str(row["image_path"])
        if cached.is_file():
            try:
                os.utime(cached, None)
            except OSError:
                pass
            return cached
        if doc_row and str(doc_row["file_type"]) == "pdf" and str(doc_row["raw_hash"] or ""):
            raw_path = self._cas_path(str(doc_row["raw_hash"]), ".bin")
            if raw_path.is_file():
                try:
                    with self._cache_lock:
                        if not cached.is_file():
                            render_single_pdf_page(raw_path.read_bytes(), int(page_no), cached)
                    self._evict_page_cache_if_needed()
                    return cached if cached.is_file() else None
                except Exception:
                    return None
        return None

    def rerun_doc_ocr(self, doc_id: str, page_no: int | None = None) -> dict[str, Any]:
        with self.connect() as db:
            doc_row = db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
            if not doc_row:
                raise ValueError("文档不存在")
            pages = db.execute("SELECT * FROM doc_pages WHERE doc_id=? ORDER BY page_no ASC", (doc_id,)).fetchall()
        if not pages or doc_row["file_type"] not in ("pdf", "image"):
            raise ValueError("仅支持 PDF 和图片原件识别")
        full_text = self._load_cas_text(f"doc:{doc_id}", str(doc_row["text_hash"]))
        texts = full_text.split("\f")
        if len(texts) != len(pages):
            raise ValueError("原文分页与页图不一致，已保留原版")
        updates, engines = [], set()
        cursor = succeeded = attempted = 0
        for idx, pg in enumerate(pages):
            engine = pg["ocr_engine"]
            blocks = json.loads(pg["blocks_json"])
            shift = cursor - pg["char_start"]
            pending = engine in ("none", "needs_ocr", "ocr_failed") or not texts[idx].strip()
            if (page_no is None and pending) or page_no == pg["page_no"]:
                attempted += 1
                image = self.get_page_image_path(doc_id, pg["page_no"])
                if not image:
                    raise ValueError(f"第 {pg['page_no']} 页原件不可用")
                res = ocr_single_image_bytes(image.read_bytes())
                if res["text"]:
                    texts[idx], engine = res["text"], res["engine"]
                    blocks, shift = res["blocks"], cursor
                    succeeded += 1
                elif pending:
                    engine = res["engine"]
                else:
                    raise ValueError("未提取到新文字，已保留原文")
            for block in blocks:
                block["char_start"] += shift
                block["char_end"] += shift
            end = cursor + len(texts[idx])
            updates.append((engine, cursor, end, json.dumps(blocks), pg["id"]))
            cursor = end + 1
            engines.add(engine)
        if not attempted:
            raise ValueError("没有待识别页")
        if not succeeded and all(u[0] == pg["ocr_engine"] for u, pg in zip(updates, pages)):
            raise ValueError("未提取到文字，请检查 RapidOCR 安装和原件清晰度")
        text = "\f".join(texts)
        summary = next((ln.strip()[:260] for ln in text.splitlines() if len(ln.strip()) >= 8), doc_row["title"])
        with self.connect(write=True) as db:
            seq = self._next_seq(db)
            changed = db.execute(
                """UPDATE kb_docs SET text_hash=?, summary=?, ocr_engines=?, revision=revision+1,
                   seq=?, updated_at=? WHERE id=? AND revision=?""",
                (self._put_cas_text(text), summary, json.dumps(sorted(engines)), seq, _now(), doc_id, doc_row["revision"]),
            )
            if not changed.rowcount:
                raise ValueError("文档已变更，请刷新后重试")
            db.executemany("UPDATE doc_pages SET ocr_engine=?, char_start=?, char_end=?, blocks_json=? WHERE id=?", updates)
            row = dict(db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone())
        self._index_doc(row, text)
        return {"ok": True, "updated_pages": succeeded, "attempted_pages": attempted,
                "engines": sorted(engines), "doc": self._format_doc(row)}

    def _locate_page_and_bbox(self, doc_id: str, char_start: int, char_end: int) -> tuple[int | None, list[float]]:
        with self.connect() as db:
            pages = db.execute("SELECT page_no, char_start, char_end, blocks_json FROM doc_pages WHERE doc_id=? ORDER BY page_no ASC", (doc_id,)).fetchall()
        for p in pages:
            ps, pe = int(p["char_start"]), int(p["char_end"])
            if ps <= char_start < pe:
                blocks = json.loads(p["blocks_json"] or "[]")
                matched = [b for b in blocks if b["char_end"] > char_start and b["char_start"] < max(char_start + 1, char_end)]
                if matched:
                    box = [min(b["x0"] for b in matched), min(b["y0"] for b in matched), max(b["x1"] for b in matched), max(b["y1"] for b in matched)]
                    return int(p["page_no"]), [round(v, 4) for v in box]
                return int(p["page_no"]), []
        return None, []

    def search_hits(self, query: str, *, domains: tuple[str, ...] = (), limit: int = 12) -> list[dict[str, Any]]:
        flt = RetrievalFilter(namespace=self.namespace, domains=domains, scope="active")
        res = self.pipeline.search_chunks(query, flt, limit=limit, max_excerpt_chars=900)
        out: list[dict[str, Any]] = []
        for h in res.hits:
            doc_id = h.source_id
            page_no, bbox = self._locate_page_and_bbox(doc_id, int(h.char_start), int(h.char_end))
            out.append({
                "doc_id": doc_id,
                "namespace": self.namespace,
                "revision": int(h.revision_id.removeprefix("rev:") or 1),
                "title": h.title,
                "domain": h.domain,
                "section_path": h.section_path,
                "excerpt": h.excerpt,
                "score": round(float(h.score), 4),
                "char_start": int(h.char_start),
                "char_end": int(h.char_end),
                "start_line": int(h.start_line),
                "end_line": int(h.end_line),
                "page_no": page_no or h.page_start,
                "bbox": bbox,
                "page_image_url": f"/api/v1/kb/docs/{doc_id}/pages/{page_no}/image?namespace={self.namespace}" if page_no else "",
                "updated_at": h.updated_at,
            })
        return out

    def rebuild_index(self) -> int:
        """流式分批重建 FTS5 索引（每批 500 篇，避免 5W+ 篇文档一次性 load 进内存导致 OOM）。"""
        if self.index_db_path.exists():
            self.index_db_path.unlink()
        for suffix in ("-wal", "-shm"):
            p = Path(str(self.index_db_path) + suffix)
            if p.exists():
                p.unlink()
        self._init_search_runtime()
        total = 0
        work_keys: list[str] = []
        with self.connect() as db:
            cur = db.execute("SELECT * FROM kb_docs ORDER BY seq ASC")
            while True:
                batch = cur.fetchmany(500)
                if not batch:
                    break
                for r in batch:
                    rd = dict(r)
                    self._index_doc(rd, self._load_cas_text(f"doc:{rd['id']}", str(rd["text_hash"])), defer_relation=True)
                    work_keys.append(f"doc:{rd['id']}")
                    total += 1
        self.refresh_relations(work_keys)
        return total

    def get_kg_graph(
        self,
        *,
        limit_nodes: int = 200,
        query: str = "",
        strand: str = "",
        kind: str = "",
    ) -> dict[str, Any]:
        """按需聚合与受控子图查询（默认上限 200 节点，防止 5W+ 文档全表拉取撑爆浏览器）。"""
        cap = max(10, min(1000, int(limit_nodes or 200)))
        clean_q = (query or "").strip()
        clean_strand = (strand or "").strip()
        clean_kind = (kind or "").strip()
        with self.connect() as db:
            total_nodes = int(db.execute("SELECT COUNT(*) FROM kg_nodes").fetchone()[0])
            total_edges = int(db.execute("SELECT COUNT(*) FROM kg_edges").fetchone()[0])
            # 退化领域节点不进图谱：总数里一并扣除，免得被当成「大库聚合截断」
            lone_domain = _lone_default_domain_id(db)
            if lone_domain:
                total_nodes -= 1
                total_edges -= int(db.execute("SELECT COUNT(*) FROM kg_edges WHERE src=?", (lone_domain,)).fetchone()[0])
            strand_rows = db.execute(
                "SELECT strand, COUNT(*) AS cnt FROM kg_nodes WHERE strand != '' GROUP BY strand ORDER BY cnt DESC LIMIT 60"
            ).fetchall()

            where = ["1=1"]
            params: list[Any] = []
            if clean_q:
                where.append("(label LIKE ? OR strand LIKE ?)")
                like = f"%{clean_q}%"
                params.extend([like, like])
            if clean_strand:
                where.append("strand=?")
                params.append(clean_strand)
            if clean_kind:
                where.append("kind=?")
                params.append(clean_kind)

            def _pick(kind_sql: str, node_cap: int, order: str = "") -> list[sqlite3.Row]:
                if node_cap <= 0:
                    return []
                return db.execute(
                    f"SELECT n.* FROM kg_nodes n WHERE {' AND '.join(where)} AND {kind_sql}{order} LIMIT ?",
                    [*params, node_cap],
                ).fetchall()

            order_by_kind = " ORDER BY CASE n.kind WHEN 'domain' THEN 0 WHEN 'concept' THEN 1 ELSE 2 END, n.updated_at DESC, n.label ASC"
            if clean_kind or clean_q:
                n_rows = _pick("1=1", cap, order_by_kind)
            else:
                # 全景视图按种类分配名额：领域全给、文档约六成、其余给连接度最高的桥接概念——三类节点同屏才连得出边
                domains = [r for r in _pick("n.kind='domain'", cap, order_by_kind) if str(r["id"]) != lone_domain]
                docs = _pick("n.kind NOT IN ('domain','concept')", (cap - len(domains)) * 3 // 5, " ORDER BY n.updated_at DESC, n.label ASC")
                n_rows = domains + docs + _pick(
                    "n.kind='concept'", cap - len(domains) - len(docs),
                    " ORDER BY (SELECT COUNT(*) FROM kg_edges e WHERE e.src=n.id OR e.dst=n.id) DESC, n.label ASC",
                )

            node_ids = [str(r["id"]) for r in n_rows]
            e_rows: list[sqlite3.Row] = []
            if node_ids:
                placeholders = ",".join("?" for _ in node_ids)
                e_rows = db.execute(
                    f"SELECT * FROM kg_edges WHERE src IN ({placeholders}) AND dst IN ({placeholders}) ORDER BY weight DESC LIMIT 1200",
                    [*node_ids, *node_ids],
                ).fetchall()

        return {
            "nodes": [
                {"id": r["id"], "namespace": self.namespace, "kind": r["kind"], "label": r["label"], "strand": r["strand"], "ref_id": r["ref_id"], "meta": json.loads(r["meta_json"] or "{}")}
                for r in n_rows
            ],
            "edges": [
                {"id": r["id"], "namespace": self.namespace, "src": r["src"], "dst": r["dst"], "rel": r["rel"], "weight": float(r["weight"]), "source": r["source"], "note": r["note"]}
                for r in e_rows
            ],
            "total_nodes": total_nodes,
            "total_edges": total_edges,
            "truncated": total_nodes > len(n_rows),
            "strands": [{"strand": str(r["strand"]), "count": int(r["cnt"])} for r in strand_rows],
        }

    def upsert_kg_node(self, *, kind: str = "concept", label: str, strand: str = "未分类", node_id: str = "", ref_id: str = "") -> dict[str, Any]:
        clean_label = (label or "").strip()
        if not clean_label:
            raise ValueError("节点名称不能为空")
        nid = (node_id or _new_id("cpt_")).strip()
        now = _now()
        with self.connect(write=True) as db:
            db.execute(
                """INSERT INTO kg_nodes(id, kind, label, strand, ref_id, meta_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, '{}', ?)
                   ON CONFLICT(id) DO UPDATE SET label=excluded.label, strand=excluded.strand, updated_at=excluded.updated_at""",
                (nid, kind, clean_label, strand or "未分类", ref_id, now),
            )
            r = db.execute("SELECT * FROM kg_nodes WHERE id=?", (nid,)).fetchone()
        return {"id": r["id"], "namespace": self.namespace, "kind": r["kind"], "label": r["label"], "strand": r["strand"], "ref_id": r["ref_id"]}

    def add_kg_edge(self, *, src: str, dst: str, rel: str = "CUSTOM", note: str = "") -> dict[str, Any]:
        rel_u = (rel or "CUSTOM").upper()
        if rel_u not in VALID_KG_RELS:
            rel_u = "CUSTOM"
        if not src or not dst or src == dst:
            raise ValueError("起点和终点节点无效")
        now = _now()
        with self.connect(write=True) as db:
            db.execute(
                """INSERT INTO kg_edges(id, src, dst, rel, weight, source, note, updated_at)
                   VALUES (?, ?, ?, ?, 1.0, 'user', ?, ?)
                   ON CONFLICT(src, dst, rel) DO UPDATE SET note=excluded.note, source='user', updated_at=excluded.updated_at""",
                (_new_id("ke_"), src, dst, rel_u, (note or "").strip(), now),
            )
            r = db.execute("SELECT id, src, dst, rel, weight, source, note FROM kg_edges WHERE src=? AND dst=? AND rel=?", (src, dst, rel_u)).fetchone()
        return {**dict(r), "namespace": self.namespace}

    def delete_kg_edge(self, edge_id: str) -> bool:
        with self.connect(write=True) as db:
            cur = db.execute("DELETE FROM kg_edges WHERE id=? AND source='user'", (edge_id,))
        return cur.rowcount > 0

    def trace_kg_node(self, node_id: str, *, depth: int = 2, limit: int = 80) -> dict[str, Any]:
        """基于 SQLite 索引的局部 BFS 溯源（无需加载全图，毫秒级响应 5W+ 节点图谱）。"""
        cap = max(10, min(300, int(limit or 80)))
        hops = max(1, min(4, int(depth or 2)))
        with self.connect() as db:
            center_row = db.execute("SELECT * FROM kg_nodes WHERE id=?", (node_id,)).fetchone()
            if not center_row:
                return {"center": None, "upstream": [], "downstream": [], "edges": []}

            lone_domain = _lone_default_domain_id(db)
            up_ids: list[str] = []
            up_set: set[str] = set()
            frontier = {node_id}
            for _ in range(hops):
                if not frontier or len(up_ids) >= cap:
                    break
                ph = ",".join("?" for _ in frontier)
                rows = db.execute(
                    f"SELECT src, MAX(weight) AS w FROM kg_edges WHERE dst IN ({ph}) GROUP BY src ORDER BY w DESC, src LIMIT ?",
                    [*frontier, cap - len(up_ids) + 10],
                ).fetchall()
                nxt: set[str] = set()
                for r in rows:
                    sid = str(r["src"])
                    if sid != node_id and sid != lone_domain and sid not in up_set:
                        up_set.add(sid)
                        up_ids.append(sid)
                        nxt.add(sid)
                        if len(up_ids) >= cap:
                            break
                frontier = nxt

            dn_ids: list[str] = []
            dn_set: set[str] = set()
            frontier = {node_id}
            for _ in range(hops):
                if not frontier or len(dn_ids) >= cap:
                    break
                ph = ",".join("?" for _ in frontier)
                rows = db.execute(
                    f"SELECT dst, MAX(weight) AS w FROM kg_edges WHERE src IN ({ph}) GROUP BY dst ORDER BY w DESC, dst LIMIT ?",
                    [*frontier, cap - len(dn_ids) + 10],
                ).fetchall()
                nxt = set()
                for r in rows:
                    did = str(r["dst"])
                    if did != node_id and did not in dn_set:
                        dn_set.add(did)
                        dn_ids.append(did)
                        nxt.add(did)
                        if len(dn_ids) >= cap:
                            break
                frontier = nxt

            keep = [node_id, *up_ids, *dn_ids]
            ph = ",".join("?" for _ in keep)
            n_rows = db.execute(f"SELECT * FROM kg_nodes WHERE id IN ({ph})", keep).fetchall()
            e_rows = db.execute(
                f"SELECT * FROM kg_edges WHERE src IN ({ph}) AND dst IN ({ph}) LIMIT 500",
                [*keep, *keep],
            ).fetchall()

        nmap = {
            str(r["id"]): {
                "id": r["id"], "namespace": self.namespace, "kind": r["kind"],
                "label": r["label"], "strand": r["strand"], "ref_id": r["ref_id"],
                "meta": json.loads(r["meta_json"] or "{}"),
            }
            for r in n_rows
        }
        edges = [
            {
                "id": r["id"], "namespace": self.namespace, "src": r["src"], "dst": r["dst"],
                "rel": r["rel"], "weight": float(r["weight"]), "source": r["source"], "note": r["note"],
            }
            for r in e_rows
        ]
        return {
            "center": nmap.get(node_id),
            "upstream": [nmap[i] for i in up_ids if i in nmap],
            "downstream": [nmap[i] for i in dn_ids if i in nmap],
            "edges": edges,
        }

    def list_changes(self, since_cursor: int = 0, limit: int = 20) -> dict[str, Any]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM kb_docs WHERE seq>? ORDER BY seq ASC LIMIT ?", (int(since_cursor), max(1, min(100, int(limit))))).fetchall()
        items = [self._format_doc(dict(r)) for r in rows]
        return {"items": items, "next_cursor": items[-1]["seq"] if items else since_cursor}

    def stats(self) -> dict[str, Any]:
        """O(1) 空间统计（不再递归扫盘，5W+ 文档与几十万文件下毫秒级响应）。"""
        with self.connect() as db:
            docs = int(db.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0])
            pages = int(db.execute("SELECT COUNT(*) FROM doc_pages").fetchone()[0])
            kg_nodes = int(db.execute("SELECT COUNT(*) FROM kg_nodes").fetchone()[0])
            kg_edges = int(db.execute("SELECT COUNT(*) FROM kg_edges").fetchone()[0])
            kv = db.execute("SELECT v FROM space_kv WHERE k='storage_bytes'").fetchone()
            schema_ver = int(db.execute("SELECT COALESCE(MAX(version), 1) FROM schema_migrations").fetchone()[0])
        return {
            "namespace": self.namespace,
            "physical_dir": str(self.space_dir),
            "docs": docs,
            "pages": pages,
            "kg_nodes": kg_nodes,
            "kg_edges": kg_edges,
            "bytes": int(kv["v"]) if kv else 0,
            "schema_version": schema_ver,
        }


class PureKBStore:
    """全局物理分库管理器：meta.sqlite 管用户/权限/空间目录，spaces/<id>/ 物理隔离每个知识库。"""

    def __init__(self, data_root: Path, *, settings: RuntimeSettings | None = None) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        self.settings = settings or RuntimeSettings.from_env()
        self.meta_db_path = self.data_root / "meta.sqlite"
        self.spaces_root = self.data_root / "spaces"
        self.staging_dir = self.data_root / "staging"
        self.logs_dir = self.data_root / "logs"
        self.backups_dir = self.data_root / "backups"
        self._lock = threading.RLock()
        self._spaces: dict[str, SpaceStore] = {}
        self._executor = ThreadPoolExecutor(max_workers=self.settings.ingest_workers, thread_name_prefix="luma-ingest")

        for d in (self.data_root, self.spaces_root, self.staging_dir, self.logs_dir, self.backups_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._init_meta_schema()
        self._run_meta_migrations()
        self.get_space("default")

    @contextmanager
    def connect_meta(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        def _open() -> sqlite3.Connection:
            conn = sqlite3.connect(str(self.meta_db_path), timeout=max(20.0, self.settings.sqlite_busy_timeout_ms / 1000.0), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            apply_sqlite_pragmas(conn, self.settings)
            return conn

        if write:
            with self._lock:
                conn = _open()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
        else:
            conn = _open()
            try:
                yield conn
            finally:
                conn.close()

    @staticmethod
    def _hash_password(password: str, salt: str | None = None) -> str:
        s = salt or secrets.token_hex(16)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 120_000).hex()
        return f"pbkdf2_sha256${s}${dk}"

    @staticmethod
    def _verify_password(password: str, stored: str) -> bool:
        parts = (stored or "").split("$")
        if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
            return False
        _, salt, expected = parts
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
        return hmac.compare_digest(actual, expected)

    def _init_meta_schema(self) -> None:
        now = _now()
        with self.connect_meta(write=True) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS kb_namespaces (
                    id          TEXT PRIMARY KEY,
                    name        TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    sort_order  INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    id             TEXT PRIMARY KEY,
                    username       TEXT NOT NULL UNIQUE,
                    display_name   TEXT NOT NULL DEFAULT '',
                    password_hash  TEXT NOT NULL,
                    role           TEXT NOT NULL CHECK(role IN ('superadmin','admin','user')),
                    disabled       INTEGER NOT NULL DEFAULT 0,
                    auth_version   INTEGER NOT NULL DEFAULT 1,
                    mcp_token_hash TEXT NOT NULL DEFAULT '',
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_space_acl (
                    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    namespace_id TEXT NOT NULL REFERENCES kb_namespaces(id) ON DELETE CASCADE,
                    can_write    INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, namespace_id)
                );
                CREATE TABLE IF NOT EXISTS auth_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_submissions (
                    id              TEXT PRIMARY KEY,
                    batch_id        TEXT NOT NULL DEFAULT '',
                    namespace_id    TEXT NOT NULL REFERENCES kb_namespaces(id) ON DELETE CASCADE,
                    submitter_id    TEXT NOT NULL,
                    submitter_name  TEXT NOT NULL,
                    file_name       TEXT NOT NULL,
                    relative_path   TEXT NOT NULL DEFAULT '',
                    title           TEXT NOT NULL,
                    domain          TEXT NOT NULL DEFAULT '未分类',
                    tags_json       TEXT NOT NULL DEFAULT '[]',
                    file_size       INTEGER NOT NULL DEFAULT 0,
                    run_ocr         INTEGER NOT NULL DEFAULT 1,
                    preview_text    TEXT NOT NULL DEFAULT '',
                    staged_path     TEXT NOT NULL DEFAULT '',
                    status          TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
                    review_note     TEXT NOT NULL DEFAULT '',
                    reviewer_id     TEXT NOT NULL DEFAULT '',
                    reviewed_at     TEXT NOT NULL DEFAULT '',
                    approved_doc_id TEXT NOT NULL DEFAULT '',
                    created_at      TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS space_sync_sources (
                    namespace_id      TEXT PRIMARY KEY REFERENCES kb_namespaces(id) ON DELETE CASCADE,
                    folder_path       TEXT NOT NULL DEFAULT '',
                    enabled           INTEGER NOT NULL DEFAULT 1,
                    last_sync_at      TEXT NOT NULL DEFAULT '',
                    last_summary_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS chat_sessions (
                    id             TEXT PRIMARY KEY,
                    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title          TEXT NOT NULL,
                    namespace      TEXT NOT NULL DEFAULT '',
                    all_namespaces INTEGER NOT NULL DEFAULT 0,
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_sessions_user ON chat_sessions(user_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id             TEXT PRIMARY KEY,
                    session_id     TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                    role           TEXT NOT NULL CHECK(role IN ('user','assistant')),
                    content        TEXT NOT NULL,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    mode           TEXT NOT NULL DEFAULT '',
                    duration_ms    INTEGER NOT NULL DEFAULT 0,
                    created_at     TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id);
                """
            )
            # 幂等兼容旧库字段迁移
            sub_cols = {r[1] for r in db.execute("PRAGMA table_info(pending_submissions)").fetchall()}
            if "batch_id" not in sub_cols:
                db.execute("ALTER TABLE pending_submissions ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''")
            if "relative_path" not in sub_cols:
                db.execute("ALTER TABLE pending_submissions ADD COLUMN relative_path TEXT NOT NULL DEFAULT ''")
            db.execute(
                "INSERT OR IGNORE INTO kb_namespaces(id, name, description, sort_order, created_at, updated_at) VALUES ('default', '默认知识库', '默认主知识空间', 0, ?, ?)",
                (now, now),
            )
            for k, v in (
                ("auth_enabled", "0"),
                ("auth_secret", secrets.token_hex(32)),
                ("global_auth_version", "1"),
                ("admin_is_default", "1"),
            ):
                db.execute("INSERT OR IGNORE INTO auth_kv(k, v) VALUES (?, ?)", (k, v))
            # 幂等迁移旧库 users 表 CHECK 约束以支持 superadmin / admin / user 三级角色
            u_sql_row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
            if u_sql_row and "'superadmin'" not in str(u_sql_row[0]):
                db.execute("PRAGMA foreign_keys=OFF")
                db.executescript(
                    """
                    CREATE TABLE users_new (
                        id             TEXT PRIMARY KEY,
                        username       TEXT NOT NULL UNIQUE,
                        display_name   TEXT NOT NULL DEFAULT '',
                        password_hash  TEXT NOT NULL,
                        role           TEXT NOT NULL CHECK(role IN ('superadmin','admin','user')),
                        disabled       INTEGER NOT NULL DEFAULT 0,
                        auth_version   INTEGER NOT NULL DEFAULT 1,
                        mcp_token_hash TEXT NOT NULL DEFAULT '',
                        created_at     TEXT NOT NULL,
                        updated_at     TEXT NOT NULL
                    );
                    INSERT INTO users_new SELECT id, username, display_name, password_hash,
                        CASE WHEN id='u_admin' THEN 'superadmin' ELSE role END,
                        disabled, auth_version, mcp_token_hash, created_at, updated_at
                    FROM users;
                    DROP TABLE users;
                    ALTER TABLE users_new RENAME TO users;
                    """
                )
                db.execute("PRAGMA foreign_keys=ON")
            if not db.execute("SELECT 1 FROM users WHERE role='superadmin' LIMIT 1").fetchone():
                if db.execute("SELECT 1 FROM users WHERE id='u_admin'").fetchone():
                    db.execute("UPDATE users SET role='superadmin', display_name='超级管理员' WHERE id='u_admin'")
                else:
                    db.execute(
                        """INSERT INTO users(id, username, display_name, password_hash, role, disabled, auth_version, mcp_token_hash, created_at, updated_at)
                           VALUES ('u_admin', 'admin', '超级管理员', ?, 'superadmin', 0, 1, '', ?, ?)""",
                        (self._hash_password("luma123456"), now, now),
                    )

    def get_space(self, ns_id: str) -> SpaceStore:
        clean = (ns_id or "default").strip() or "default"
        if not _SAFE_NS_RE.match(clean):
            raise ValueError("空间 ID 仅支持字母、数字、下划线和短横线")
        with self._lock:
            if clean not in self._spaces:
                self._spaces[clean] = SpaceStore(clean, self.spaces_root / clean, settings=self.settings)
            return self._spaces[clean]

    # ── 用户与 RBAC 空间授权 ──────────────────────────────────────────
    def get_default_admin(self) -> dict[str, Any]:
        with self.connect_meta() as db:
            r = db.execute("SELECT * FROM users WHERE role='superadmin' AND disabled=0 ORDER BY created_at ASC LIMIT 1").fetchone()
        return self._format_user(dict(r)) if r else {"id": "u_admin", "username": "admin", "display_name": "超级管理员", "role": "superadmin", "disabled": False, "has_mcp_token": False, "spaces": []}

    def _format_user(self, row: dict[str, Any], spaces: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"] or row["username"],
            "role": row["role"],
            "disabled": bool(row["disabled"]),
            "has_mcp_token": bool(row.get("mcp_token_hash")),
            "spaces": spaces if spaces is not None else [],
            "created_at": row.get("created_at", ""),
            "updated_at": row.get("updated_at", ""),
        }

    def get_user_by_id(self, uid: str) -> dict[str, Any] | None:
        with self.connect_meta() as db:
            r = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not r:
                return None
            acl = [dict(a) for a in db.execute("SELECT namespace_id, can_write FROM user_space_acl WHERE user_id=?", (uid,)).fetchall()]
        return self._format_user(dict(r), acl)

    def list_users(self) -> list[dict[str, Any]]:
        with self.connect_meta() as db:
            rows = db.execute("SELECT * FROM users ORDER BY CASE role WHEN 'superadmin' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END, created_at ASC").fetchall()
            acls = db.execute("SELECT user_id, namespace_id, can_write FROM user_space_acl").fetchall()
        acl_map: dict[str, list[dict[str, Any]]] = {}
        for a in acls:
            acl_map.setdefault(a["user_id"], []).append({"namespace_id": a["namespace_id"], "can_write": bool(a["can_write"])})
        return [self._format_user(dict(r), acl_map.get(r["id"], [])) for r in rows]

    def create_user(
        self,
        *,
        username: str,
        password: str,
        role: str = "user",
        display_name: str = "",
        spaces: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        u = (username or "").strip()
        if len(u) < 2:
            raise ValueError("用户名至少 2 个字符")
        if len(password or "") < 6:
            raise ValueError("密码至少 6 位")
        clean_role = role if role in ("superadmin", "admin", "user") else "user"
        uid = _new_id("u_")
        now = _now()
        with self.connect_meta(write=True) as db:
            if db.execute("SELECT 1 FROM users WHERE username=?", (u,)).fetchone():
                raise ValueError(f"用户名 '{u}' 已存在")
            db.execute(
                """INSERT INTO users(id, username, display_name, password_hash, role, disabled, auth_version, mcp_token_hash, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 0, 1, '', ?, ?)""",
                (uid, u, (display_name or u).strip(), self._hash_password(password), clean_role, now, now),
            )
            if clean_role in ("admin", "user") and spaces:
                for sp in spaces:
                    ns_id = str(sp.get("namespace_id") or "").strip()
                    if ns_id and db.execute("SELECT 1 FROM kb_namespaces WHERE id=?", (ns_id,)).fetchone():
                        db.execute(
                            "INSERT OR REPLACE INTO user_space_acl(user_id, namespace_id, can_write) VALUES (?, ?, ?)",
                            (uid, ns_id, 1 if sp.get("can_write") else 0),
                        )
        return self.get_user_by_id(uid)  # type: ignore

    def update_user(
        self,
        uid: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        disabled: bool | None = None,
        new_password: str | None = None,
        spaces: list[dict[str, Any]] | None = None,
        revoke_sessions: bool = False,
        rotate_mcp_token: bool = False,
        revoke_mcp_token: bool = False,
    ) -> dict[str, Any]:
        issued_token = ""
        now = _now()
        with self.connect_meta(write=True) as db:
            cur = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not cur:
                raise ValueError("用户不存在")
            if display_name is not None:
                db.execute("UPDATE users SET display_name=?, updated_at=? WHERE id=?", (display_name.strip() or cur["username"], now, uid))
            if role in ("superadmin", "admin", "user"):
                if cur["role"] == "superadmin" and role != "superadmin":
                    supers = int(db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND disabled=0 AND id<>?", (uid,)).fetchone()[0])
                    if supers == 0:
                        raise ValueError("系统至少需保留 1 个可用超级管理员")
                db.execute("UPDATE users SET role=?, updated_at=? WHERE id=?", (role, now, uid))
            if disabled is not None:
                if disabled and cur["role"] == "superadmin":
                    supers = int(db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND disabled=0 AND id<>?", (uid,)).fetchone()[0])
                    if supers == 0:
                        raise ValueError("不能禁用最后一个超级管理员")
                db.execute("UPDATE users SET disabled=?, auth_version=auth_version+1, updated_at=? WHERE id=?", (1 if disabled else 0, now, uid))
            if new_password:
                if len(new_password) < 6:
                    raise ValueError("新密码至少 6 位")
                db.execute(
                    "UPDATE users SET password_hash=?, auth_version=auth_version+1, updated_at=? WHERE id=?",
                    (self._hash_password(new_password), now, uid),
                )
                if cur["username"] == "admin":
                    db.execute("INSERT OR REPLACE INTO auth_kv(k, v) VALUES ('admin_is_default', '0')")
            if revoke_sessions:
                db.execute("UPDATE users SET auth_version=auth_version+1, updated_at=? WHERE id=?", (now, uid))
            if spaces is not None:
                db.execute("DELETE FROM user_space_acl WHERE user_id=?", (uid,))
                for sp in spaces:
                    ns_id = str(sp.get("namespace_id") or "").strip()
                    if ns_id and db.execute("SELECT 1 FROM kb_namespaces WHERE id=?", (ns_id,)).fetchone():
                        db.execute(
                            "INSERT OR REPLACE INTO user_space_acl(user_id, namespace_id, can_write) VALUES (?, ?, ?)",
                            (uid, ns_id, 1 if sp.get("can_write") else 0),
                        )
            if rotate_mcp_token:
                issued_token = "lma_" + secrets.token_urlsafe(24)
                th = hashlib.sha256(issued_token.encode("utf-8")).hexdigest()
                db.execute("UPDATE users SET mcp_token_hash=?, updated_at=? WHERE id=?", (th, now, uid))
            elif revoke_mcp_token:
                db.execute("UPDATE users SET mcp_token_hash='', updated_at=? WHERE id=?", (now, uid))
        out = self.get_user_by_id(uid)
        assert out is not None
        if issued_token:
            out["mcp_token"] = issued_token
        return out

    def delete_user(self, uid: str) -> bool:
        with self.connect_meta(write=True) as db:
            cur = db.execute("SELECT role FROM users WHERE id=?", (uid,)).fetchone()
            if not cur:
                return False
            if cur["role"] == "superadmin":
                supers = int(db.execute("SELECT COUNT(*) FROM users WHERE role='superadmin' AND disabled=0 AND id<>?", (uid,)).fetchone()[0])
                if supers == 0:
                    raise ValueError("不能删除最后一个超级管理员")
            db.execute("DELETE FROM users WHERE id=?", (uid,))
        return True

    def allowed_space_ids(self, user: dict[str, Any], *, require_write: bool = False) -> list[str]:
        role = user.get("role")
        # 物理数据节点收到来自统一网关的 HMAC 可信上下文时，直接放行本节点承载的空间
        if user.get("trusted_from_gateway"):
            if role == "user" and require_write:
                return []
            with self.connect_meta() as db:
                rows = db.execute("SELECT id FROM kb_namespaces ORDER BY sort_order ASC, created_at ASC").fetchall()
            ids = [str(r["id"]) for r in rows]
            # 同时发现已 rsync 拷贝到 spaces/<id>/ 但尚未登记到本节点 meta.sqlite 的物理空间
            if self.spaces_root.is_dir():
                for sub in sorted(self.spaces_root.iterdir()):
                    if sub.is_dir() and _SAFE_NS_RE.match(sub.name) and sub.name not in ids:
                        ids.append(sub.name)
            return ids
        with self.connect_meta() as db:
            if role == "superadmin":
                rows = db.execute("SELECT id FROM kb_namespaces ORDER BY sort_order ASC, created_at ASC").fetchall()
                return [str(r["id"]) for r in rows]
            if role == "user" and require_write:
                return []
            rows = db.execute("SELECT namespace_id FROM user_space_acl WHERE user_id=?", (user["id"],)).fetchall()
            return [str(r["namespace_id"]) for r in rows]

    def require_space(self, user: dict[str, Any], ns_id: str, *, write: bool = False) -> SpaceStore:
        clean = (ns_id or "").strip()
        if user.get("trusted_from_gateway") and clean and _SAFE_NS_RE.match(clean):
            if user.get("role") == "user" and write:
                raise PermissionDenied(f"无权写入知识库 '{clean}'")
            now = _now()
            with self.connect_meta(write=True) as db:
                db.execute(
                    "INSERT OR IGNORE INTO kb_namespaces(id, name, description, sort_order, created_at, updated_at) VALUES (?, ?, '', 10, ?, ?)",
                    (clean, clean, now, now),
                )
            return self.get_space(clean)
        allowed = self.allowed_space_ids(user, require_write=write)
        if not clean:
            if not allowed:
                raise PermissionDenied("当前账号尚未分配任何可访问的知识库，请联系管理员授权")
            clean = allowed[0]
        if clean not in allowed:
            raise PermissionDenied(f"无权{'写入' if write else '访问'}知识库 '{clean}'")
        return self.get_space(clean)

    def resolve_doc_space(self, user: dict[str, Any], doc_id: str, *, namespace: str = "", write: bool = False) -> SpaceStore | None:
        if namespace:
            sp = self.require_space(user, namespace, write=write)
            return sp if sp.has_document(doc_id) else None
        for ns_id in self.allowed_space_ids(user, require_write=write):
            sp = self.get_space(ns_id)
            if sp.has_document(doc_id):
                return sp
        return None

    # ── 认证与会话签名 ────────────────────────────────────────────────
    def get_auth_config(self) -> dict[str, Any]:
        with self.connect_meta() as db:
            kv = {r["k"]: r["v"] for r in db.execute("SELECT k, v FROM auth_kv").fetchall()}
        return {
            "enabled": kv.get("auth_enabled", "0") == "1",
            "is_default_creds": kv.get("admin_is_default", "0") == "1",
            "global_version": int(kv.get("global_auth_version", "1") or "1"),
        }

    def update_global_auth(self, *, enabled: bool | None = None, revoke_all: bool = False) -> dict[str, Any]:
        with self.connect_meta(write=True) as db:
            if enabled is not None:
                db.execute("INSERT OR REPLACE INTO auth_kv(k, v) VALUES ('auth_enabled', ?)", ("1" if enabled else "0",))
            if revoke_all:
                row = db.execute("SELECT v FROM auth_kv WHERE k='global_auth_version'").fetchone()
                nxt = str((int(row["v"]) if row else 1) + 1)
                db.execute("INSERT OR REPLACE INTO auth_kv(k, v) VALUES ('global_auth_version', ?)", (nxt,))
                db.execute("INSERT OR REPLACE INTO auth_kv(k, v) VALUES ('auth_secret', ?)", (secrets.token_hex(32),))
        return self.get_auth_config()

    def verify_credentials(self, username: str, password: str) -> dict[str, Any] | None:
        with self.connect_meta() as db:
            r = db.execute("SELECT * FROM users WHERE username=?", ((username or "").strip(),)).fetchone()
        if not r or int(r["disabled"]) == 1:
            return None
        if not self._verify_password(password or "", str(r["password_hash"])):
            return None
        return self.get_user_by_id(str(r["id"]))

    def sign_session_token(self, user: dict[str, Any], ttl_seconds: int = 30 * 86400) -> str:
        with self.connect_meta() as db:
            kv = {r["k"]: r["v"] for r in db.execute("SELECT k, v FROM auth_kv").fetchall()}
            u_row = db.execute("SELECT auth_version FROM users WHERE id=?", (user["id"],)).fetchone()
        payload = json.dumps(
            {
                "uid": user["id"],
                "u": user["username"],
                "r": user["role"],
                "v": int(u_row["auth_version"]) if u_row else 1,
                "gv": int(kv.get("global_auth_version", "1") or "1"),
                "exp": int(time.time()) + ttl_seconds,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        sig = hmac.new(kv["auth_secret"].encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}"

    def verify_session_token(self, token: str) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        b64, sig = token.split(".", 1)
        try:
            with self.connect_meta() as db:
                kv = {r["k"]: r["v"] for r in db.execute("SELECT k, v FROM auth_kv").fetchall()}
                expected = hmac.new(kv["auth_secret"].encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(sig, expected):
                    return None
                pad = "=" * ((4 - len(b64) % 4) % 4)
                data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
                if int(data.get("exp") or 0) < int(time.time()):
                    return None
                if int(data.get("gv") or 0) != int(kv.get("global_auth_version", "1") or "1"):
                    return None
                u_row = db.execute("SELECT * FROM users WHERE id=? AND disabled=0", (str(data.get("uid") or ""),)).fetchone()
                if not u_row or int(u_row["auth_version"]) != int(data.get("v") or 0):
                    return None
            return self.get_user_by_id(str(u_row["id"]))
        except Exception:
            return None

    def verify_mcp_bearer(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        th = hashlib.sha256(token.strip().encode("utf-8")).hexdigest()
        with self.connect_meta() as db:
            r = db.execute("SELECT id FROM users WHERE mcp_token_hash=? AND disabled=0", (th,)).fetchone()
        return self.get_user_by_id(str(r["id"])) if r else None

    # ── 空间目录管理（仅管理员可增删，普通用户仅看已授权） ─────────────
    def list_namespaces(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        allowed = set(self.allowed_space_ids(user))
        acl_write: dict[str, bool] = {}
        if user.get("role") in ("superadmin", "admin"):
            acl_write = {ns: True for ns in allowed}
        else:
            for item in user.get("spaces") or []:
                acl_write[str(item["namespace_id"])] = bool(item.get("can_write"))
        with self.connect_meta() as db:
            rows = db.execute("SELECT * FROM kb_namespaces ORDER BY sort_order ASC, created_at ASC").fetchall()
        out = []
        for r in rows:
            rd = dict(r)
            nid = str(rd["id"])
            if nid not in allowed:
                continue
            node_id = str(rd.get("node_id") or "local")
            read_only = bool(rd.get("read_only") or 0)
            if node_id == "local":
                sp = self.get_space(nid)
                doc_cnt = sp.doc_count()
                phys_dir = str(sp.space_dir)
            else:
                doc_cnt = None
                phys_dir = f"remote://{node_id}/spaces/{nid}/"
            out.append({
                **rd,
                "node_id": node_id,
                "read_only": read_only,
                "doc_count": doc_cnt,
                "can_write": acl_write.get(nid, False) and not read_only,
                "physical_dir": phys_dir,
            })
        return out

    def create_namespace(self, user: dict[str, Any], *, name: str, description: str = "", ns_id: str = "") -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可创建知识库空间")
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("空间名称不能为空")
        nid = (ns_id or _new_id("ns_")).strip()
        if not _SAFE_NS_RE.match(nid):
            raise ValueError("空间 ID 仅支持字母、数字、下划线和短横线")
        now = _now()
        with self.connect_meta(write=True) as db:
            db.execute(
                "INSERT INTO kb_namespaces(id, name, description, sort_order, created_at, updated_at) VALUES (?, ?, ?, 10, ?, ?)",
                (nid, clean_name, (description or "").strip(), now, now),
            )
            row = dict(db.execute("SELECT * FROM kb_namespaces WHERE id=?", (nid,)).fetchone())
        sp = self.get_space(nid)
        return {**row, "doc_count": 0, "can_write": True, "physical_dir": str(sp.space_dir)}

    def delete_namespace(self, user: dict[str, Any], ns_id: str) -> bool:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可删除知识库空间")
        if ns_id == "default":
            raise ValueError("默认知识空间不可删除")
        with self._lock:
            self._spaces.pop(ns_id, None)
            sp_dir = self.spaces_root / ns_id
            if sp_dir.is_dir():
                shutil.rmtree(sp_dir, ignore_errors=True)
        with self.connect_meta(write=True) as db:
            cur = db.execute("DELETE FROM kb_namespaces WHERE id=?", (ns_id,))
        return cur.rowcount > 0

    # ── 带权限隔离的检索与聚合 ────────────────────────────────────────
    def search(
        self,
        user: dict[str, Any],
        query: str,
        *,
        namespace: str = "",
        all_namespaces: bool = False,
        domains: list[str] | None = None,
        limit: int = 12,
    ) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"query": q, "hits": [], "total": 0}
        allowed = self.allowed_space_ids(user)
        if not allowed:
            return {"query": q, "hits": [], "total": 0}
        if all_namespaces:
            targets = allowed
        else:
            ns = (namespace or allowed[0]).strip()
            if ns not in allowed:
                raise PermissionDenied(f"无权检索知识库 '{ns}'")
            targets = [ns]
        dom_tuple = tuple(d.strip() for d in (domains or []) if d.strip())
        hits: list[dict[str, Any]] = []
        for ns in targets:
            hits.extend(self.get_space(ns).search_hits(q, domains=dom_tuple, limit=limit))
        hits.sort(key=lambda x: -x["score"])
        trimmed = hits[: max(1, min(50, int(limit)))]
        return {"query": q, "hits": trimmed, "total": len(trimmed)}

    def rebuild_indexes(self, user: dict[str, Any], namespace: str = "") -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可重建索引")
        targets = [namespace] if namespace else self.allowed_space_ids(user)
        total = sum(self.get_space(ns).rebuild_index() for ns in targets)
        return {"ok": True, "reindexed_spaces": len(targets), "reindexed_docs": total}

    def chat_suggestions(self, user: dict[str, Any], *, limit: int = 3) -> list[str]:
        """检索页空态的建议提问：取图谱里连接度最高的文档标题（通顺可读，且一发问即有引用可溯源）。"""
        ph = ",".join("?" for _ in AUTO_KG_RELS)
        rows: list[tuple[str, int]] = []
        for ns in self.allowed_space_ids(user):
            with self.get_space(ns).connect() as db:
                rows.extend(
                    (str(title), int(cnt))
                    for title, cnt in db.execute(
                        f"""SELECT MAX(label), SUM(cnt) FROM (
                                SELECT n.id, n.label, COUNT(*) AS cnt FROM kg_nodes n JOIN kg_edges e ON e.src=n.id
                                 WHERE n.kind='doc' AND e.source='auto' AND e.rel IN ({ph}) GROUP BY n.id
                                UNION ALL
                                SELECT n.id, n.label, COUNT(*) FROM kg_nodes n JOIN kg_edges e ON e.dst=n.id
                                 WHERE n.kind='doc' AND e.source='auto' AND e.rel IN ({ph}) GROUP BY n.id
                            ) GROUP BY id ORDER BY 2 DESC, label LIMIT ?""",
                        (*AUTO_KG_RELS, *AUTO_KG_RELS, max(1, min(40, int(limit))) * 4),  # 多取以便同题多版本去重后仍够数
                    ).fetchall()
                )
        rows.sort(key=lambda r: (-r[1], r[0]))
        out: list[str] = []
        for title, _ in rows:  # 同题多版本的文档只提示一次
            prompt = title if len(title) <= 26 else title[:26] + "…"
            if prompt not in out:
                out.append(prompt)
            if len(out) >= limit:
                break
        return out

    # ── 全局模型配置与存储概况 ────────────────────────────────────────
    def get_model_config(self) -> dict[str, Any]:
        with self.connect_meta() as db:
            row = db.execute("SELECT v FROM settings_kv WHERE k='llm_config'").fetchone()
        cfg = json.loads(row["v"]) if row else {}
        return {
            "enabled": bool(cfg.get("enabled")),
            "protocol": str(cfg.get("protocol") or "openai"),
            "base_url": str(cfg.get("base_url") or ""),
            "model_id": str(cfg.get("model_id") or ""),
            "api_key": str(cfg.get("api_key") or ""),
            "has_api_key": bool(cfg.get("api_key")),
        }

    def save_model_config(self, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可修改全局模型配置")
        cur = self.get_model_config()
        api_key = str(payload.get("api_key") or "").strip()
        if not api_key and payload.get("keep_existing_key", True):
            api_key = cur["api_key"]
        cfg = {
            "enabled": bool(payload.get("enabled", True)),
            "protocol": str(payload.get("protocol") or "openai").strip().lower(),
            "base_url": str(payload.get("base_url") or "").strip().rstrip("/"),
            "model_id": str(payload.get("model_id") or "").strip(),
            "api_key": api_key,
        }
        with self.connect_meta(write=True) as db:
            db.execute("INSERT OR REPLACE INTO settings_kv(k, v) VALUES ('llm_config', ?)", (json.dumps(cfg, ensure_ascii=False),))
        out = self.get_model_config()
        out.pop("api_key", None)
        return out

    def storage_status(self, user: dict[str, Any]) -> dict[str, Any]:
        allowed = self.allowed_space_ids(user)
        space_stats = [self.get_space(ns).stats() for ns in allowed]
        sp0 = self.get_space(allowed[0]) if allowed else self.get_space("default")
        return {
            "data_root": str(self.data_root),
            "backend_dir": str(Path(__file__).resolve().parent),
            "isolation": "physical_per_space",
            "docs": sum(s["docs"] for s in space_stats),
            "pages": sum(s["pages"] for s in space_stats),
            "kg_nodes": sum(s["kg_nodes"] for s in space_stats),
            "kg_edges": sum(s["kg_edges"] for s in space_stats),
            "spaces": space_stats,
            "ocr": ocr_capabilities(),
            "plugins": {
                "processor": sp0.processor.capabilities.name,
                "lexical": sp0.lexical.capabilities.name,
                "vector": sp0.vector.capabilities.name,
                "rankers": [r.capabilities.name for r in sp0.rankers],
                "relation": sp0.relation.capabilities.name,
            },
        }

    # ── 用户上传待审队列（管理员审核后方可入库） ───────────────────────
    def _format_submission(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "batch_id": row.get("batch_id") or "",
            "namespace": row["namespace_id"],
            "submitter_id": row["submitter_id"],
            "submitter_name": row["submitter_name"],
            "file_name": row["file_name"],
            "title": row["title"],
            "domain": row["domain"],
            "tags": json.loads(row.get("tags_json") or "[]"),
            "file_size": int(row.get("file_size") or 0),
            "run_ocr": bool(row.get("run_ocr", 1)),
            "preview_text": row.get("preview_text") or "",
            "status": row["status"],
            "review_note": row.get("review_note") or "",
            "reviewer_id": row.get("reviewer_id") or "",
            "reviewed_at": row.get("reviewed_at") or "",
            "approved_doc_id": row.get("approved_doc_id") or "",
            "created_at": row["created_at"],
        }

    def submit_pending_document(
        self,
        user: dict[str, Any],
        *,
        namespace: str,
        file_name: str,
        data: bytes,
        title: str = "",
        domain: str = "未分类",
        tags: list[str] | None = None,
        run_ocr: bool = True,
        batch_id: str = "",
        relative_path: str = "",
    ) -> dict[str, Any]:
        if user.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("普通用户为只读权限，无法导入知识")
        sp = self.require_space(user, namespace, write=True)
        sub_id = _new_id("sub_")
        safe_name = Path(file_name or "document.txt").name
        stage_dir = self.staging_dir / sub_id
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged_file = stage_dir / safe_name
        staged_file.write_bytes(data)

        preview = ""
        ext = staged_file.suffix.lower()
        if ext in (".txt", ".md", ".markdown", ".csv", ".json", ".html", ".htm"):
            preview = data.decode("utf-8", errors="ignore").strip()[:300]
        else:
            preview = f"待审核文档：{safe_name}（{len(data)} 字节）"

        clean_title = _infer_title_from_text_or_name(title, safe_name, preview if ext in (".txt", ".md", ".markdown") else "")
        clean_domain = _infer_domain_from_relpath(relative_path, domain)
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        now = _now()
        with self.connect_meta(write=True) as db:
            db.execute(
                """INSERT INTO pending_submissions(
                    id, batch_id, namespace_id, submitter_id, submitter_name, file_name, relative_path, title, domain, tags_json,
                    file_size, run_ocr, preview_text, staged_path, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    sub_id,
                    (batch_id or "").strip(),
                    sp.namespace,
                    user["id"],
                    user.get("display_name") or user.get("username") or "用户",
                    safe_name,
                    (relative_path or "").strip(),
                    clean_title,
                    clean_domain,
                    json.dumps(clean_tags, ensure_ascii=False),
                    len(data),
                    1 if run_ocr else 0,
                    preview,
                    str(staged_file),
                    now,
                ),
            )
            row = dict(db.execute("SELECT * FROM pending_submissions WHERE id=?", (sub_id,)).fetchone())
        return self._format_submission(row)

    def list_submissions(self, user: dict[str, Any], *, status: str = "", namespace: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if user.get("role") != "superadmin":
            clauses.append("submitter_id=?")
            params.append(user["id"])
        if status in ("pending", "approved", "rejected"):
            clauses.append("status=?")
            params.append(status)
        if namespace:
            clauses.append("namespace_id=?")
            params.append(namespace)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connect_meta() as db:
            rows = db.execute(f"SELECT * FROM pending_submissions{where} ORDER BY created_at DESC LIMIT 200", params).fetchall()
        return [self._format_submission(dict(r)) for r in rows]

    def pending_submission_count(self, user: dict[str, Any]) -> int:
        with self.connect_meta() as db:
            if user.get("role") == "superadmin":
                return int(db.execute("SELECT COUNT(*) FROM pending_submissions WHERE status='pending'").fetchone()[0])
            return int(db.execute("SELECT COUNT(*) FROM pending_submissions WHERE status='pending' AND submitter_id=?", (user["id"],)).fetchone()[0])

    def approve_submission(self, user: dict[str, Any], sub_id: str, *, review_note: str = "", override_domain: str = "") -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可审核入库")
        with self.connect_meta() as db:
            row = db.execute("SELECT * FROM pending_submissions WHERE id=?", (sub_id,)).fetchone()
        if not row:
            raise ValueError("待审记录不存在")
        if row["status"] != "pending":
            raise ValueError(f"该记录已处理（当前状态：{row['status']}）")
        staged = Path(str(row["staged_path"]))
        if not staged.is_file():
            raise ValueError("暂存文件已丢失，无法入库")
        data = staged.read_bytes()
        sp = self.get_space(str(row["namespace_id"]))
        final_domain = (override_domain or "").strip() or str(row["domain"])
        res = sp.import_document(
            file_name=str(row["file_name"]),
            data=data,
            title=str(row["title"]),
            domain=final_domain,
            tags=json.loads(row["tags_json"] or "[]"),
            run_ocr=bool(row["run_ocr"]),
            relative_path=str(row["relative_path"] or ""),
        )
        now = _now()
        doc_id = str((res.get("doc") or {}).get("id") or "")
        with self.connect_meta(write=True) as db:
            db.execute(
                """UPDATE pending_submissions
                   SET status='approved', review_note=?, reviewer_id=?, reviewed_at=?, approved_doc_id=?, staged_path=''
                   WHERE id=?""",
                ((review_note or "").strip(), user["id"], now, doc_id, sub_id),
            )
            updated = dict(db.execute("SELECT * FROM pending_submissions WHERE id=?", (sub_id,)).fetchone())
        shutil.rmtree(self.staging_dir / sub_id, ignore_errors=True)
        return {"submission": self._format_submission(updated), "import_result": res}

    def reject_submission(self, user: dict[str, Any], sub_id: str, *, review_note: str = "") -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可驳回待审文件")
        now = _now()
        with self.connect_meta(write=True) as db:
            row = db.execute("SELECT * FROM pending_submissions WHERE id=?", (sub_id,)).fetchone()
            if not row:
                raise ValueError("待审记录不存在")
            if row["status"] != "pending":
                raise ValueError(f"该记录已处理（当前状态：{row['status']}）")
            db.execute(
                """UPDATE pending_submissions
                   SET status='rejected', review_note=?, reviewer_id=?, reviewed_at=?, staged_path=''
                   WHERE id=?""",
                ((review_note or "").strip(), user["id"], now, sub_id),
            )
            updated = dict(db.execute("SELECT * FROM pending_submissions WHERE id=?", (sub_id,)).fetchone())
        shutil.rmtree(self.staging_dir / sub_id, ignore_errors=True)
        return self._format_submission(updated)

    def batch_review_submissions(
        self,
        user: dict[str, Any],
        *,
        sub_ids: list[str],
        action: str,
        review_note: str = "",
        override_domain: str = "",
    ) -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可批量审核")
        act = (action or "").strip().lower()
        if act not in ("approve", "reject"):
            raise ValueError("action 须为 approve 或 reject")
        succeeded, failed = [], []
        for sid in sub_ids:
            try:
                if act == "approve":
                    res = self.approve_submission(user, sid, review_note=review_note, override_domain=override_domain)
                    succeeded.append({"id": sid, "status": "approved", "doc_id": res["submission"]["approved_doc_id"]})
                else:
                    self.reject_submission(user, sid, review_note=review_note)
                    succeeded.append({"id": sid, "status": "rejected"})
            except Exception as exc:
                failed.append({"id": sid, "error": str(exc)})
        return {"action": act, "succeeded": len(succeeded), "failed": len(failed), "items": succeeded, "errors": failed}

    # ── ZIP 压缩包安全拆包批量入库 / 批量送审 ─────────────────────────
    def ingest_zip_archive(
        self,
        user: dict[str, Any],
        *,
        namespace: str,
        zip_bytes: bytes,
        default_domain: str = "未分类",
        tags: list[str] | None = None,
        run_ocr: bool = True,
        batch_id: str = "",
    ) -> dict[str, Any]:
        import io

        if user.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("普通用户仅拥有检索与阅读权限，无法导入文件")
        is_super = user.get("role") == "superadmin"
        sp = self.require_space(user, namespace, write=True)
        bid = (batch_id or _new_id("bat_")).strip()
        imported, duplicates, submitted, skipped = 0, 0, 0, 0
        items: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
        except Exception as exc:
            raise ValueError(f"ZIP 文件损坏或格式无效: {exc}")

        with zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename.replace("\\", "/")
                parts = [seg for seg in rel.split("/") if seg]
                if not parts or any(seg == ".." for seg in parts):
                    skipped += 1
                    continue
                if any(seg == "__MACOSX" or seg.startswith(".") for seg in parts):
                    skipped += 1
                    continue
                ext = Path(parts[-1]).suffix.lower()
                if ext not in SUPPORTED_UPLOAD_EXTS or info.file_size > 50 * 1024 * 1024 or info.file_size == 0:
                    skipped += 1
                    continue
                try:
                    raw = zf.read(info)
                    if is_super:
                        res = sp.import_document(
                            file_name=parts[-1],
                            data=raw,
                            domain=default_domain,
                            tags=tags,
                            run_ocr=run_ocr,
                            relative_path=rel,
                        )
                        if res.get("duplicate"):
                            duplicates += 1
                            items.append({"relative_path": rel, "status": "duplicate", "doc": res["doc"]})
                        else:
                            imported += 1
                            items.append({"relative_path": rel, "status": "imported", "doc": res["doc"]})
                    else:
                        sub = self.submit_pending_document(
                            user,
                            namespace=sp.namespace,
                            file_name=parts[-1],
                            data=raw,
                            domain=default_domain,
                            tags=tags,
                            run_ocr=run_ocr,
                            batch_id=bid,
                            relative_path=rel,
                        )
                        submitted += 1
                        items.append({"relative_path": rel, "status": "pending", "submission": sub})
                except Exception as exc:
                    errors.append({"relative_path": rel, "error": str(exc)})

        return {
            "archive": True,
            "pending": not is_super,
            "batch_id": bid,
            "namespace": sp.namespace,
            "imported": imported,
            "duplicates": duplicates,
            "submitted": submitted,
            "skipped": skipped,
            "errors": errors,
            "items": items,
        }

    # ── 本地目录挂载与增量同步（管理员） ──────────────────────────────
    def get_sync_source(self, user: dict[str, Any], ns_id: str) -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可查看目录同步配置")
        sp = self.require_space(user, ns_id, write=True)
        with self.connect_meta() as db:
            row = db.execute("SELECT * FROM space_sync_sources WHERE namespace_id=?", (sp.namespace,)).fetchone()
        if not row:
            return {"namespace": sp.namespace, "folder_path": "", "enabled": False, "last_sync_at": "", "last_summary": {}}
        return {
            "namespace": sp.namespace,
            "folder_path": row["folder_path"],
            "enabled": bool(row["enabled"]),
            "last_sync_at": row["last_sync_at"],
            "last_summary": json.loads(row["last_summary_json"] or "{}"),
        }

    def set_sync_source(self, user: dict[str, Any], ns_id: str, *, folder_path: str, enabled: bool = True) -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可配置目录同步")
        sp = self.require_space(user, ns_id, write=True)
        clean_path = (folder_path or "").strip()
        if clean_path:
            resolved = Path(clean_path).expanduser().resolve()
            if not resolved.is_dir():
                raise ValueError(f"本地目录不存在：{clean_path}")
            clean_path = str(resolved)
        with self.connect_meta(write=True) as db:
            db.execute(
                """INSERT INTO space_sync_sources(namespace_id, folder_path, enabled, last_sync_at, last_summary_json)
                   VALUES (?, ?, ?, '', '{}')
                   ON CONFLICT(namespace_id) DO UPDATE SET folder_path=excluded.folder_path, enabled=excluded.enabled""",
                (sp.namespace, clean_path, 1 if (enabled and bool(clean_path)) else 0),
            )
        return self.get_sync_source(user, sp.namespace)

    def sync_space_folder(self, user: dict[str, Any], ns_id: str, *, run_ocr: bool = True) -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可执行目录增量同步")
        cfg = self.get_sync_source(user, ns_id)
        folder = Path(cfg["folder_path"]) if cfg["folder_path"] else None
        if not cfg["enabled"] or not folder or not folder.is_dir():
            raise ValueError("尚未配置有效的本地源目录")
        sp = self.require_space(user, ns_id, write=True)
        t0 = time.monotonic()
        imported = updated = duplicates = skipped = 0
        errors: list[dict[str, str]] = []

        for p in sorted(folder.rglob("*")):
            if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(folder.resolve()):
                continue
            rel = p.relative_to(folder).as_posix()
            parts = rel.split("/")
            if any(seg.startswith(".") or seg in ("__pycache__", "__MACOSX", "node_modules") for seg in parts):
                skipped += 1
                continue
            if p.suffix.lower() not in SUPPORTED_UPLOAD_EXTS:
                skipped += 1
                continue
            try:
                if p.stat().st_size > 50 * 1024 * 1024:
                    skipped += 1
                    continue
                raw = p.read_bytes()
                if not raw or len(raw) > 50 * 1024 * 1024:
                    skipped += 1
                    continue
                res = sp.import_document(
                    file_name=p.name,
                    data=raw,
                    domain="auto",
                    run_ocr=run_ocr,
                    relative_path=rel,
                    source_key=hashlib.sha256(os.fsencode(p.resolve())).hexdigest(),
                )
                if res.get("duplicate"):
                    duplicates += 1
                elif res.get("updated"):
                    updated += 1
                else:
                    imported += 1
            except Exception as exc:
                errors.append({"relative_path": rel, "error": str(exc)})

        summary = {
            "folder_path": str(folder),
            "imported": imported,
            "updated": updated,
            "failed": len(errors),
            "duplicates": duplicates,
            "skipped": skipped,
            "errors": errors[:20],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
        now = _now()
        with self.connect_meta(write=True) as db:
            db.execute(
                "UPDATE space_sync_sources SET last_sync_at=?, last_summary_json=? WHERE namespace_id=?",
                (now, json.dumps(summary, ensure_ascii=False), sp.namespace),
            )
        return {"namespace": sp.namespace, "synced_at": now, **summary}

    def _run_meta_migrations(self) -> None:
        """全局 meta.sqlite 幂等版本迁移（老库自动升级到 V2，零停机零丢数）。"""
        now = _now()
        with self.connect_meta(write=True) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version    INTEGER PRIMARY KEY,
                    name       TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )"""
            )
            applied = {int(r["version"]) for r in db.execute("SELECT version FROM schema_migrations").fetchall()}
            if 1 not in applied:
                db.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (1, 'v1_baseline', ?)", (now,))
            if 2 not in applied:
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS ingest_jobs (
                        id              TEXT PRIMARY KEY,
                        namespace_id    TEXT NOT NULL,
                        kind            TEXT NOT NULL,
                        status          TEXT NOT NULL DEFAULT 'queued',
                        total_files     INTEGER NOT NULL DEFAULT 0,
                        processed_files INTEGER NOT NULL DEFAULT 0,
                        succeeded_files INTEGER NOT NULL DEFAULT 0,
                        duplicate_files INTEGER NOT NULL DEFAULT 0,
                        skipped_files   INTEGER NOT NULL DEFAULT 0,
                        failed_files    INTEGER NOT NULL DEFAULT 0,
                        summary_json    TEXT NOT NULL DEFAULT '{}',
                        created_by      TEXT NOT NULL DEFAULT '',
                        created_at      TEXT NOT NULL,
                        updated_at      TEXT NOT NULL,
                        finished_at     TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_ingest_jobs_created ON ingest_jobs(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_ingest_jobs_ns ON ingest_jobs(namespace_id, created_at DESC);
                    """
                )
                db.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (2, 'v2_async_ingest_jobs', ?)", (now,))
            if 3 not in applied:
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS cluster_nodes (
                        id           TEXT PRIMARY KEY,
                        name         TEXT NOT NULL,
                        base_url     TEXT NOT NULL,
                        secret       TEXT NOT NULL DEFAULT '',
                        enabled      INTEGER NOT NULL DEFAULT 1,
                        status       TEXT NOT NULL DEFAULT 'unknown',
                        app_version  TEXT NOT NULL DEFAULT '',
                        last_seen_at TEXT NOT NULL DEFAULT '',
                        created_at   TEXT NOT NULL,
                        updated_at   TEXT NOT NULL
                    );
                    """
                )
                cols = {str(r["name"]) for r in db.execute("PRAGMA table_info(kb_namespaces)").fetchall()}
                if "node_id" not in cols:
                    db.execute("ALTER TABLE kb_namespaces ADD COLUMN node_id TEXT NOT NULL DEFAULT 'local'")
                if "read_only" not in cols:
                    db.execute("ALTER TABLE kb_namespaces ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0")
                db.execute("INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES (3, 'v3_cluster_nodes_and_space_routing', ?)", (now,))

    # ── 异步入库任务队列（5W+ 批量导入不阻塞前台检索） ─────────────────
    @staticmethod
    def _format_job(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "namespace": row["namespace_id"],
            "kind": row["kind"],
            "status": row["status"],
            "total_files": int(row["total_files"] or 0),
            "processed_files": int(row["processed_files"] or 0),
            "succeeded_files": int(row["succeeded_files"] or 0),
            "duplicate_files": int(row["duplicate_files"] or 0),
            "skipped_files": int(row["skipped_files"] or 0),
            "failed_files": int(row["failed_files"] or 0),
            "summary": json.loads(row.get("summary_json") or "{}"),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
        }

    def _create_job(self, *, ns_id: str, kind: str, total_files: int, created_by: str) -> dict[str, Any]:
        jid = _new_id("job_")
        now = _now()
        with self.connect_meta(write=True) as db:
            db.execute(
                """INSERT INTO ingest_jobs(
                    id, namespace_id, kind, status, total_files, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?)""",
                (jid, ns_id, kind, int(total_files), created_by, now, now),
            )
            row = dict(db.execute("SELECT * FROM ingest_jobs WHERE id=?", (jid,)).fetchone())
        return self._format_job(row)

    def _update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.connect_meta(write=True) as db:
            db.execute(f"UPDATE ingest_jobs SET {cols} WHERE id=?", vals)

    def list_jobs(self, user: dict[str, Any], *, limit: int = 30) -> list[dict[str, Any]]:
        if user.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("仅管理员及以上可查看后台入库任务")
        allowed = set(self.allowed_space_ids(user, require_write=False))
        with self.connect_meta() as db:
            rows = db.execute("SELECT * FROM ingest_jobs ORDER BY created_at DESC LIMIT ?", (max(1, min(100, int(limit))),)).fetchall()
        out = [self._format_job(dict(r)) for r in rows]
        if user.get("role") != "superadmin":
            out = [j for j in out if j["namespace"] in allowed]
        return out

    def get_job(self, user: dict[str, Any], job_id: str) -> dict[str, Any] | None:
        if user.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("仅管理员及以上可查看后台入库任务")
        with self.connect_meta() as db:
            row = db.execute("SELECT * FROM ingest_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return None
        job = self._format_job(dict(row))
        if user.get("role") != "superadmin" and job["namespace"] not in set(self.allowed_space_ids(user, require_write=False)):
            raise PermissionDenied("无权查看该空间的任务")
        return job

    def submit_async_files_job(
        self,
        user: dict[str, Any],
        ns_id: str,
        files_payload: list[dict[str, Any]],
        *,
        domain: str = "未分类",
        tags: list[str] | None = None,
        run_ocr: bool = True,
    ) -> dict[str, Any]:
        """后台异步批量导入多文件（支持超级管理员直入与管理员待审队列，HTTP 立即返回 job_id）。"""
        is_super = user.get("role") == "superadmin"
        if user.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("仅管理员及以上可导入文档")
        sp = self.require_space(user, ns_id, write=is_super)
        job = self._create_job(ns_id=sp.namespace, kind="batch_files", total_files=len(files_payload), created_by=user["username"])
        job_id = job["id"]
        batch_id = _new_id("bat_")

        def _worker() -> None:
            self._update_job(job_id, status="running")
            processed = succeeded = duplicates = skipped = failed = 0
            errors: list[dict[str, str]] = []
            work_keys: list[str] = []
            try:
                for item in files_payload:
                    fname = str(item.get("file_name") or "file.txt")
                    data = item.get("data") or b""
                    rel = str(item.get("relative_path") or fname)
                    title = str(item.get("title") or "")
                    try:
                        if not data:
                            skipped += 1
                        elif is_super:
                            res = sp.import_document(
                                file_name=fname,
                                data=data,
                                title=title,
                                domain=domain,
                                tags=tags,
                                run_ocr=run_ocr,
                                relative_path=rel,
                                defer_relation=True,
                            )
                            if res.get("duplicate"):
                                duplicates += 1
                            else:
                                succeeded += 1
                                work_keys.append(f"doc:{res['doc']['id']}")
                        else:
                            res = self.submit_pending_document(
                                user,
                                namespace=sp.namespace,
                                file_name=fname,
                                data=data,
                                title=title,
                                domain=domain,
                                tags=tags,
                                run_ocr=run_ocr,
                                relative_path=rel,
                                batch_id=batch_id,
                            )
                            if res.get("duplicate"):
                                duplicates += 1
                            else:
                                succeeded += 1
                    except Exception as exc:
                        failed += 1
                        errors.append({"file_name": fname, "error": str(exc)})
                    processed += 1
                    if processed % 10 == 0 or processed == len(files_payload):
                        self._update_job(
                            job_id,
                            processed_files=processed,
                            succeeded_files=succeeded,
                            duplicate_files=duplicates,
                            skipped_files=skipped,
                            failed_files=failed,
                        )
                if work_keys:
                    sp.refresh_relations(work_keys)
                self._update_job(
                    job_id,
                    status="done",
                    processed_files=processed,
                    succeeded_files=succeeded,
                    duplicate_files=duplicates,
                    skipped_files=skipped,
                    failed_files=failed,
                    summary_json=json.dumps({"mode": "direct" if is_super else "pending_review", "batch_id": batch_id, "errors": errors[:20]}, ensure_ascii=False),
                    finished_at=_now(),
                )
            except Exception as exc:
                self._update_job(
                    job_id,
                    status="failed",
                    summary_json=json.dumps({"error": str(exc), "errors": errors[:20]}, ensure_ascii=False),
                    finished_at=_now(),
                )

        self._executor.submit(_worker)
        return job

    def submit_async_zip_job(
        self,
        user: dict[str, Any],
        ns_id: str,
        zip_bytes: bytes,
        *,
        zip_name: str = "archive.zip",
        domain: str = "auto",
        tags: list[str] | None = None,
        run_ocr: bool = True,
    ) -> dict[str, Any]:
        """后台异步 ZIP 拆包与批量入库。"""
        is_super = user.get("role") == "superadmin"
        if user.get("role") not in ("superadmin", "admin"):
            raise PermissionDenied("仅管理员及以上可导入压缩包")
        sp = self.require_space(user, ns_id, write=is_super)
        job = self._create_job(ns_id=sp.namespace, kind="zip_import", total_files=0, created_by=user["username"])
        job_id = job["id"]

        def _worker() -> None:
            self._update_job(job_id, status="running")
            try:
                res = self.ingest_zip_archive(
                    user,
                    namespace=sp.namespace,
                    zip_bytes=zip_bytes,
                    default_domain=domain,
                    tags=tags,
                    run_ocr=run_ocr,
                )
                total = int(res.get("imported", 0)) + int(res.get("queued", 0)) + int(res.get("duplicates", 0)) + int(res.get("skipped", 0)) + len(res.get("errors") or [])
                self._update_job(
                    job_id,
                    status="done",
                    total_files=total,
                    processed_files=total,
                    succeeded_files=int(res.get("imported", 0)) + int(res.get("queued", 0)),
                    duplicate_files=int(res.get("duplicates", 0)),
                    skipped_files=int(res.get("skipped", 0)),
                    failed_files=len(res.get("errors") or []),
                    summary_json=json.dumps({"zip_name": zip_name, "mode": res.get("mode"), "errors": (res.get("errors") or [])[:20]}, ensure_ascii=False),
                    finished_at=_now(),
                )
            except Exception as exc:
                self._update_job(
                    job_id,
                    status="failed",
                    summary_json=json.dumps({"zip_name": zip_name, "error": str(exc)}, ensure_ascii=False),
                    finished_at=_now(),
                )

        self._executor.submit(_worker)
        return job

    def submit_async_sync_job(self, user: dict[str, Any], ns_id: str, *, run_ocr: bool = True) -> dict[str, Any]:
        """后台异步本地目录增量同步（超级管理员专属）。"""
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可执行目录增量同步")
        cfg = self.get_sync_source(user, ns_id)
        folder = Path(cfg["folder_path"]) if cfg["folder_path"] else None
        if not cfg["enabled"] or not folder or not folder.is_dir():
            raise ValueError("尚未配置有效的本地源目录")
        job = self._create_job(ns_id=ns_id, kind="folder_sync", total_files=0, created_by=user["username"])
        job_id = job["id"]

        def _worker() -> None:
            self._update_job(job_id, status="running")
            try:
                res = self.sync_space_folder(user, ns_id, run_ocr=run_ocr)
                total = int(res.get("imported", 0)) + int(res.get("updated", 0)) + int(res.get("duplicates", 0)) + int(res.get("skipped", 0)) + int(res.get("failed", 0))
                self._update_job(
                    job_id,
                    status="done",
                    total_files=total,
                    processed_files=total,
                    succeeded_files=int(res.get("imported", 0)) + int(res.get("updated", 0)),
                    duplicate_files=int(res.get("duplicates", 0)),
                    skipped_files=int(res.get("skipped", 0)),
                    failed_files=int(res.get("failed", 0)),
                    summary_json=json.dumps(res, ensure_ascii=False),
                    finished_at=_now(),
                )
            except Exception as exc:
                self._update_job(
                    job_id,
                    status="failed",
                    summary_json=json.dumps({"error": str(exc)}, ensure_ascii=False),
                    finished_at=_now(),
                )

        self._executor.submit(_worker)
        return job

    # ── 在线热备份与系统健康状态（平滑升级保障） ─────────────────────────
    def backup_all(self, user: dict[str, Any], *, tag: str = "") -> dict[str, Any]:
        """升级前在线无锁 SQLite 热备份（meta.sqlite + 全部物理空间的 runtime/search_index）。"""
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可执行系统热备份")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]", "", (tag or "").strip())[:24]
        folder_name = f"backup_{stamp}_{safe_tag}" if safe_tag else f"backup_{stamp}"
        dst_root = self.backups_dir / folder_name
        dst_root.mkdir(parents=True, exist_ok=True)

        total_bytes = backup_sqlite_file(self.meta_db_path, dst_root / "meta.sqlite")
        spaces_backed: list[str] = []
        with self.connect_meta() as db:
            ns_ids = [str(r["id"]) for r in db.execute("SELECT id FROM kb_namespaces").fetchall()]
        for ns_id in ns_ids:
            sp_dir = self.spaces_root / ns_id
            if not sp_dir.is_dir():
                continue
            total_bytes += backup_sqlite_file(sp_dir / "runtime.sqlite", dst_root / "spaces" / ns_id / "runtime.sqlite")
            total_bytes += backup_sqlite_file(sp_dir / "search_index.db", dst_root / "spaces" / ns_id / "search_index.db")
            spaces_backed.append(ns_id)

        manifest = {
            "app_version": APP_VERSION,
            "meta_schema_version": META_SCHEMA_VERSION,
            "space_schema_version": SPACE_SCHEMA_VERSION,
            "created_at": _now(),
            "created_by": user["username"],
            "backup_name": folder_name,
            "spaces": spaces_backed,
            "bytes": total_bytes,
        }
        (dst_root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest

    def system_health(self) -> dict[str, Any]:
        with self.connect_meta() as db:
            meta_ver = int(db.execute("SELECT COALESCE(MAX(version), 1) FROM schema_migrations").fetchone()[0])
            ns_count = int(db.execute("SELECT COUNT(*) FROM kb_namespaces").fetchone()[0])
            active_jobs = int(db.execute("SELECT COUNT(*) FROM ingest_jobs WHERE status IN ('queued','running')").fetchone()[0])
        return {
            "ok": True,
            "app": "luma",
            "app_version": APP_VERSION,
            "meta_schema_version": meta_ver,
            "space_schema_version": SPACE_SCHEMA_VERSION,
            "spaces": ns_count,
            "active_jobs": active_jobs,
            "backends": self.settings.public_summary(),
        }

    # ── 集群节点注册与空间路由（方案 A 单机 / 方案 B 多机联邦无缝切换） ──
    @staticmethod
    def _format_node(row: dict[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
        out = {
            "id": row["id"],
            "name": row["name"],
            "base_url": row["base_url"],
            "has_secret": bool(row.get("secret")),
            "enabled": bool(row.get("enabled", 1)),
            "status": row.get("status") or "unknown",
            "app_version": row.get("app_version") or "",
            "last_seen_at": row.get("last_seen_at") or "",
            "created_at": row.get("created_at") or "",
            "updated_at": row.get("updated_at") or "",
        }
        if include_secret:
            out["secret"] = row.get("secret") or ""
        return out

    def list_nodes(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可查看集群节点")
        with self.connect_meta() as db:
            rows = db.execute("SELECT * FROM cluster_nodes ORDER BY created_at ASC").fetchall()
        return [self._format_node(dict(r)) for r in rows]

    def get_node_internal(self, node_id: str) -> dict[str, Any] | None:
        if not node_id or node_id == "local":
            return None
        with self.connect_meta() as db:
            r = db.execute("SELECT * FROM cluster_nodes WHERE id=?", (node_id,)).fetchone()
        return self._format_node(dict(r), include_secret=True) if r else None

    def upsert_node(
        self,
        user: dict[str, Any],
        *,
        node_id: str,
        name: str,
        base_url: str,
        secret: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可配置集群节点")
        nid = (node_id or "").strip()
        if not nid or nid == "local" or not _SAFE_NS_RE.match(nid):
            raise ValueError("节点 ID 仅支持字母、数字、下划线和短横线，且不可为 local")
        clean_name = (name or nid).strip()
        clean_url = (base_url or "").strip().rstrip("/")
        if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
            raise ValueError("节点地址必须以 http:// 或 https:// 开头")
        now = _now()
        with self.connect_meta(write=True) as db:
            existing = db.execute("SELECT secret FROM cluster_nodes WHERE id=?", (nid,)).fetchone()
            final_secret = secret.strip() if secret.strip() else (str(existing["secret"]) if existing else "")
            db.execute(
                """INSERT INTO cluster_nodes(id, name, base_url, secret, enabled, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'unknown', ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     name=excluded.name,
                     base_url=excluded.base_url,
                     secret=excluded.secret,
                     enabled=excluded.enabled,
                     updated_at=excluded.updated_at""",
                (nid, clean_name, clean_url, final_secret, 1 if enabled else 0, now, now),
            )
            row = dict(db.execute("SELECT * FROM cluster_nodes WHERE id=?", (nid,)).fetchone())
        return self._format_node(row)

    def delete_node(self, user: dict[str, Any], node_id: str) -> bool:
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可删除集群节点")
        with self.connect_meta(write=True) as db:
            bound = db.execute("SELECT id FROM kb_namespaces WHERE node_id=?", (node_id,)).fetchall()
            if bound:
                names = ", ".join(str(r["id"]) for r in bound)
                raise ValueError(f"节点仍挂载着知识空间 ({names})，请先将空间迁移回 local 或其他节点")
            cur = db.execute("DELETE FROM cluster_nodes WHERE id=?", (node_id,))
        return cur.rowcount > 0

    def update_node_health(self, node_id: str, *, status: str, app_version: str = "") -> None:
        now = _now()
        with self.connect_meta(write=True) as db:
            db.execute(
                "UPDATE cluster_nodes SET status=?, app_version=?, last_seen_at=?, updated_at=? WHERE id=?",
                (status, app_version, now, now, node_id),
            )

    def get_namespace_route(self, ns_id: str) -> dict[str, Any]:
        """查询空间路由目标：node_id=='local' 走本机直调，否则返回目标远程节点连接信息。"""
        clean = (ns_id or "default").strip() or "default"
        with self.connect_meta() as db:
            row = db.execute("SELECT id, node_id, read_only FROM kb_namespaces WHERE id=?", (clean,)).fetchone()
        if not row:
            return {"id": clean, "node_id": "local", "read_only": False, "node": None}
        nid = str(row["node_id"] or "local")
        ro = bool(row["read_only"] or 0)
        node = self.get_node_internal(nid) if nid != "local" else None
        return {"id": clean, "node_id": nid, "read_only": ro, "node": node}

    def update_namespace_routing(
        self,
        user: dict[str, Any],
        ns_id: str,
        *,
        node_id: str | None = None,
        read_only: bool | None = None,
    ) -> dict[str, Any]:
        """超级管理员在线切换空间归属节点（local <-> 远程节点）或冻结只读以便 rsync 拆机。"""
        if user.get("role") != "superadmin":
            raise PermissionDenied("仅超级管理员可修改空间节点路由")
        clean = (ns_id or "").strip()
        now = _now()
        with self.connect_meta(write=True) as db:
            row = db.execute("SELECT * FROM kb_namespaces WHERE id=?", (clean,)).fetchone()
            if not row:
                raise ValueError(f"知识空间 '{clean}' 不存在")
            new_node = str(row["node_id"] or "local")
            new_ro = int(row["read_only"] or 0)
            if node_id is not None:
                cand = (node_id or "local").strip() or "local"
                if cand != "local":
                    n = db.execute("SELECT id FROM cluster_nodes WHERE id=?", (cand,)).fetchone()
                    if not n:
                        raise ValueError(f"目标节点 '{cand}' 未注册")
                new_node = cand
            if read_only is not None:
                new_ro = 1 if read_only else 0
            db.execute(
                "UPDATE kb_namespaces SET node_id=?, read_only=?, updated_at=? WHERE id=?",
                (new_node, new_ro, now, clean),
            )
            updated = dict(db.execute("SELECT * FROM kb_namespaces WHERE id=?", (clean,)).fetchone())
        return {**updated, "node_id": str(updated["node_id"]), "read_only": bool(updated["read_only"])}
