"""默认 0 模型强关联图插件（DF 封顶剪枝 + 强门槛宁缺毋滥 + 严格 5-10 篇封顶 + 1 跳 MMR）。"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any

from search.plugins.lexical.sqlite_catalog import PRIMARY_DOMAIN_SQL, SqliteCatalogStore
from search.port import (
    DEFAULT_REGISTRY,
    PluginCapabilities,
    RelatedWork,
    RetrievalFilter,
)
from search.primitives import GENERIC_CONCEPTS, jaccard, title_tokens, tokenize_for_fts

# 强关联硬门槛与数量封顶（宁缺毋滥，绝不凑数）
MIN_STRONG_REL_SCORE = 0.28
MAX_STORED_EDGES_PER_WORK = 12
MAX_REVERSE_UPDATES = 8
MAX_RELATED_RESULTS = 10
# 图谱概念节点：只收被 >=2 篇文档共享的桥接概念，每篇文档至多挂载权重最高的前 8 个
BRIDGING_CONCEPT_MIN_DF = 2
MAX_CONCEPTS_PER_WORK = 8
_CONCEPT_QUERY_CHUNK = 500


def _df_ceiling(total_works: int) -> int:
    """万金油泛词的 DF 封顶：超过它的概念人人都提，既无区分度也不配当桥接节点。"""
    return max(50, min(800, int(total_works * 0.05) + 20))


from core.primitives import now_iso as _now


class SqliteIdfRelationPlugin:
    """0 模型强关联图引擎：DF 封顶剪枝 + 强门槛（宁缺毋滥）+ 严格 5-10 篇封顶 + 工坊 1 跳 MMR。"""

    capabilities = PluginCapabilities(
        name="sqlite_idf_graph",
        slot="relation",
        requires_model=False,
        recommended_max_docs=200_000,
    )

    def __init__(self, catalog: SqliteCatalogStore) -> None:
        self.catalog = catalog

    def update_works_batch(self, work_keys: list[str], *, namespace: str = "default") -> int:
        if not work_keys:
            return 0
        with self.catalog.connection() as db:
            total_works = max(1, int(db.execute(
                "SELECT COUNT(DISTINCT work_key) FROM indexed_docs WHERE namespace=? AND disposition NOT IN ('archive','merge')",
                (namespace,),
            ).fetchone()[0]))
        return sum(1 for wk in work_keys if self.update_for_work(wk, namespace=namespace, total_works=total_works) >= 0)

    def update_for_work(self, work_key: str, *, namespace: str = "default", total_works: int | None = None) -> int:
        """为单个逻辑作品增量计算强关联边（单篇 < 20ms，严禁 O(N^2) 全库扫描）。"""
        with self.catalog.connection(write=True) as db:
            if total_works is None:
                total_works = max(
                    1,
                    int(
                        db.execute(
                            "SELECT COUNT(DISTINCT work_key) FROM indexed_docs WHERE namespace=? AND disposition NOT IN ('archive','merge')",
                            (namespace,),
                        ).fetchone()[0]
                    ),
                )
            src_doc = db.execute(
                f"""SELECT doc_key, title, norm_title_key, knowledge_delta,
                          {PRIMARY_DOMAIN_SQL} AS domain
                   FROM indexed_docs d
                   WHERE namespace=? AND work_key=? AND disposition NOT IN ('archive','merge')
                   ORDER BY CASE WHEN source_type='knowledge_page' THEN 0 ELSE 1 END, updated_at DESC
                   LIMIT 1""",
                (namespace, work_key),
            ).fetchone()
            if src_doc is None:
                db.execute(
                    "DELETE FROM doc_relations WHERE namespace=? AND (src_work_key=? OR dst_work_key=?)",
                    (namespace, work_key, work_key),
                )
                return 0

            src_concepts = db.execute(
                """SELECT dc.concept, dc.weight, COALESCE(cs.df, 1) AS df
                   FROM doc_concepts dc
                   LEFT JOIN concept_stats cs ON cs.namespace=dc.namespace AND cs.concept=dc.concept
                   WHERE dc.namespace=? AND dc.work_key=?""",
                (namespace, work_key),
            ).fetchall()
            if not src_concepts:
                db.execute(
                    "DELETE FROM doc_relations WHERE namespace=? AND src_work_key=?",
                    (namespace, work_key),
                )
                return 0

            # DF 封顶剪枝：过滤高频万金油泛词，10W 篇下每次最多扫几千行
            df_ceiling = _df_ceiling(total_works)
            weighted_src: list[tuple[str, float, float, int]] = []
            for r in src_concepts:
                c = str(r["concept"])
                w = float(r["weight"])
                df = max(1, int(r["df"]))
                if c in GENERIC_CONCEPTS or (total_works >= 30 and df > df_ceiling):
                    continue
                idf = math.log((total_works + 1.5) / (df + 0.5)) + 1.0
                weighted_src.append((c, w * idf, idf, df))

            if not weighted_src:
                db.execute(
                    "DELETE FROM doc_relations WHERE namespace=? AND src_work_key=?",
                    (namespace, work_key),
                )
                return 0

            weighted_src.sort(key=lambda x: (-x[1], x[3]))
            top_src = weighted_src[:8]
            src_norm_sq = sum(x[1] * x[1] for x in top_src) or 1.0
            src_tfidf = {c: tf_idf for c, tf_idf, _, _ in top_src}
            src_idf = {c: idf for c, _, idf, _ in top_src}

            ph = ",".join("?" for _ in top_src)
            neighbor_rows = db.execute(
                f"""SELECT dc.work_key, dc.concept, dc.weight
                    FROM doc_concepts dc
                    WHERE dc.namespace=? AND dc.concept IN ({ph}) AND dc.work_key<>?""",
                [namespace, *(c for c, _, _, _ in top_src), work_key],
            ).fetchall()

            cand_shared: dict[str, list[tuple[str, float]]] = {}
            for nr in neighbor_rows:
                dst = str(nr["work_key"])
                c = str(nr["concept"])
                w = float(nr["weight"])
                cand_shared.setdefault(dst, []).append((c, w * src_idf.get(c, 1.0)))

            if not cand_shared:
                db.execute(
                    "DELETE FROM doc_relations WHERE namespace=? AND src_work_key=?",
                    (namespace, work_key),
                )
                return 0

            # 按共享加权概念总分排序后再截断，避免字典序前 200 丢掉真正强关联
            cand_keys = [
                wk
                for wk, _ in sorted(
                    cand_shared.items(),
                    key=lambda kv: (-sum(w for _, w in kv[1]), -len(kv[1]), kv[0]),
                )[:200]
            ]
            cph = ",".join("?" for _ in cand_keys)
            meta_rows = db.execute(
                f"""SELECT d.work_key, d.doc_key, d.title, d.norm_title_key, d.knowledge_delta,
                           d.source_type, d.trust_tier,
                           {PRIMARY_DOMAIN_SQL} AS domain
                    FROM indexed_docs d
                    WHERE d.namespace=? AND d.work_key IN ({cph}) AND d.disposition NOT IN ('archive','merge')
                    ORDER BY CASE WHEN d.source_type='knowledge_page' THEN 0 ELSE 1 END, d.updated_at DESC""",
                [namespace, *cand_keys],
            ).fetchall()

            cand_meta: dict[str, dict[str, Any]] = {}
            for mr in meta_rows:
                wk = str(mr["work_key"])
                if wk not in cand_meta:
                    cand_meta[wk] = dict(mr)

            src_title_toks = title_tokens(str(src_doc["title"] or ""))
            src_norm = str(src_doc["norm_title_key"] or "")
            src_dom = str(src_doc["domain"] or "")

            strong_edges: list[tuple[str, float, str, list[str]]] = []
            for dst_wk, pairs in cand_shared.items():
                meta = cand_meta.get(dst_wk)
                if meta is None:
                    continue
                if src_norm and str(meta.get("norm_title_key") or "") == src_norm:
                    continue

                shared_names = [c for c, _ in sorted(pairs, key=lambda x: -x[1])]
                dot = sum(src_tfidf.get(c, 0.0) * dst_v for c, dst_v in pairs)
                dst_norm_sq = sum(dst_v * dst_v for _, dst_v in pairs) + 1.0
                cos_sim = dot / math.sqrt(src_norm_sq * dst_norm_sq)
                title_sim = jaccard(src_title_toks, title_tokens(str(meta.get("title") or "")))

                # 强关联硬门槛：至少共享 >= 2 个高 IDF 概念，或 1 个超稀缺概念 + 标题强相关
                if len(shared_names) < 2 and not (len(shared_names) == 1 and title_sim >= 0.25):
                    continue

                score = round(min(1.0, cos_sim * 0.78 + title_sim * 0.35 + min(0.15, len(shared_names) * 0.04)), 4)
                if score < MIN_STRONG_REL_SCORE:
                    continue

                # 判定关联类型：反例 / 跨领域 / 同题纵深
                if str(meta.get("knowledge_delta") or "") == "counter_evidence":
                    rel_kind = "counter_evidence"
                elif src_dom and str(meta.get("domain") or "") and str(meta.get("domain")) != src_dom:
                    rel_kind = "cross_domain"
                else:
                    rel_kind = "same_topic"

                strong_edges.append((dst_wk, score, rel_kind, shared_names[:5]))

            strong_edges.sort(key=lambda e: (-e[1], e[0]))
            kept = strong_edges[:MAX_STORED_EDGES_PER_WORK]
            ts = _now()
            db.execute(
                "DELETE FROM doc_relations WHERE namespace=? AND src_work_key=?",
                (namespace, work_key),
            )
            for dst_wk, score, rel_kind, shared in kept:
                ev_chunks = self._pick_evidence_chunks(db, cand_meta[dst_wk]["doc_key"], shared)
                db.execute(
                    """INSERT INTO doc_relations(
                        namespace, src_work_key, dst_work_key, score, lex_score, vec_score,
                        relation_kind, shared_concepts, evidence_chunks, updated_at
                    ) VALUES (?,?,?,?,?,0.0,?,?,?,?)""",
                    (
                        namespace,
                        work_key,
                        dst_wk,
                        score,
                        score,
                        rel_kind,
                        json.dumps(shared, ensure_ascii=False),
                        json.dumps(ev_chunks),
                        ts,
                    ),
                )

            # 反向仅增量更新 Top-8 强邻居（且仅在进入对方 Top-12 时替换，防止写放大）
            for dst_wk, score, rel_kind, shared in kept[:MAX_REVERSE_UPDATES]:
                rev_ev = self._pick_evidence_chunks(db, str(src_doc["doc_key"]), shared[:4])
                db.execute(
                    """INSERT INTO doc_relations(
                        namespace, src_work_key, dst_work_key, score, lex_score, vec_score,
                        relation_kind, shared_concepts, evidence_chunks, updated_at
                    ) VALUES (?,?,?,?,?,0.0,?,?,?,?)
                    ON CONFLICT(namespace, src_work_key, dst_work_key)
                    DO UPDATE SET score=excluded.score, lex_score=excluded.lex_score,
                                  relation_kind=excluded.relation_kind,
                                  shared_concepts=excluded.shared_concepts,
                                  evidence_chunks=excluded.evidence_chunks,
                                  updated_at=excluded.updated_at""",
                    (
                        namespace,
                        dst_wk,
                        work_key,
                        score,
                        score,
                        rel_kind,
                        json.dumps(shared, ensure_ascii=False),
                        json.dumps(rev_ev),
                        ts,
                    ),
                )
                # 裁剪对方超过 Top-12 的尾部弱边
                db.execute(
                    """DELETE FROM doc_relations
                       WHERE namespace=? AND src_work_key=?
                         AND dst_work_key NOT IN (
                             SELECT dst_work_key FROM doc_relations
                             WHERE namespace=? AND src_work_key=?
                             ORDER BY score DESC LIMIT ?
                         )""",
                    (namespace, dst_wk, namespace, dst_wk, MAX_STORED_EDGES_PER_WORK),
                )
            return len(kept)

    @staticmethod
    def _pick_evidence_chunks(
        db: Any, doc_key: str, shared_concepts: list[str]
    ) -> list[int]:
        phrases = [tokenize_for_fts(c) for c in shared_concepts[:4]]
        expr = " OR ".join(f'tokens:"{phrase}"' for phrase in phrases if phrase)
        if not expr:
            return []
        # 限制到作品成员的连续行号范围，报告只提供概念线索。
        docs = db.execute(
            """SELECT d.doc_key,
                      (SELECT MIN(chunk_id) FROM chunks WHERE doc_key=d.doc_key),
                      (SELECT MAX(chunk_id) FROM chunks WHERE doc_key=d.doc_key)
               FROM indexed_docs src JOIN indexed_docs d ON d.namespace=src.namespace AND d.work_key=src.work_key
               WHERE src.doc_key=? AND d.disposition NOT IN ('archive','merge') AND d.doc_key NOT LIKE 'report:%'
               ORDER BY (d.doc_key=?) DESC, d.doc_key""",
            (doc_key, doc_key),
        )
        for key, lo, hi in docs:
            if lo is None:
                continue
            rows = db.execute(
                """SELECT c.chunk_id FROM chunk_fts JOIN chunks c ON c.chunk_id=chunk_fts.rowid
                   WHERE chunk_fts MATCH ? AND chunk_fts.rowid BETWEEN ? AND ? AND c.doc_key=?
                   ORDER BY bm25(chunk_fts, 2.0, 1.0), c.chunk_id LIMIT 2""", (expr, lo, hi, key),
            ).fetchall()
            if rows:
                return [int(row[0]) for row in rows]
        return []

    def remove_work(self, work_key: str, *, namespace: str = "default") -> None:
        with self.catalog.connection(write=True) as db:
            db.execute(
                "DELETE FROM doc_relations WHERE namespace=? AND (src_work_key=? OR dst_work_key=?)",
                (namespace, work_key, work_key),
            )

    def semantic_links(
        self, work_keys: tuple[str, ...] = (), *, namespace: str = "default"
    ) -> tuple[list[tuple[str, str, float, str, list[str]]], list[tuple[str, str, float, int]]]:
        """图谱投影的只读数据源，返回 (强关联文档对, 桥接概念行)；不写任何状态。

        文档对已对称化 (a<b, 取两向最高分)；概念行为 (work_key, concept, weight, df)，覆盖这些概念的全体文档。
        work_keys 为空表示取整个空间。
        """
        keys = tuple(dict.fromkeys(k for k in work_keys if k))
        with self.catalog.connection() as db:
            scope, extra = "1=1", []
            if keys:
                ph = ",".join("?" for _ in keys)
                scope = f"(src_work_key IN ({ph}) OR dst_work_key IN ({ph}))"
                extra = [*keys, *keys]
            rows = db.execute(
                f"""SELECT src_work_key, dst_work_key, score, relation_kind, shared_concepts
                    FROM doc_relations WHERE namespace=? AND score>=? AND {scope}""",
                [namespace, MIN_STRONG_REL_SCORE, *extra],
            ).fetchall()
            pairs: dict[tuple[str, str], tuple[float, str, list[str]]] = {}
            for r in rows:
                a, b = sorted((str(r["src_work_key"]), str(r["dst_work_key"])))
                if a == b:
                    continue
                try:
                    shared = [str(x) for x in json.loads(r["shared_concepts"] or "[]")]
                except (TypeError, ValueError):
                    shared = []
                best = pairs.get((a, b))
                merged = list(dict.fromkeys([*(best[2] if best else []), *shared]))[:5]
                # 强关联语义上对称：两向都有时取最高分，只留一向时补齐反向
                pairs[(a, b)] = (float(r["score"]), str(r["relation_kind"] or "same_topic"), merged) if (
                    best is None or float(r["score"]) > best[0]
                ) else (best[0], best[1], merged)

            total_works = int(db.execute(
                "SELECT COUNT(DISTINCT work_key) FROM indexed_docs WHERE namespace=? AND disposition NOT IN ('archive','merge')",
                (namespace,),
            ).fetchone()[0])
            df_cap = _df_ceiling(total_works) if total_works >= 30 else 10**9
            where = "AND dc.work_key IN (%s)" % ",".join("?" for _ in keys) if keys else ""
            bridging = {
                str(r["concept"])
                for r in db.execute(
                    f"""SELECT DISTINCT dc.concept
                        FROM doc_concepts dc JOIN concept_stats cs
                          ON cs.namespace=dc.namespace AND cs.concept=dc.concept
                        WHERE dc.namespace=? AND cs.df BETWEEN ? AND ? {where}""",
                    [namespace, BRIDGING_CONCEPT_MIN_DF, df_cap, *keys],
                ).fetchall()
                if str(r["concept"]) not in GENERIC_CONCEPTS
            }
            concepts: list[tuple[str, str, float, int]] = []
            if bridging:
                # 桥接概念可能上千：分块查询规避单语句变量数上限，再在内存里统一按文档取权重最高的前 8 个
                order = sorted(bridging)
                rows: list[Any] = []
                for i in range(0, len(order), _CONCEPT_QUERY_CHUNK):
                    part = order[i : i + _CONCEPT_QUERY_CHUNK]
                    cph = ",".join("?" for _ in part)
                    rows.extend(db.execute(
                        f"""SELECT dc.work_key, dc.concept, dc.weight, cs.df
                            FROM doc_concepts dc JOIN concept_stats cs
                              ON cs.namespace=dc.namespace AND cs.concept=dc.concept
                            WHERE dc.namespace=? AND dc.concept IN ({cph})""",
                        [namespace, *part],
                    ).fetchall())
                per_work: dict[str, int] = {}
                for r in sorted(rows, key=lambda r: (str(r["work_key"]), -float(r["weight"]), str(r["concept"]))):
                    wk = str(r["work_key"])
                    if per_work.get(wk, 0) < MAX_CONCEPTS_PER_WORK:
                        per_work[wk] = per_work.get(wk, 0) + 1
                        concepts.append((wk, str(r["concept"]), float(r["weight"]), int(r["df"])))
        return [(a, b, s, kind, shared) for (a, b), (s, kind, shared) in pairs.items()], concepts

    def related_works(
        self, work_key: str, flt: RetrievalFilter, *, limit: int = 8
    ) -> list[RelatedWork]:
        """单表 O(1) 读取高度关联文章（严格封顶 5-10 篇，绝不用同领域弱关联凑数）。"""
        cap = max(1, min(MAX_RELATED_RESULTS, int(limit or 8)))
        with self.catalog.connection() as db:
            rows = db.execute(
                """SELECT dst_work_key, score, relation_kind, shared_concepts, evidence_chunks
                   FROM doc_relations
                   WHERE namespace=? AND src_work_key=? AND score >= ?
                   ORDER BY score DESC LIMIT ?""",
                (flt.namespace, work_key, MIN_STRONG_REL_SCORE, MAX_STORED_EDGES_PER_WORK),
            ).fetchall()
            if not rows:
                return []
            return self._hydrate_related(db, rows, flt, cap=cap)

    def expand_related(
        self, seed_work_keys: tuple[str, ...], flt: RetrievalFilter, *, limit: int = 8
    ) -> list[RelatedWork]:
        """工坊 1 跳强关联扩散 + MMR 近重复去重（严格封顶 5-10 篇，优先反例与认知页）。"""
        seeds = tuple(dict.fromkeys(k for k in seed_work_keys if k))
        if not seeds:
            return []
        cap = max(1, min(MAX_RELATED_RESULTS, int(limit or 8)))
        ph = ",".join("?" for _ in seeds)
        with self.catalog.connection() as db:
            rows = db.execute(
                f"""SELECT dst_work_key, MAX(score) AS max_score, SUM(score) AS sum_score,
                           relation_kind, shared_concepts, evidence_chunks
                    FROM doc_relations
                    WHERE namespace=? AND src_work_key IN ({ph})
                      AND dst_work_key NOT IN ({ph})
                      AND score >= ?
                    GROUP BY dst_work_key
                    ORDER BY sum_score DESC, max_score DESC
                    LIMIT 24""",
                [flt.namespace, *seeds, *seeds, MIN_STRONG_REL_SCORE],
            ).fetchall()
            if not rows:
                return []
            adapted = [
                {
                    "dst_work_key": r["dst_work_key"],
                    "score": float(r["max_score"]),
                    "relation_kind": r["relation_kind"],
                    "shared_concepts": r["shared_concepts"],
                    "evidence_chunks": r["evidence_chunks"],
                }
                for r in rows
            ]
            hydrated = self._hydrate_related(db, adapted, flt, cap=cap * 2)

        # MMR 近重复标题去重 + 优先混出 counter_evidence / human_verified
        selected: list[RelatedWork] = []
        seen_titles: list[set[str]] = []
        hydrated.sort(
            key=lambda w: (
                w.score
                + (0.12 if w.relation_kind == "counter_evidence" else 0.0)
                + (0.08 if w.trust_tier == "human_verified" else 0.0)
            ),
            reverse=True,
        )
        for work in hydrated:
            ttoks = title_tokens(work.title)
            if any(jaccard(ttoks, prev) >= 0.72 for prev in seen_titles):
                continue
            selected.append(work)
            seen_titles.append(ttoks)
            if len(selected) >= cap:
                break
        return selected

    @staticmethod
    def _hydrate_related(
        db: Any, rows: list[Any], flt: RetrievalFilter, *, cap: int
    ) -> list[RelatedWork]:
        dst_keys = [str(r["dst_work_key"]) for r in rows]
        if not dst_keys:
            return []
        ph = ",".join("?" for _ in dst_keys)
        vis_sql = " AND d.visibility=?" if flt.visibility else ""
        params: list[Any] = [flt.namespace, *dst_keys]
        if flt.visibility:
            params.append(flt.visibility)
        doc_rows = db.execute(
            f"""SELECT d.work_key, d.doc_key, d.source_type, d.source_id, d.title,
                       d.trust_tier, d.visibility, d.updated_at, d.summary,
                       {PRIMARY_DOMAIN_SQL} AS domain
                FROM indexed_docs d
                WHERE d.namespace=? AND d.work_key IN ({ph})
                  AND d.disposition NOT IN ('archive','merge') AND d.doc_key NOT LIKE 'report:%'{vis_sql}
                ORDER BY CASE WHEN d.source_type='knowledge_page' THEN 0 ELSE 1 END, d.updated_at DESC""",
            params,
        ).fetchall()
        doc_by_work: dict[str, dict[str, Any]] = {}
        for dr in doc_rows:
            wk = str(dr["work_key"])
            if wk not in doc_by_work:
                doc_by_work[wk] = dict(dr)

        # 批量加载证据章节路径
        ev_ids: list[int] = []
        for r in rows:
            try:
                ev_ids.extend(int(x) for x in json.loads(r["evidence_chunks"] or "[]")[:2])
            except (TypeError, ValueError):
                pass
        evidence: dict[int, dict[str, Any]] = {}
        if ev_ids:
            eph = ",".join("?" for _ in set(ev_ids))
            for cr in db.execute(
                f"""SELECT c.chunk_id, c.doc_key, c.section_path, c.passage_id, c.passage_end_id,
                           c.char_start, c.char_end, c.page_start, c.page_end, d.revision_id, d.text_hash
                    FROM chunks c JOIN indexed_docs d ON d.doc_key=c.doc_key WHERE c.chunk_id IN ({eph})""",
                list(set(ev_ids)),
            ).fetchall():
                evidence[int(cr["chunk_id"])] = dict(cr)

        out: list[RelatedWork] = []
        exclude = set(flt.exclude_work_keys)
        for r in rows:
            wk = str(r["dst_work_key"])
            if wk in exclude:
                continue
            meta = doc_by_work.get(wk)
            if meta is None:
                continue
            try:
                shared = tuple(str(x) for x in json.loads(r["shared_concepts"] or "[]")[:5])
            except (TypeError, ValueError):
                shared = ()
            try:
                cids = [int(x) for x in json.loads(r["evidence_chunks"] or "[]")[:2]]
            except (TypeError, ValueError):
                cids = []
            ev = tuple(evidence[c] for c in cids if c in evidence)
            if ev:
                owner = next((d for d in doc_rows if d["doc_key"] == ev[0]["doc_key"] and d["work_key"] == wk), None)
                if owner is not None:
                    meta = dict(owner)
                ev = tuple(e for e in ev if e["doc_key"] == meta["doc_key"])
            ev_secs = tuple(dict.fromkeys(e["section_path"] for e in ev if e["section_path"]))
            out.append(
                RelatedWork(
                    work_key=wk,
                    doc_key=str(meta["doc_key"]),
                    source_type=str(meta["source_type"]),
                    source_id=str(meta["source_id"]),
                    title=str(meta["title"]),
                    domain=str(meta.get("domain") or "未分类"),
                    trust_tier=str(meta.get("trust_tier") or "archived_vault"),
                    visibility=str(meta.get("visibility") or "local_only"),
                    score=float(r["score"]),
                    relation_kind=str(r["relation_kind"] or "same_topic"),
                    shared_concepts=shared,
                    evidence_sections=ev_secs,
                    evidence_chunks=ev,
                    updated_at=str(meta.get("updated_at") or ""),
                    summary=str(meta.get("summary") or ""),
                )
            )
            if len(out) >= cap:
                break
        return out


DEFAULT_REGISTRY.register(
    "relation",
    "sqlite_idf_graph",
    lambda *, catalog, **_: SqliteIdfRelationPlugin(catalog),
    SqliteIdfRelationPlugin.capabilities,
)
