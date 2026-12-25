"""默认 0 模型 10W 篇词法检索插件（两级 FTS5 + 稀缺词剪枝，严禁 150 万行宽泛 OR 回表）。"""

from __future__ import annotations

import sqlite3
from typing import Any

from search.plugins.lexical.sqlite_catalog import PRIMARY_DOMAIN_SQL, SqliteCatalogStore
from search.port import (
    ChunkSpec,
    DEFAULT_REGISTRY,
    IndexDocument,
    ParsedQuery,
    PluginCapabilities,
    RetrievalFilter,
    ScoredCandidate,
)
from search.primitives import query_identifiers, tokenize_for_fts


def _scope_sql(scope: str, alias: str = "d") -> str:
    if scope == "core":
        return f"{alias}.disposition='core'"
    if scope == "archived":
        return f"{alias}.disposition IN ('archive','merge')"
    if scope == "all":
        return "1=1"
    return f"{alias}.disposition NOT IN ('archive','merge')"


def _filter_clauses(
    flt: RetrievalFilter, *, alias: str = "d"
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = [f"{alias}.namespace=?", _scope_sql(flt.scope, alias)]
    params: list[Any] = [flt.namespace]
    if flt.exclude_reports:
        clauses.append(f"{alias}.doc_key NOT LIKE 'report:%'")
    if flt.visibility:
        clauses.append(f"{alias}.visibility=?")
        params.append(flt.visibility)
    if flt.domains:
        ph = ",".join("?" for _ in flt.domains)
        clauses.append(
            f"EXISTS (SELECT 1 FROM doc_domains dd WHERE dd.namespace={alias}.namespace "
            f"AND dd.doc_key={alias}.doc_key AND dd.domain IN ({ph}))"
        )
        params.extend(flt.domains)
    if flt.doc_keys:
        ph = ",".join("?" for _ in flt.doc_keys)
        clauses.append(f"{alias}.doc_key IN ({ph})")
        params.extend(flt.doc_keys)
    if flt.exclude_work_keys:
        ph = ",".join("?" for _ in flt.exclude_work_keys)
        clauses.append(f"{alias}.work_key NOT IN ({ph})")
        params.extend(flt.exclude_work_keys)
    if flt.source_types:
        ph = ",".join("?" for _ in flt.source_types)
        clauses.append(f"{alias}.source_type IN ({ph})")
        params.extend(flt.source_types)
    return clauses, params


class SqliteFts5LexicalPlugin:
    """基于独立 search_index.db 的两级 FTS5 词法检索插件（0 模型，稳扛 10W–20W 篇）。"""

    capabilities = PluginCapabilities(
        name="sqlite_fts5",
        slot="lexical",
        concurrent_reads=True,
        requires_model=False,
        recommended_max_docs=200_000,
    )

    def __init__(self, catalog: SqliteCatalogStore) -> None:
        self.catalog = catalog

    @staticmethod
    def _write_fts_row(
        db: Any,
        doc_rowid: int,
        chunk_ids: list[int],
        deleted_ids: list[int],
        title_tokens: str,
        headings_tokens: str,
        summary_tokens: str,
        concepts_tokens: str,
        chunks: list[ChunkSpec],
    ) -> None:
        # 先删旧 FTS 行（contentless_delete=1 或标准 FTS5 均原生支持 DELETE WHERE rowid=?）
        db.execute("DELETE FROM doc_fts WHERE rowid=?", (doc_rowid,))
        for cid in deleted_ids:
            db.execute("DELETE FROM chunk_fts WHERE rowid=?", (cid,))
        db.execute(
            "INSERT INTO doc_fts(rowid, title, headings, summary_tokens, concepts_tokens) VALUES (?,?,?,?,?)",
            (doc_rowid, title_tokens, headings_tokens, summary_tokens, concepts_tokens),
        )
        for cid, ch in zip(chunk_ids, chunks, strict=True):
            sec_toks = tokenize_for_fts(ch.section_path) if ch.section_path else ""
            db.execute(
                "INSERT INTO chunk_fts(rowid, section_path, tokens) VALUES (?,?,?)",
                (cid, sec_toks, ch.tokens),
            )

    def upsert_doc(
        self,
        doc: IndexDocument,
        chunks: list[ChunkSpec],
        *,
        title_tokens: str,
        headings_tokens: str,
        summary_tokens: str,
        concepts_tokens: str,
        concepts: list[Any] | None = None,
    ) -> list[int]:
        with self.catalog.connection(write=True) as db:
            doc_rowid, chunk_ids, deleted_ids = self.catalog.upsert_doc_metadata(
                db, doc, chunks, concepts or []
            )
            self._write_fts_row(
                db, doc_rowid, chunk_ids, deleted_ids,
                title_tokens, headings_tokens, summary_tokens, concepts_tokens, chunks,
            )
            return chunk_ids

    def upsert_docs_batch(self, entries: list[dict[str, Any]]) -> list[list[int]]:
        """单写事务批量写入多篇文档，避免 10W 篇冷建逐篇 commit 放大 IO。"""
        if not entries:
            return []
        inserted_ids: list[list[int]] = []
        with self.catalog.connection(write=True) as db:
            for it in entries:
                doc_rowid, chunk_ids, deleted_ids = self.catalog.upsert_doc_metadata(
                    db, it["doc"], it["chunks"], it.get("concepts") or []
                )
                inserted_ids.append(chunk_ids)
                self._write_fts_row(
                    db, doc_rowid, chunk_ids, deleted_ids,
                    it["title_tokens"], it["headings_tokens"], it["summary_tokens"], it["concepts_tokens"], it["chunks"],
                )
        return inserted_ids

    def delete_doc(self, doc_key: str) -> None:
        with self.catalog.connection(write=True) as db:
            doc_rowid, chunk_ids, _, _ = self.catalog.delete_doc_metadata(db, doc_key)
            if doc_rowid is not None:
                db.execute("DELETE FROM doc_fts WHERE rowid=?", (doc_rowid,))
            for cid in chunk_ids:
                db.execute("DELETE FROM chunk_fts WHERE rowid=?", (cid,))

    def _select_rare_expr(self, db: sqlite3.Connection, pq: ParsedQuery, namespace: str) -> str:
        """基于 concept_stats 挑选最低 DF 的 2-3 个稀缺词构成高选择性查询，避免高频 2-gram 扫库。"""
        if query_identifiers(pq.raw):
            return pq.strict_expr or pq.relaxed_expr
        if not pq.terms:
            return pq.strict_expr or pq.relaxed_expr
        if len(pq.terms) <= 2:
            return pq.strict_expr or pq.relaxed_expr

        ph = ",".join("?" for _ in pq.terms)
        rows = db.execute(
            f"SELECT concept, df FROM concept_stats WHERE namespace=? AND concept IN ({ph})",
            [namespace, *pq.terms],
        ).fetchall()
        df_map = {str(r["concept"]): int(r["df"]) for r in rows}
        # 库内低 DF 概念优先 > 英文/型号专词 > 未入库中文词（不再将未入库口语词误判为 df=5）
        def _key(t: str) -> tuple[int, int, int]:
            if t in df_map:
                return (0, df_map[t], -len(t))
            if not ("\u4e00" <= t[0] <= "\u9fff"):
                return (1, 0 if any(c.isdigit() or c in "-.+_" for c in t) else 1, -len(t))
            return (2, 0, -len(t))

        ranked = sorted(pq.terms, key=_key)[:3]
        parts: list[str] = []
        for term in ranked:
            if "\u4e00" <= term[0] <= "\u9fff":
                bgs = [term[i : i + 2] for i in range(len(term) - 1)]
                if len(term) <= 4 and len(bgs) > 1:
                    parts.append('"' + " ".join(bgs) + '"')
                elif bgs:
                    parts.append("(" + " OR ".join(dict.fromkeys(bgs)) + ")")
            else:
                parts.append(f'"{term}"' if any(c in term for c in ("-", ".", "+")) else term)
        return " AND ".join(parts) if len(parts) >= 2 else (parts[0] if parts else pq.relaxed_expr)

    def search_docs(
        self, pq: ParsedQuery, flt: RetrievalFilter, *, limit: int = 100
    ) -> list[ScoredCandidate]:
        expr = pq.relaxed_expr or pq.strict_expr
        if not expr:
            return []
        clauses, params = _filter_clauses(flt, alias="d")
        where_extra = " AND ".join(clauses)
        with self.catalog.connection() as db:
            try:
                doc_rows = db.execute(
                    f"""SELECT d.doc_rowid, d.doc_key, d.work_key, d.source_type, d.source_id,
                               d.title, d.trust_tier, d.visibility, d.disposition, d.updated_at,
                               d.norm_title_key, d.summary, d.source_item_id, d.revision_id,
                               bm25(doc_fts, 5.0, 2.5, 1.5, 3.0) AS fts_rank,
                               {PRIMARY_DOMAIN_SQL} AS primary_domain
                        FROM doc_fts JOIN indexed_docs d ON d.doc_rowid=doc_fts.rowid
                        WHERE doc_fts MATCH ? AND {where_extra}
                        ORDER BY fts_rank LIMIT ?""",
                    [expr, *params, limit],
                ).fetchall()
            except sqlite3.Error:
                return []

        out: list[ScoredCandidate] = []
        for r in doc_rows:
            raw = max(1e-9, -float(r["fts_rank"]))
            out.append(
                ScoredCandidate(
                    item_id=str(r["doc_key"]),
                    doc_key=str(r["doc_key"]),
                    work_key=str(r["work_key"]),
                    score=raw,
                    channel="lexical_doc",
                    meta={**dict(r), "raw_bm25": round(raw, 6)},
                )
            )
        out.sort(key=lambda c: c.score, reverse=True)
        return out[:limit]

    def search_chunks(
        self,
        pq: ParsedQuery,
        flt: RetrievalFilter,
        *,
        limit: int = 120,
        candidate_doc_keys: tuple[str, ...] = (),
    ) -> list[ScoredCandidate]:
        if not pq.relaxed_expr and not pq.strict_expr:
            return []
        clauses, params = _filter_clauses(flt, alias="d")
        scoped_docs = candidate_doc_keys or flt.doc_keys
        if candidate_doc_keys:
            ph = ",".join("?" for _ in candidate_doc_keys)
            clauses.append(f"d.doc_key IN ({ph})")
            params.extend(candidate_doc_keys)
        where_extra = " AND ".join(clauses)
        candidates: dict[int, ScoredCandidate] = {}
        per_work_cap = max(2, min(4, limit // 4 if limit >= 8 else 2))
        work_counts: dict[str, int] = {}
        fetch_limit = limit if scoped_docs else min(max(limit * 4, 80), 600)
        with self.catalog.connection() as db:
            if scoped_docs:
                expressions = (pq.relaxed_expr or pq.strict_expr,)
            else:
                rare_expr = self._select_rare_expr(db, pq, flt.namespace)
                rare_parts = [p.strip() for p in rare_expr.split(" AND ") if p.strip()]
                soft_and = " AND ".join(rare_parts[:2]) if len(rare_parts) >= 3 and not query_identifiers(pq.raw) else ""
                expressions = tuple(dict.fromkeys(e for e in (rare_expr, soft_and, pq.strict_expr) if e))
                if flt.domains and pq.relaxed_expr:
                    domain_rows = db.execute(
                        f"SELECT 1 FROM indexed_docs d WHERE {where_extra} LIMIT 4001", params,
                    ).fetchall()
                    if len(domain_rows) <= 4000:
                        expressions = tuple(dict.fromkeys((*expressions, pq.relaxed_expr)))
            for expr in expressions:
                for _ in range(1 if scoped_docs else 3):
                    previous_count = len(candidates)
                    excluded = [wk for wk, count in work_counts.items() if count >= per_work_cap]
                    exclusion = " AND d.work_key NOT IN (" + ",".join("?" for _ in excluded) + ")" if excluded else ""
                    try:
                        rows = db.execute(
                            f"""SELECT c.chunk_id, c.doc_key, c.chunk_index, c.section_path,
                               c.char_start, c.char_end, c.passage_id,
                               c.passage_end_id, c.page_start, c.page_end,
                               d.work_key, d.source_type, d.source_id, d.source_item_id,
                               d.revision_id, d.text_hash, d.title, d.norm_title_key,
                               d.trust_tier, d.visibility, d.disposition, d.updated_at, d.summary,
                               bm25(chunk_fts, 2.0, 1.0) AS fts_rank,
                               {PRIMARY_DOMAIN_SQL} AS primary_domain
                        FROM chunk_fts JOIN chunks c ON c.chunk_id=chunk_fts.rowid
                        JOIN indexed_docs d ON d.doc_key=c.doc_key
                        WHERE chunk_fts MATCH ? AND {where_extra}{exclusion}
                        ORDER BY fts_rank LIMIT ?""",
                            [expr, *params, *excluded, fetch_limit],
                        ).fetchall()
                    except sqlite3.Error:
                        break
                    for r in rows:
                        cid = int(r["chunk_id"])
                        wk = str(r["work_key"])
                        if cid not in candidates and not scoped_docs and work_counts.get(wk, 0) >= per_work_cap:
                            continue
                        raw = max(1e-9, -float(r["fts_rank"]))
                        cand = ScoredCandidate(
                            item_id=cid, doc_key=str(r["doc_key"]), work_key=str(r["work_key"]),
                            score=raw, channel="lexical_chunk", meta={**dict(r), "raw_bm25": round(raw, 6)},
                        )
                        if cid not in candidates:
                            work_counts[wk] = work_counts.get(wk, 0) + 1
                            candidates[cid] = cand
                        elif cand.score > candidates[cid].score:
                            candidates[cid] = cand
                    if len(candidates) >= limit or len(rows) < fetch_limit or len(candidates) == previous_count:
                        break
                if len(candidates) >= limit:
                    break

        if not scoped_docs and len(candidates) < min(20, limit) and pq.relaxed_expr:
            doc_keys = tuple(c.doc_key for c in self.search_docs(pq, flt, limit=100))
            if doc_keys:
                for cand in self.search_chunks(pq, flt, limit=limit, candidate_doc_keys=doc_keys):
                    cid = int(cand.item_id)
                    if cid not in candidates or cand.score > candidates[cid].score:
                        candidates[cid] = cand
        out = sorted(candidates.values(), key=lambda c: c.score, reverse=True)
        if scoped_docs or len(out) <= 1:
            return out[:limit]
        # 全局封顶，指定文档的段落检索保持完整召回。
        work_counts: dict[str, int] = {}
        primary: list[ScoredCandidate] = []
        for cand in out:
            cnt = work_counts.get(cand.work_key, 0)
            if cnt < per_work_cap:
                primary.append(cand)
                work_counts[cand.work_key] = cnt + 1
        return primary[:limit]

    def maintenance(self, action: str) -> dict[str, Any]:
        if action == "estimate":
            return self.catalog.estimate_size()
        if action == "invalidate":
            return self.catalog.invalidate()
        if action == "optimize":
            with self.catalog.connection(write=True) as db:
                try:
                    db.execute("INSERT INTO chunk_fts(chunk_fts) VALUES('optimize')")
                    db.execute("INSERT INTO doc_fts(doc_fts) VALUES('optimize')")
                except sqlite3.Error:
                    pass
            return {"optimized": True, **self.catalog.estimate_size()}
        return self.catalog.estimate_size()


DEFAULT_REGISTRY.register(
    "lexical",
    "sqlite_fts5",
    lambda *, catalog, **_: SqliteFts5LexicalPlugin(catalog),
    SqliteFts5LexicalPlugin.capabilities,
)
