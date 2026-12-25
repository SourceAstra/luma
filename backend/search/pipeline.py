"""检索与关联编排微内核（RetrievalPipeline + IndexCoordinator + SearchRuntime）。

- 上层业务只依赖本模块与 search_port，零 SQLite / FTS5 / 模型耦合。
- 支持声明式插件热替换（processor / lexical / vector / ranker / relation）。
- 默认 0 模型开箱即用，10W 篇规模支持两阶段后台补建与按偏移回读 CAS 窗口。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from core.schema import get_workspace_epoch
from search.plugins.lexical.sqlite_catalog import SqliteCatalogStore
from search.plugins.lexical.sqlite_fts5 import SqliteFts5LexicalPlugin
from search.plugins.ranker.builtin import Bm25BusinessRanker, MmrDiversityRanker
from search.plugins.relation.sqlite_idf_graph import MAX_RELATED_RESULTS, SqliteIdfRelationPlugin
from search.plugins.vector.null import NullVectorPlugin
from search.primitives import identifier_matches, query_identifiers
from search.port import (
    ChunkHit,
    DEFAULT_REGISTRY,
    DocumentProcessor,
    IndexDocument,
    LexicalIndexPlugin,
    RankerPlugin,
    RelatedWork,
    RelationEnginePlugin,
    RetrievalFilter,
    RetrievalResult,
    ScoredCandidate,
    SearchPluginRegistry,
    VectorIndexPlugin,
)
from search.plugins.processor.default_text import DefaultTextProcessor
from search.primitives import _TABLE_SEP_RE


_RECALL_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="luma-recall")
LOGGER = logging.getLogger(__name__)
CHANGELOG_RETENTION = 1000  # search_changelog 只保留最近这么多条，更早的已消费记录在增量同步后裁剪


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _extract_summary_from_meta(meta: dict[str, Any]) -> str:
    for key in ("summary", "core_conclusion", "one_liner", "core_thesis", "abstract"):
        val = str(meta.get(key) or "").strip()
        if val:
            return val[:600]
    card = meta.get("reading_card")
    if isinstance(card, dict):
        for key in ("summary", "core_conclusion", "one_liner", "thesis"):
            val = str(card.get(key) or "").strip()
            if val:
                return val[:600]
    return ""


def _extract_concepts_from_meta(meta: dict[str, Any]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for key in ("concepts", "tags", "keywords", "key_concepts"):
        vals = meta.get(key)
        if isinstance(vals, list):
            for v in vals:
                s = str(v or "").strip()
                if s and s.lower() not in seen:
                    seen.add(s.lower())
                    out.append(s)
    return tuple(out[:24])


class RetrievalPipeline:
    """多路召回 + 插件精排 + 偏移窗口回读管线（对业务层隐藏所有底层引擎细节）。"""

    def __init__(
        self,
        *,
        processor: DocumentProcessor,
        lexical: LexicalIndexPlugin,
        vector: VectorIndexPlugin | None = None,
        rankers: list[RankerPlugin] | None = None,
        relation: RelationEnginePlugin | None = None,
        text_loader: Callable[[str, str], str] | None = None,
        document_loader: Callable[[str], IndexDocument | None] | None = None,
    ) -> None:
        self.processor = processor
        self.lexical = lexical
        self.vector = vector or NullVectorPlugin()
        self.rankers = list(rankers) if rankers is not None else [
            Bm25BusinessRanker(max_chunks_per_work=2),
            MmrDiversityRanker(),
        ]
        self.relation = relation
        self.text_loader = text_loader
        self.document_loader = document_loader

    def _run_rankers(
        self,
        pq: Any,
        channels: dict[str, list[ScoredCandidate]],
        flt: RetrievalFilter,
        *,
        limit: int,
        rankers: list[RankerPlugin] | None = None,
    ) -> list[ScoredCandidate]:
        identifiers = query_identifiers(pq.raw)
        if identifiers:
            documents: dict[str, IndexDocument | None] = {}
            cached_key = None
            cached_text = ""

            def matches(cand: ScoredCandidate) -> bool:
                nonlocal cached_key, cached_text
                meta = cand.meta
                text = "\n".join(str(meta.get(key) or "") for key in ("title", "section_path"))
                if self.document_loader:
                    if cand.doc_key not in documents:
                        documents[cand.doc_key] = self.document_loader(cand.doc_key)
                    doc = documents[cand.doc_key]
                    if doc is not None:
                        start, end = int(meta.get("char_start") or 0), int(meta.get("char_end") or 0)
                        body = doc.text[start:end] if isinstance(cand.item_id, int) and end > start else doc.text
                        text = doc.title + "\n" + str(meta.get("section_path") or "") + "\n" + body
                elif self.text_loader:
                    key = (cand.doc_key, str(meta.get("text_hash") or ""))
                    if cached_key != key:
                        cached_text = self.text_loader(*key)
                        cached_key = key
                    start, end = int(meta.get("char_start") or 0), int(meta.get("char_end") or 0)
                    text += "\n" + (cached_text[start:end] if end > start else cached_text)
                return all(identifier_matches(identifier, text) for identifier in identifiers)

            channels = {name: [cand for cand in cands if matches(cand)] for name, cands in channels.items()}
        chain = self.rankers if rankers is None else rankers
        if not chain:
            merged: list[ScoredCandidate] = []
            for cands in channels.values():
                merged.extend(cands)
            merged.sort(key=lambda c: c.score, reverse=True)
            return merged[:limit]
        current = chain[0].rank(pq, channels, flt, limit=max(limit * 2, limit))
        # 中间级留 2×limit 余量供后级剔除后补位；末级只需产出 limit 条（贪心选择的前缀与多选一致）
        for pos, r in enumerate(chain[1:], 2):
            current = r.rank(pq, {"ranked": current}, flt, limit=limit if pos == len(chain) else max(limit * 2, limit))
        return current[:limit]

    def _hydrate_excerpt(
        self, cand: ScoredCandidate, *, max_chars: int = 1200
    ) -> str:
        meta = cand.meta
        text_hash = str(meta.get("text_hash") or "")
        doc_key = cand.doc_key
        char_start = int(meta.get("char_start") or 0)
        char_end = int(meta.get("char_end") or 0)
        if self.text_loader and (text_hash or doc_key):
            try:
                full_text = self.text_loader(doc_key, text_hash)
            except Exception:
                full_text = ""
            if full_text:
                if char_end > char_start and char_start < len(full_text):
                    seg = full_text[char_start : min(char_end, len(full_text))].strip()
                    if seg:
                        return seg[:max_chars]
                return full_text[:max_chars].strip()
        summary = str(meta.get("summary") or "").strip()
        if summary:
            return summary[:max_chars]
        return str(meta.get("title") or "").strip()[:max_chars]

    def _vector_candidates(
        self, pq: Any, flt: RetrievalFilter, *, limit: int,
        chunk_scope: tuple[str, ...] | None = None,
    ) -> tuple[list[ScoredCandidate], str]:
        try:
            if chunk_scope is None:
                hits = self.vector.search_docs(pq, flt, limit=limit)
            else:
                hits = self.vector.search_chunks(pq, flt, limit=limit, candidate_doc_keys=chunk_scope)
            return [hit for hit in hits if not (flt.exclude_reports and hit.doc_key.startswith("report:"))], ""
        except Exception as exc:
            return [], type(exc).__name__

    def _expand_neighbor_span(
        self, doc_key: str, chunk_index: int, section_path: str, char_start: int, char_end: int, max_chars: int
    ) -> tuple[int, int]:
        catalog = getattr(self.lexical, "catalog", None)
        if catalog is None or chunk_index < 0 or max_chars < 900 or (char_end - char_start) >= max_chars:
            return char_start, char_end
        try:
            with catalog.connection() as db:
                rows = db.execute(
                    "SELECT chunk_index, section_path, char_start, char_end FROM chunks "
                    "WHERE doc_key=? AND chunk_index IN (?, ?) ORDER BY chunk_index ASC",
                    (doc_key, chunk_index - 1, chunk_index + 1),
                ).fetchall()
        except Exception:
            return char_start, char_end
        eff_s, eff_e = char_start, char_end
        for r in rows:
            if str(r["section_path"] or "") != section_path:
                continue
            idx = int(r["chunk_index"])
            if idx == chunk_index - 1 and 0 <= int(r["char_start"]) < eff_s and (eff_e - int(r["char_start"])) <= max_chars:
                eff_s = int(r["char_start"])
            elif idx == chunk_index + 1 and int(r["char_end"]) > eff_e and (int(r["char_end"]) - eff_s) <= max_chars:
                eff_e = int(r["char_end"])
        return eff_s, eff_e

    @staticmethod
    def _prepend_table_header(full_text: str, char_start: int, excerpt: str, max_chars: int) -> str:
        if not excerpt or "|" not in excerpt.splitlines()[0] or char_start <= 0:
            return excerpt
        ex_lines = excerpt.splitlines()
        if len(ex_lines) >= 2 and _TABLE_SEP_RE.match(ex_lines[1]):
            return excerpt
        tbl_lines: list[str] = []
        for ln in reversed(full_text[:char_start].rstrip("\n").splitlines()):
            st = ln.strip()
            if "|" in st:
                tbl_lines.append(st)
            else:
                break
        if len(tbl_lines) >= 2:
            tbl_lines.reverse()
            if _TABLE_SEP_RE.match(tbl_lines[1]):
                return (f"{tbl_lines[0]}\n{tbl_lines[1]}\n" + excerpt)[:max_chars]
        return excerpt

    def search_chunks(
        self,
        query: str,
        flt: RetrievalFilter | None = None,
        *,
        limit: int = 12,
        candidate_doc_keys: tuple[str, ...] = (),
        max_excerpt_chars: int = 1200,
    ) -> RetrievalResult:
        t0 = time.perf_counter()
        eff_flt = flt or RetrievalFilter()
        pq = self.processor.build_query(query)
        if not query.strip():
            return RetrievalResult(
                hits=(),
                trace={
                    "query_terms": list(pq.terms),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "lexical_hits": 0,
                    "final_hits": 0,
                },
            )

        recall_limit = max(limit * 4, 48)
        lex_hits = self.lexical.search_chunks(
            pq,
            eff_flt,
            limit=recall_limit,
            candidate_doc_keys=candidate_doc_keys,
        )
        vec_hits, vector_error = self._vector_candidates(
            pq, eff_flt, limit=recall_limit, chunk_scope=candidate_doc_keys,
        )
        channels: dict[str, list[ScoredCandidate]] = {"lexical_chunk": lex_hits, "vector_chunk": vec_hits}

        ranked = self._run_rankers(pq, channels, eff_flt, limit=limit)

        # 仅对最终 Top-K 块按 (doc_key, text_hash) 缓存一次正文并切片，零全库正文副本
        text_cache: dict[tuple[str, str], str] = {}
        documents: dict[str, IndexDocument | None] = {}
        hits: list[ChunkHit] = []
        for cand in ranked:
            meta = cand.meta
            key_pair = (cand.doc_key, str(meta.get("text_hash") or ""))
            store_backed = bool(
                self.document_loader and (key_pair[1] or meta.get("source_item_id") or cand.doc_key.startswith(("report:", "page:")))
            )
            if store_backed:
                if cand.doc_key not in documents:
                    documents[cand.doc_key] = self.document_loader(cand.doc_key)
                doc = documents[cand.doc_key]
                if (doc is None or doc.revision_id != meta.get("revision_id")
                        or doc.visibility != meta.get("visibility") or doc.disposition != meta.get("disposition")
                        or doc.text_hash != key_pair[1] or doc.source_id != meta.get("source_id")
                        or (eff_flt.visibility and doc.visibility != eff_flt.visibility)):
                    continue
                text_cache[key_pair] = doc.text
            if key_pair not in text_cache:
                if self.text_loader and (key_pair[0] or key_pair[1]):
                    try:
                        text_cache[key_pair] = self.text_loader(*key_pair)
                    except Exception:
                        text_cache[key_pair] = ""
                else:
                    text_cache[key_pair] = ""
            full_text = text_cache[key_pair]
            char_start = int(meta.get("char_start") or 0)
            char_end = int(meta.get("char_end") or 0)
            match_mode = "fts_chunk" if cand.channel == "lexical_chunk" else cand.channel
            if full_text:
                if not (0 <= char_start < char_end <= len(full_text)):
                    continue
                evidence_text = full_text[char_start:char_end]
                if not evidence_text.strip():
                    continue
                eff_s, eff_e = self._expand_neighbor_span(
                    cand.doc_key, int(meta.get("chunk_index", -1)), str(meta.get("section_path") or ""),
                    char_start, char_end, max_excerpt_chars,
                )
                excerpt = full_text[eff_s : min(eff_e, len(full_text))].strip()[:max_excerpt_chars]
                excerpt = self._prepend_table_header(full_text, eff_s, excerpt, max_excerpt_chars)
                start_line = full_text.count("\n", 0, char_start) + 1
                end_line = full_text.count("\n", 0, char_end - 1) + 1
            elif not store_backed:
                # 无存储后备的独立合成文档（如基准单测），允许退回元数据摘要
                fallback = str(meta.get("summary") or meta.get("title") or "").strip()[:max_excerpt_chars]
                if not fallback:
                    continue
                evidence_text, excerpt, match_mode, start_line, end_line = fallback, fallback, "index_meta", 0, 0
            else:
                continue

            hits.append(
                ChunkHit(
                    chunk_id=int(cand.item_id) if isinstance(cand.item_id, int) else 0,
                    doc_key=cand.doc_key,
                    work_key=cand.work_key,
                    source_type=str(meta.get("source_type") or "item"),
                    source_id=str(meta.get("source_id") or ""),
                    title=str(meta.get("title") or ""),
                    domain=str(meta.get("domain") or meta.get("primary_topic") or meta.get("primary_domain") or ""),
                    trust_tier=str(meta.get("trust_tier") or "archived_vault"),
                    visibility=str(meta.get("visibility") or "local_only"),
                    section_path=str(meta.get("section_path") or ""),
                    passage_id=str(meta.get("passage_id") or ""),
                    excerpt=excerpt,
                    evidence_text=evidence_text,
                    match_mode=match_mode,
                    score=cand.score,
                    updated_at=str(meta.get("updated_at") or ""),
                    source_item_id=str(meta.get("source_item_id") or ""),
                    revision_id=str(meta.get("revision_id") or ""),
                    passage_end_id=str(meta.get("passage_end_id") or meta.get("passage_id") or ""),
                    char_start=char_start,
                    char_end=char_end,
                    start_line=start_line,
                    end_line=end_line,
                    page_start=meta.get("page_start"),
                    page_end=meta.get("page_end"),
                    text_hash=str(meta.get("text_hash") or ""),
                )
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        return RetrievalResult(
            hits=tuple(hits),
            trace={
                "plugins": {
                    "processor": self.processor.capabilities.name,
                    "lexical": self.lexical.capabilities.name,
                    "vector": self.vector.capabilities.name,
                    "rankers": [r.capabilities.name for r in self.rankers],
                },
                "query_terms": list(pq.terms),
                "lexical_hits": len(lex_hits),
                "vector_hits": len(vec_hits),
                "vector_error": vector_error,
                "final_hits": len(hits),
                "elapsed_ms": elapsed_ms,
            },
        )

    def search_docs(
        self,
        query: str,
        flt: RetrievalFilter | None = None,
        *,
        limit: int = 30,
    ) -> RetrievalResult:
        t0 = time.perf_counter()
        eff_flt = flt or RetrievalFilter()
        pq = self.processor.build_query(query)
        if not query.strip():
            return RetrievalResult(
                hits=(),
                trace={
                    "query_terms": list(pq.terms),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "lexical_hits": 0,
                    "final_hits": 0,
                },
            )
        doc_limit = max(limit * 2, 60)
        future = None
        if getattr(self.lexical.capabilities, "concurrent_reads", False):
            future = _RECALL_POOL.submit(self.lexical.search_docs, pq, eff_flt, limit=doc_limit)
        try:
            chunks = self.lexical.search_chunks(pq, eff_flt, limit=max(limit * 3, 60))
            doc_hits = (future.result(timeout=30) if future is not None
                        else self.lexical.search_docs(pq, eff_flt, limit=doc_limit))
        finally:
            if future is not None:
                future.cancel()
        best_by_dk: dict[str, ScoredCandidate] = {}
        for cc in chunks:
            if cc.doc_key not in best_by_dk or cc.score > best_by_dk[cc.doc_key].score:
                best_by_dk[cc.doc_key] = ScoredCandidate(
                    item_id=cc.doc_key, doc_key=cc.doc_key, work_key=cc.work_key,
                    score=cc.score, channel="lexical_body", meta=cc.meta,
                )
        body_hits = sorted(best_by_dk.values(), key=lambda c: c.score, reverse=True)
        vec_hits, vector_error = self._vector_candidates(pq, eff_flt, limit=max(limit * 2, 60))
        candidates = self._run_rankers(
            pq,
            {"lexical_doc": doc_hits, "lexical_body": body_hits, "vector_doc": vec_hits},
            eff_flt,
            limit=max(limit * 2, 60),
        )
        ranked: list[ScoredCandidate] = []
        seen_works: set[str] = set()
        for cand in candidates:
            work_key = cand.work_key or cand.doc_key
            if work_key not in seen_works:
                seen_works.add(work_key)
                ranked.append(cand)
                if len(ranked) >= limit:
                    break
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        return RetrievalResult(
            hits=tuple(ranked),
            trace={
                "plugins": {
                    "processor": self.processor.capabilities.name,
                    "lexical": self.lexical.capabilities.name,
                    "vector": self.vector.capabilities.name,
                    "rankers": [r.capabilities.name for r in self.rankers],
                },
                "query_terms": list(pq.terms),
                "lexical_hits": len({c.doc_key for c in doc_hits} | set(best_by_dk)),
                "vector_hits": len(vec_hits),
                "vector_error": vector_error,
                "final_hits": len(ranked),
                "elapsed_ms": elapsed_ms,
            },
        )

    def related_works(
        self,
        work_key: str,
        flt: RetrievalFilter | None = None,
        *,
        limit: int = 8,
    ) -> RetrievalResult:
        t0 = time.perf_counter()
        if self.relation is None:
            return RetrievalResult(hits=(), trace={"elapsed_ms": 0.0})
        eff_flt = flt or RetrievalFilter()
        capped = min(max(1, int(limit)), MAX_RELATED_RESULTS)
        works = self.relation.related_works(work_key, eff_flt, limit=capped)
        return RetrievalResult(
            hits=tuple(works),
            trace={
                "plugin": self.relation.capabilities.name,
                "final_hits": len(works),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            },
        )

    def expand_related(
        self,
        seed_work_keys: tuple[str, ...],
        flt: RetrievalFilter | None = None,
        *,
        limit: int = 8,
    ) -> RetrievalResult:
        t0 = time.perf_counter()
        if self.relation is None or not seed_work_keys:
            return RetrievalResult(hits=(), trace={"elapsed_ms": 0.0})
        eff_flt = flt or RetrievalFilter()
        capped = min(max(1, int(limit)), MAX_RELATED_RESULTS)
        works = self.relation.expand_related(seed_work_keys, eff_flt, limit=capped)
        return RetrievalResult(
            hits=tuple(works),
            trace={
                "plugin": self.relation.capabilities.name,
                "final_hits": len(works),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            },
        )


class IndexCoordinator:
    """Post-Commit 增量同步、去抖异步关联队列与两阶段后台补建协调器。"""

    def __init__(
        self,
        workspace: Any,
        *,
        catalog: SqliteCatalogStore,
        processor: DocumentProcessor,
        lexical: LexicalIndexPlugin,
        vector: VectorIndexPlugin,
        relation: RelationEnginePlugin,
    ) -> None:
        self.workspace = workspace
        self.catalog = catalog
        self.processor = processor
        self.lexical = lexical
        self.vector = vector
        self.relation = relation
        self._queue_lock = threading.Lock()
        self._pending_relations: deque[str] = deque()
        self._pending_set: set[str] = set()
        self._backfill_lock = threading.RLock()
        self._synced_watermark: tuple[Any, ...] | None = None
        self.index_signature = ""

    @contextmanager
    def committed_update(self):
        with self._backfill_lock:
            try:
                yield self
            except Exception:
                self._synced_watermark = None
                self.catalog.set_meta("backfill_status", "failed")
                raise

    def _open_source_db(self):
        conn_fn = getattr(self.workspace, "connection", None)
        if callable(conn_fn):
            return conn_fn(write=False)
        from contextlib import closing
        db = sqlite3.connect(self.workspace.db_path, timeout=20)
        db.row_factory = sqlite3.Row
        return closing(db)

    def read_document(self, doc_key: str) -> IndexDocument | None:
        with self._open_source_db() as db:
            db.execute("BEGIN")
            return self._load_document(db, doc_key)

    def _load_document(self, db: sqlite3.Connection, doc_key: str) -> IndexDocument | None:
        kind, _, target = doc_key.partition(":")
        load = {"item": self._load_item_doc, "report": self._load_report_doc, "page": self._load_page_doc}.get(kind)
        return load(db, target) if load and target else None

    def _load_item_doc(self, db: sqlite3.Connection, item_id: str) -> IndexDocument | None:
        row = db.execute(
            """SELECT i.id, i.revision_id, i.primary_topic, COALESCE(c.disposition, 'keep') AS disposition,
                      i.trust_tier, i.updated_at, r.metadata, r.text_hash
               FROM items i
               JOIN item_revisions r ON r.revision_id = i.revision_id
               LEFT JOIN library_curation c ON c.item_id = i.id AND c.revision_id = i.revision_id
               WHERE i.id = ?""",
            (item_id,),
        ).fetchone()
        if row is None:
            return None
        meta = _parse_json(row["metadata"], {})
        if meta.get("status") in ("withdrawn", "revoked", "deleted") or meta.get("withdrawn"):
            return None
        title = str(meta.get("title") or "").strip() or item_id
        text_hash = str(row["text_hash"] or "")
        text = ""
        if text_hash:
            try:
                text = self.workspace.read_object(text_hash).decode("utf-8", errors="replace")
            except Exception:
                text = ""
        topics = [
            str(r["topic"]).strip()
            for r in db.execute(
                "SELECT topic FROM item_topics WHERE item_id=? ORDER BY is_primary DESC, topic ASC",
                (item_id,),
            ).fetchall()
            if str(r["topic"] or "").strip()
        ]
        primary_domain = str(row["primary_topic"] or "").strip()
        if primary_domain and primary_domain not in topics:
            topics.insert(0, primary_domain)
        summary = _extract_summary_from_meta(meta)
        concepts = _extract_concepts_from_meta(meta)
        return IndexDocument(
            doc_key=f"item:{item_id}",
            work_key=item_id,
            source_type="item",
            source_id=item_id,
            revision_id=str(row["revision_id"]),
            title=title,
            text=text,
            summary=summary,
            text_hash=text_hash,
            pdf_page_count=int((meta.get("extraction") or {}).get("page_count") or 0),
            source_item_id=item_id,
            domains=tuple(topics),
            disposition=str(row["disposition"] or "keep"),
            trust_tier=str(row["trust_tier"] or "archived_vault"),
            visibility="public_source" if meta.get("visibility") == "public_source" else "local_only",
            knowledge_delta="",
            concepts=concepts,
            updated_at=str(row["updated_at"] or ""),
        )

    @staticmethod
    def _load_report_markdown(db: sqlite3.Connection, item_id: str) -> tuple[str, str, tuple[str, ...], str]:
        """读取与原文关联的最新就绪伴读报告（内置 reading_reports 或外部 external_reading_reports）。"""
        def first_report(column: str, *queries: str) -> sqlite3.Row | None:
            for sql in queries:
                try:
                    row = db.execute(sql, (item_id,)).fetchone()
                except sqlite3.OperationalError as exc:
                    if "no such table:" not in str(exc):
                        raise
                    continue
                if row and str(row[column] or "").strip():
                    return row
            return None

        rr = first_report("report_json",
            """SELECT rr.id, rr.report_json, rr.created_at FROM reading_item_sources ris
               JOIN reading_reports rr ON rr.source_id = ris.source_id
               WHERE ris.item_id = ? AND rr.status = 'ready' AND rr.report_json IS NOT NULL
               ORDER BY COALESCE(json_extract(rr.report_json,'$.edited_at'), rr.created_at) DESC LIMIT 1""",
            """SELECT rr.id, rr.report_json, rr.created_at FROM items i
               JOIN item_revisions ir ON ir.revision_id = i.revision_id
               JOIN reading_source_revisions rsr ON rsr.source_hash = i.source_hash AND rsr.text_hash = ir.text_hash
               JOIN reading_reports rr ON rr.source_id = rsr.id
               WHERE i.id = ? AND rr.status = 'ready' AND rr.report_json IS NOT NULL
               ORDER BY COALESCE(json_extract(rr.report_json,'$.edited_at'), rr.created_at) DESC LIMIT 1""",
        )
        if rr:
            rpt = _parse_json(rr["report_json"], {})
            if isinstance(rpt, dict):
                md = str(rpt.get("edited_markdown") or rpt.get("markdown") or "").strip()
                if not md:
                    from knowledge.reading_reports import report_to_markdown
                    md = report_to_markdown(rpt)
                if md:
                    concepts = tuple(str(c).strip() for c in (rpt.get("concepts") or []) if str(c or "").strip())[:24]
                    return (str(rpt.get("id") or rr["id"]), md, concepts, str(rpt.get("edited_at") or rr["created_at"] or ""))
        er = first_report("markdown",
            """SELECT er.revision, er.markdown, er.updated_at FROM items i
               JOIN external_reading_reports er ON er.revision = ('original:' || i.source_hash)
               WHERE i.id = ? LIMIT 1""",
            """SELECT er.revision, er.markdown, er.updated_at FROM reading_item_external_revisions rir
               JOIN external_reading_reports er ON er.revision = rir.external_revision
               WHERE rir.item_id = ? ORDER BY er.updated_at DESC LIMIT 1""",
            """SELECT er.revision, er.markdown, er.updated_at FROM reading_item_sources ris
               JOIN external_reading_reports er
                 ON er.revision = ('source:' || ris.source_id) OR er.revision = ('original:' || ris.item_source_hash)
               WHERE ris.item_id = ? ORDER BY er.updated_at DESC LIMIT 1""",
            """SELECT er.revision, er.markdown, er.updated_at FROM items i
               JOIN item_revisions ir ON ir.revision_id = i.revision_id
               JOIN reading_source_revisions rsr ON rsr.source_hash = i.source_hash AND rsr.text_hash = ir.text_hash
               JOIN external_reading_reports er ON er.revision = ('source:' || rsr.id)
               WHERE i.id = ? ORDER BY er.updated_at DESC LIMIT 1""",
        )
        if er:
            ts = str(er["updated_at"] or "")
            return (f"ext:{er['revision']}:{ts}", str(er["markdown"]).strip(), (), ts)
        return ("", "", (), "")

    def _load_report_doc(self, db: sqlite3.Connection, item_id: str) -> IndexDocument | None:
        """将原文关联的中文/多语伴读报告作为同 work_key 兄弟文档建索引，供搜索框与伴读对话全量跨语种命中。"""
        rep_id, md, rep_concepts, rep_ts = self._load_report_markdown(db, item_id)
        if not md:
            return None
        base = self._load_item_doc(db, item_id)
        if base is None:
            return None
        return IndexDocument(
            doc_key=f"report:{item_id}",
            work_key=base.work_key,
            source_type="item",
            source_id=item_id,
            revision_id=rep_id or base.revision_id,
            title=base.title,
            text=md,
            summary=md[:600],
            text_hash=hashlib.sha256(md.encode("utf-8")).hexdigest(),
            source_item_id=item_id,
            domains=base.domains,
            disposition=base.disposition,
            trust_tier="ai_anchored",
            visibility=base.visibility,
            knowledge_delta="",
            concepts=rep_concepts or base.concepts,
            updated_at=rep_ts or base.updated_at,
        )

    def _load_page_doc(self, db: sqlite3.Connection, page_id: str) -> IndexDocument | None:
        # 检查 knowledge_pages 表是否存在（某些轻量测试可能未初始化 KnowledgeStore）
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_pages'"
        ).fetchone()
        if not exists:
            return None
        row = db.execute(
            """SELECT p.id, p.revision_id, r.seq, r.metadata, r.body_hash
               FROM knowledge_pages p
               JOIN knowledge_revisions r ON r.revision_id = p.revision_id
               WHERE p.id = ?""",
            (page_id,),
        ).fetchone()
        if row is None:
            return None
        meta = _parse_json(row["metadata"], {})
        if meta.get("source_item_id"):
            read_entry = getattr(self.workspace, "search_page_entry", None)
            if read_entry is not None:
                meta = read_entry(row, source_db=db)
                if meta.get("evidence_status") == "unavailable":
                    return None
            else:
                source = self._load_item_doc(db, meta["source_item_id"])
                if not source:
                    return None
                if source.visibility != "public_source":
                    meta["visibility"] = "local_only"
        status = str(meta.get("status") or "active")
        disposition = "archive" if status in ("retracted", "archived", "deleted") else "keep"
        if str(meta.get("trust_tier") or "") == "human_verified":
            disposition = "core" if disposition == "keep" else disposition
        title = str(meta.get("title") or "").strip() or page_id
        body_hash = str(row["body_hash"] or "")
        text = ""
        if body_hash:
            try:
                text = self.workspace.read_object(body_hash).decode("utf-8", errors="replace")
            except Exception:
                text = ""
        raw_topics = meta.get("topics") or []
        domains = [str(t).strip() for t in raw_topics if str(t or "").strip()]
        dom = str(meta.get("primary_topic") or "").strip()
        if dom and dom not in domains:
            domains.insert(0, dom)
        source_item_id = str(meta.get("source_item_id") or "").strip()
        work_key = source_item_id or f"page:{page_id}"
        page_summary = _extract_summary_from_meta(meta) or "\n".join(
            s for s in (str(meta.get("excerpt") or "").strip(), str(meta.get("conditions") or "").strip()) if s
        )[:600]
        return IndexDocument(
            doc_key=f"page:{page_id}",
            work_key=work_key,
            source_type="knowledge_page",
            source_id=page_id,
            revision_id=str(row["revision_id"]),
            title=title,
            text=text,
            summary=page_summary,
            text_hash=body_hash,
            source_item_id=source_item_id,
            domains=tuple(domains),
            disposition=disposition,
            trust_tier=str(meta.get("trust_tier") or "ai_anchored"),
            visibility=str(meta.get("visibility") or "local_only"),
            knowledge_delta=str(meta.get("knowledge_delta") or ""),
            concepts=_extract_concepts_from_meta(meta),
            updated_at=str(meta.get("updated_at") or meta.get("published_at") or ""),
        )

    def enqueue_relation(self, work_key: str) -> None:
        if not work_key:
            return
        with self._queue_lock:
            if work_key not in self._pending_set:
                self._pending_set.add(work_key)
                self._pending_relations.append(work_key)

    def drain_relation_queue(self, max_works: int = 32) -> int:
        batch: list[str] = []
        while len(batch) < max_works:
            with self._queue_lock:
                if not self._pending_relations:
                    break
                wk = self._pending_relations.popleft()
                self._pending_set.discard(wk)
                batch.append(wk)
        if not batch:
            return 0
        batch_fn = getattr(self.relation, "update_works_batch", None)
        try:
            if callable(batch_fn) and len(batch) > 1:
                return int(batch_fn(batch))
            for wk in batch:
                self.relation.update_for_work(wk)
        except Exception:
            for wk in batch:
                self.enqueue_relation(wk)
            raise
        return len(batch)

    def upsert_document(
        self, doc: IndexDocument, *, sync_relations: bool = True
    ) -> list[int]:
        chunks = self.processor.chunk(doc)
        concepts = self.processor.extract_concepts(doc)
        title_tokens = self.processor.tokenize(doc.title)
        headings_str = " ".join(
            dict.fromkeys(ch.section_path for ch in chunks if ch.section_path)
        )
        headings_tokens = self.processor.tokenize(headings_str)
        summary_tokens = self.processor.tokenize(doc.summary)
        concepts_tokens = self.processor.tokenize(
            " ".join(c.concept for c in concepts)
            + (" " + " ".join(doc.domains) if doc.domains else "")
        )
        # SqliteFts5LexicalPlugin 支持 concepts 参数同步落库 doc_concepts + concept_stats
        if isinstance(self.lexical, SqliteFts5LexicalPlugin):
            chunk_ids = self.lexical.upsert_doc(
                doc,
                chunks,
                title_tokens=title_tokens,
                headings_tokens=headings_tokens,
                summary_tokens=summary_tokens,
                concepts_tokens=concepts_tokens,
                concepts=concepts,
            )
        else:
            chunk_ids = self.lexical.upsert_doc(
                doc,
                chunks,
                title_tokens=title_tokens,
                headings_tokens=headings_tokens,
                summary_tokens=summary_tokens,
                concepts_tokens=concepts_tokens,
            )
        self.vector.upsert_doc(doc, chunks, chunk_ids)
        if sync_relations:
            try:
                self.relation.update_for_work(doc.work_key, namespace=doc.namespace)
            except Exception:
                self.enqueue_relation(doc.work_key)
        else:
            self.enqueue_relation(doc.work_key)
        return chunk_ids

    def upsert_item(self, item_id: str, *, sync_relations: bool = True) -> bool:
        if not item_id or self.workspace is None:
            return False
        with self._open_source_db() as db:
            db.execute("BEGIN")
            doc = self._load_item_doc(db, item_id)
            rep_doc = self._load_report_doc(db, item_id) if doc is not None else None
        if doc is None:
            self.delete_doc(f"item:{item_id}", work_key=item_id)
            self.delete_doc(f"report:{item_id}", work_key=item_id)
            return False
        self.upsert_document(doc, sync_relations=sync_relations)
        if rep_doc is not None:
            self.upsert_document(rep_doc, sync_relations=False)
        else:
            self.delete_doc(f"report:{item_id}")
        return True

    def upsert_page(self, page_id: str, *, sync_relations: bool = True) -> bool:
        if not page_id or self.workspace is None:
            return False
        doc = self.read_document(f"page:{page_id}")
        if doc is None:
            self.delete_doc(f"page:{page_id}")
            return False
        self.upsert_document(doc, sync_relations=sync_relations)
        return True

    def delete_doc(self, doc_key: str, *, work_key: str = "") -> None:
        wk = work_key
        if not wk:
            try:
                with self.catalog.connection() as db:
                    row = db.execute(
                        "SELECT work_key FROM indexed_docs WHERE doc_key=?", (doc_key,)
                    ).fetchone()
                    if row:
                        wk = str(row["work_key"])
            except Exception:
                wk = ""
        self.vector.delete_doc(doc_key, wk)
        self.lexical.delete_doc(doc_key)
        if wk:
            # 检查该 work_key 是否还有其他代表文档（如删了 item 但保留了 page，或反之）
            remaining = False
            try:
                with self.catalog.connection() as db:
                    remaining = (
                        db.execute(
                            "SELECT 1 FROM indexed_docs WHERE work_key=? LIMIT 1", (wk,)
                        ).fetchone()
                        is not None
                    )
            except Exception:
                remaining = False
            try:
                if remaining:
                    self.relation.update_for_work(wk)
                else:
                    self.relation.remove_work(wk)
            except Exception:
                pass

    def _compute_watermark(self, src_db: sqlite3.Connection) -> tuple[int, int]:
        sql = "SELECT version FROM search_generation WHERE id=1"
        with self.catalog.connection() as idx_db:
            return src_db.execute(sql).fetchone()[0], idx_db.execute(sql).fetchone()[0]

    def _flush_batch(self, pending: list[dict[str, Any]]) -> None:
        ids = self.lexical.upsert_docs_batch(pending)
        for entry, chunk_ids in zip(pending, ids, strict=True):
            self.vector.upsert_doc(entry["doc"], entry["chunks"], chunk_ids)
        pending.clear()

    @staticmethod
    def _collect_report_revs(
        src_db: sqlite3.Connection, item_disps: dict[str, str]
    ) -> dict[str, tuple[str, str, str]]:
        out: dict[str, tuple[str, str, str]] = {}
        available = {str(r[0]) for r in src_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for sql in (
            """SELECT ris.item_id,
                      COALESCE(json_extract(rr.report_json, '$.id'), rr.id) AS rep_rev,
                      COALESCE(json_extract(rr.report_json, '$.edited_at'), rr.created_at) AS rep_ts
               FROM reading_item_sources ris
               JOIN reading_reports rr ON rr.source_id = ris.source_id
               WHERE rr.status = 'ready' AND rr.report_json IS NOT NULL
               ORDER BY rep_ts DESC""",
            """SELECT i.id AS item_id,
                      COALESCE(json_extract(rr.report_json, '$.id'), rr.id) AS rep_rev,
                      COALESCE(json_extract(rr.report_json, '$.edited_at'), rr.created_at) AS rep_ts
               FROM items i
               JOIN item_revisions ir ON ir.revision_id = i.revision_id
               JOIN reading_source_revisions rsr ON rsr.source_hash = i.source_hash AND rsr.text_hash = ir.text_hash
               JOIN reading_reports rr ON rr.source_id = rsr.id
               WHERE rr.status = 'ready' AND rr.report_json IS NOT NULL
               ORDER BY rep_ts DESC""",
            """SELECT i.id AS item_id, ('ext:' || er.revision || ':' || COALESCE(er.updated_at,'')) AS rep_rev,
                      COALESCE(er.updated_at, '') AS rep_ts
               FROM items i
               JOIN external_reading_reports er ON er.revision = ('original:' || i.source_hash)""",
            """SELECT rir.item_id, ('ext:' || er.revision || ':' || COALESCE(er.updated_at,'')) AS rep_rev,
                      COALESCE(er.updated_at, '') AS rep_ts
               FROM reading_item_external_revisions rir
               JOIN external_reading_reports er ON er.revision = rir.external_revision
               ORDER BY er.updated_at DESC""",
            """SELECT ris.item_id, ('ext:' || er.revision || ':' || COALESCE(er.updated_at,'')) AS rep_rev,
                      COALESCE(er.updated_at, '') AS rep_ts
               FROM reading_item_sources ris
               JOIN external_reading_reports er
                 ON er.revision = ('source:' || ris.source_id) OR er.revision = ('original:' || ris.item_source_hash)
               ORDER BY er.updated_at DESC""",
            """SELECT i.id AS item_id, ('ext:' || er.revision || ':' || COALESCE(er.updated_at,'')) AS rep_rev,
                      COALESCE(er.updated_at, '') AS rep_ts
               FROM items i
               JOIN item_revisions ir ON ir.revision_id = i.revision_id
               JOIN reading_source_revisions rsr ON rsr.source_hash = i.source_hash AND rsr.text_hash = ir.text_hash
               JOIN external_reading_reports er ON er.revision = ('source:' || rsr.id)
               ORDER BY er.updated_at DESC""",
        ):
            if not set(re.findall(r"(?:FROM|JOIN)\s+(\w+)", sql)).issubset(available):
                continue
            for r in src_db.execute(sql).fetchall():
                iid = str(r["item_id"])
                if iid in item_disps and f"report:{iid}" not in out:
                    out[f"report:{iid}"] = (
                        str(r["rep_rev"] or ""),
                        str(r["rep_ts"] or ""),
                        item_disps[iid],
                    )
        return out

    def ensure_indexed(self, *, sync_relations: bool = True, force: bool = False) -> dict[str, Any]:
        """增量消费 search_changelog，冷建/签名变更/代际重置时自动回退全量对账。"""
        if self.workspace is None or not Path(self.workspace.db_path).exists():
            return {"indexed": 0, "deleted": 0, "relations_updated": 0}
        with self._backfill_lock:
            self.catalog.open()
            with self._open_source_db() as src_db:
                src_db.execute("BEGIN")
                wm = self._compute_watermark(src_db)
                src_epoch = get_workspace_epoch(src_db)
                seq_row = src_db.execute("SELECT COALESCE(MAX(seq), 0) FROM search_changelog").fetchone()
                cur_max_seq = int(seq_row[0]) if seq_row else 0
                idx_epoch = self.catalog.get_meta("workspace_epoch")
                last_raw = self.catalog.get_meta("last_synced_seq", "-1")
                last_seq = int(last_raw) if last_raw.lstrip("-").isdigit() else -1
                force = (force or not src_epoch or idx_epoch != src_epoch or last_seq < 0 or cur_max_seq < last_seq
                         or self.catalog.get_meta("index_signature") != self.index_signature
                         or self.catalog.get_meta("backfill_status", "ready") != "ready")
                need_full = force
                if not need_full and wm == self._synced_watermark and cur_max_seq == last_seq:
                    return {"indexed": 0, "deleted": 0, "relations_updated": 0}

                to_delete: list[str] = []
                to_upsert: list[str] = []
                idx_revs: dict[str, tuple[str, str, str]] = {}

                if not need_full:
                    latest_op: dict[str, str] = {}
                    for r in src_db.execute(
                        "SELECT seq, doc_key, op FROM search_changelog WHERE seq > ? ORDER BY seq ASC",
                        (last_seq,),
                    ).fetchall():
                        dk = str(r["doc_key"] or "")
                        if dk in {"*", "report:*"}:
                            need_full = True
                            break
                        if dk:
                            latest_op[dk] = str(r["op"] or "upsert")
                    if not need_full:
                        del_set: set[str] = set()
                        up_set: set[str] = set()
                        for dk, op in latest_op.items():
                            if op == "delete":
                                del_set.add(dk)
                                if dk.startswith("item:"):
                                    del_set.add(f"report:{dk[5:]}")
                            else:
                                up_set.add(dk)
                                if dk.startswith("item:"):
                                    up_set.add(f"report:{dk[5:]}")
                        idx_revs = {dk: ("", "", "") for dk in (del_set | up_set)}
                        to_delete = sorted(del_set)
                        to_upsert = [dk for dk in dict.fromkeys(up_set) if dk not in del_set]

                if need_full:
                    src_revs: dict[str, tuple[str, str, str]] = {}
                    item_disps: dict[str, str] = {}
                    for r in src_db.execute(
                        """SELECT i.id, i.revision_id, i.updated_at,
                                  COALESCE(c.disposition, 'keep') AS disposition,
                                  json_extract(r.metadata, '$.status') AS status,
                                  json_extract(r.metadata, '$.withdrawn') AS withdrawn
                           FROM items i
                           JOIN item_revisions r ON r.revision_id = i.revision_id
                           LEFT JOIN library_curation c ON c.item_id = i.id AND c.revision_id = i.revision_id"""
                    ).fetchall():
                        if r["withdrawn"] or r["status"] in ("withdrawn", "revoked", "deleted"):
                            continue
                        iid = str(r["id"])
                        disp = str(r["disposition"] or "keep")
                        item_disps[iid] = disp
                        src_revs[f"item:{iid}"] = (
                            str(r["revision_id"]),
                            str(r["updated_at"] or ""),
                            disp,
                        )
                    src_revs.update(self._collect_report_revs(src_db, item_disps))
                    has_pages = (
                        src_db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_pages'"
                        ).fetchone()
                        is not None
                    )
                    if has_pages:
                        for r in src_db.execute(
                            "SELECT p.id, p.revision_id, r.metadata FROM knowledge_pages p "
                            "JOIN knowledge_revisions r ON r.revision_id=p.revision_id"
                        ).fetchall():
                            meta = _parse_json(r["metadata"], {})
                            source_id = meta.get("source_item_id")
                            if source_id and f"item:{source_id}" not in src_revs:
                                continue
                            status = str(meta.get("status") or "active")
                            disp = "archive" if status in ("retracted", "archived", "deleted") else (
                                "core" if str(meta.get("trust_tier") or "") == "human_verified" else "keep"
                            )
                            src_revs[f"page:{r['id']}"] = (
                                str(r["revision_id"]),
                                str(meta.get("updated_at") or meta.get("published_at") or ""),
                                disp,
                            )

                    with self.catalog.connection() as idx_db:
                        idx_revs = {
                            str(r["doc_key"]): (
                                str(r["revision_id"]),
                                str(r["updated_at"] or ""),
                                str(r["disposition"] or "keep"),
                            )
                            for r in idx_db.execute(
                                "SELECT doc_key, revision_id, updated_at, disposition FROM indexed_docs"
                            ).fetchall()
                        }

                    to_delete = [dk for dk in idx_revs if dk not in src_revs]
                    changed = {dk for dk, rev in src_revs.items() if force or idx_revs.get(dk) != rev}
                    to_upsert = [
                        dk for dk in src_revs
                        if dk in changed or (dk.startswith("report:") and f"item:{dk[7:]}" in changed)
                    ]

                if not force and not to_delete and not to_upsert:
                    self.catalog.set_meta("workspace_epoch", src_epoch)
                    self.catalog.set_meta("last_synced_seq", str(cur_max_seq))
                    self.catalog.set_meta("index_signature", self.index_signature)
                    self.catalog.set_meta("backfill_status", "ready")
                    self._synced_watermark = wm
                    self._trim_changelog(src_db, cur_max_seq)
                    return {"indexed": 0, "deleted": 0, "relations_updated": 0}

                def _delete_with_cascade(dk: str) -> None:
                    linked_pages: list[str] = []
                    if dk.startswith("item:"):
                        with self.catalog.connection() as idx_db:
                            linked_pages = [
                                str(r[0])
                                for r in idx_db.execute(
                                    "SELECT doc_key FROM indexed_docs WHERE source_item_id=? AND source_type='knowledge_page'",
                                    (dk[5:],),
                                ).fetchall()
                            ]
                    self.delete_doc(dk)
                    for pdk in linked_pages:
                        if pdk not in del_done:
                            self.delete_doc(pdk)
                            del_done.add(pdk)

                self.catalog.set_meta("backfill_status", "running")
                del_done: set[str] = set()
                for dk in to_delete:
                    if dk not in del_done:
                        del_done.add(dk)
                        _delete_with_cascade(dk)

                touched_works: list[str] = []
                use_batch = isinstance(self.lexical, SqliteFts5LexicalPlugin)
                pending_batch: list[dict[str, Any]] = []
                for dk in to_upsert:
                    doc = self._load_document(src_db, dk)
                    if doc is None:
                        if dk in idx_revs and dk not in del_done:
                            del_done.add(dk)
                            _delete_with_cascade(dk)
                        continue
                    touched_works.append(doc.work_key)
                    if use_batch:
                        chunks = self.processor.chunk(doc)
                        concepts = self.processor.extract_concepts(doc)
                        pending_batch.append({
                            "doc": doc, "chunks": chunks, "concepts": concepts,
                            "title_tokens": self.processor.tokenize(doc.title),
                            "headings_tokens": self.processor.tokenize(" ".join(dict.fromkeys(ch.section_path for ch in chunks if ch.section_path))),
                            "summary_tokens": self.processor.tokenize(doc.summary),
                            "concepts_tokens": self.processor.tokenize(" ".join(c.concept for c in concepts) + (" " + " ".join(doc.domains) if doc.domains else "")),
                        })
                        self.enqueue_relation(doc.work_key)
                        if len(pending_batch) >= 300:
                            self._flush_batch(pending_batch)
                    else:
                        self.upsert_document(doc, sync_relations=False)
                if pending_batch and use_batch:
                    self._flush_batch(pending_batch)

                rel_updated = 0
                if sync_relations:
                    rel_updated = self.drain_relation_queue(max_works=max(len(touched_works), 64))
                self.catalog.set_meta("workspace_epoch", src_epoch)
                self.catalog.set_meta("last_synced_seq", str(cur_max_seq))
                self.catalog.set_meta("index_signature", self.index_signature)
                self.catalog.set_meta("backfill_status", "ready")
                self._synced_watermark = self._compute_watermark(src_db)
                self._trim_changelog(src_db, cur_max_seq)
                return {
                    "indexed": len(touched_works),
                    "deleted": len(del_done),
                    "relations_updated": rel_updated,
                }

    def _trim_changelog(self, db: sqlite3.Connection, synced_seq: int) -> None:
        """增量同步后裁剪已消费的旧变更记录，只保留最近 CHANGELOG_RETENTION 条；写锁被占则留待下轮。"""
        row = db.execute("SELECT seq FROM search_changelog ORDER BY seq DESC LIMIT 1 OFFSET ?", (CHANGELOG_RETENTION,)).fetchone()
        if row is None or row[0] > synced_seq:
            return
        try:
            with self.workspace.connection(write=True) as wdb:
                wdb.execute("DELETE FROM search_changelog WHERE seq<=?", (row[0],))
        except sqlite3.OperationalError as exc:
            LOGGER.warning("search_changelog 裁剪未执行，留待下次同步：%s", exc)

    def maintenance(self, action: str) -> dict[str, Any]:
        if action == "invalidate":
            self._synced_watermark = None
        self.catalog.open()
        res = self.lexical.maintenance(action)
        res["backfill_status"] = self.catalog.get_meta("backfill_status", "ready")
        res["pending_relations"] = len(self._pending_relations)
        return res


class SearchRuntime:
    """检索与关联运行时容器，封装插件装配、管线与协调器。"""

    def __init__(
        self,
        *,
        workspace: Any,
        catalog: SqliteCatalogStore,
        processor: DocumentProcessor,
        lexical: LexicalIndexPlugin,
        vector: VectorIndexPlugin,
        rankers: list[RankerPlugin],
        relation: RelationEnginePlugin,
        index_config: dict[str, Any] | None = None,
    ) -> None:
        self.workspace = workspace
        self.catalog = catalog
        self.processor = processor
        self.lexical = lexical
        self.vector = vector
        self.rankers = rankers
        self.relation = relation
        self.coordinator = IndexCoordinator(
            workspace,
            catalog=catalog,
            processor=processor,
            lexical=lexical,
            vector=vector,
            relation=relation,
        )
        versions = [(p.capabilities.name, p.capabilities.version) for p in (processor, lexical, vector, relation)]
        fingerprint = json.dumps([5, versions, index_config], sort_keys=True).encode()
        self.coordinator.index_signature = hashlib.sha256(fingerprint).hexdigest()
        self.pipeline = RetrievalPipeline(
            processor=processor,
            lexical=lexical,
            vector=vector,
            rankers=rankers,
            relation=relation,
            document_loader=self.coordinator.read_document,
        )

    @classmethod
    def create_default(
        cls,
        workspace: Any,
        *,
        index_db_path: Path | None = None,
        registry: SearchPluginRegistry = DEFAULT_REGISTRY,
        processor_name: str = "default_text",
        lexical_name: str = "sqlite_fts5",
        vector_name: str = "none",
        ranker_names: tuple[str, ...] = ("bm25_business", "mmr_diversity"),
        relation_name: str = "sqlite_idf_graph",
    ) -> SearchRuntime:
        db_path = index_db_path or (Path(workspace.root) / "search_index.db")
        catalog = SqliteCatalogStore(db_path)
        catalog.open()
        processor = registry.create("processor", processor_name)
        lexical = registry.create("lexical", lexical_name, catalog=catalog)
        vector = registry.create("vector", vector_name)
        rankers = [registry.create("ranker", name) for name in ranker_names]
        relation = registry.create("relation", relation_name, catalog=catalog)
        return cls(
            workspace=workspace,
            catalog=catalog,
            processor=processor,
            lexical=lexical,
            vector=vector,
            rankers=rankers,
            relation=relation,
        )


def get_search_runtime(workspace: Any) -> SearchRuntime:
    """按 workspace 懒加载并缓存 SearchRuntime（零构造函数破坏，自动感知索引重建）。"""
    rt = getattr(workspace, "_search_runtime", None)
    expected_path = Path(workspace.root) / "search_index.db"
    if rt is not None and rt.catalog.db_path == expected_path:
        if not expected_path.exists():
            rt.catalog.invalidate()
            rt.catalog.open()
        return rt
    from search.manager import get_plugin_manager
    return get_plugin_manager(workspace).ensure_runtime()


def reset_search_runtime(workspace: Any) -> None:
    """清理缓存的 SearchRuntime（如 backup.restore 后）。"""
    rt = getattr(workspace, "_search_runtime", None)
    if rt is not None:
        rt.catalog.invalidate()
    if hasattr(workspace, "_search_runtime"):
        delattr(workspace, "_search_runtime")
