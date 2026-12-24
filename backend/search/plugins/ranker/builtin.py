"""内置无状态业务精排插件（纯 Python，零数据库、零模型依赖）。"""

from __future__ import annotations

from typing import Any

from search.port import (
    DEFAULT_REGISTRY,
    ParsedQuery,
    PluginCapabilities,
    RetrievalFilter,
    ScoredCandidate,
)
from search.primitives import GENERIC_CONCEPTS, jaccard, norm_title_key, same_story, title_tokens


class Bm25BusinessRanker:
    """默认业务精排插件：融合多路候选 + 权威/核心加权 + 单篇上限（Per-doc Cap）+ work_key 去重。"""

    capabilities = PluginCapabilities(
        name="bm25_business",
        slot="ranker",
        requires_model=False,
        recommended_max_docs=10_000_000,
    )

    def __init__(self, *, max_chunks_per_work: int = 2) -> None:
        self.max_chunks_per_work = max(1, int(max_chunks_per_work))

    def rank(
        self,
        pq: ParsedQuery,
        channels: dict[str, list[ScoredCandidate]],
        flt: RetrievalFilter,
        *,
        limit: int,
    ) -> list[ScoredCandidate]:
        # 支持多路 RRF 融合（如果只存在单路词法，则自然退化为 BM25 归一化分）
        active_channels = {k: v for k, v in channels.items() if v}
        if not active_channels:
            return []

        merged: dict[int | str, ScoredCandidate] = {}
        rrf_scores: dict[int | str, float] = {}
        multi = len(active_channels) > 1

        for ch_name, cands in active_channels.items():
            max_sc = max((c.score for c in cands), default=1.0) or 1.0
            for idx, cand in enumerate(cands, 1):
                key = cand.item_id
                if key not in merged or cand.channel == "lexical_chunk":
                    merged[key] = cand
                if multi:
                    rrf_scores[key] = rrf_scores.get(key, 0.0) + (1.0 / (60.0 + idx))
                else:
                    rrf_scores[key] = max(rrf_scores.get(key, 0.0), cand.score / max_sc)

        scored: list[ScoredCandidate] = []
        for key, cand in merged.items():
            base = rrf_scores[key]
            meta = cand.meta
            mult = 1.0
            trust = str(meta.get("trust_tier") or "")
            if trust == "human_verified":
                mult *= 1.25
            elif trust == "ai_anchored":
                mult *= 1.10
            if str(meta.get("disposition") or "") == "core":
                mult *= 1.15
            if str(meta.get("source_type") or "") == "knowledge_page":
                mult *= 1.08

            # 标题词元命中轻微加分（非泛词）
            title_l = str(meta.get("title") or "").lower()
            if title_l and pq.terms:
                thits = sum(1 for t in pq.terms if t in title_l and t not in GENERIC_CONCEPTS)
                if thits:
                    mult *= 1.0 + min(0.35, thits * 0.12)

            scored.append(
                ScoredCandidate(
                    item_id=cand.item_id,
                    doc_key=cand.doc_key,
                    work_key=cand.work_key,
                    score=round(base * mult, 6),
                    channel=cand.channel,
                    meta=meta,
                )
            )

        scored.sort(
            key=lambda c: (c.score, str(c.meta.get("updated_at") or "")),
            reverse=True,
        )

        # 单作品出块上限（Per-doc Cap）防单篇长文刷屏
        picked: list[ScoredCandidate] = []
        per_work: dict[str, int] = {}
        seen_norm: dict[str, list[tuple[str, dict[str, Any]]]] = {}  # 归一标题 → 已保留的 (作品, meta)
        bodies: dict[str, set[str]] = {}
        for cand in scored:
            wk = cand.work_key or cand.doc_key
            nk = str(cand.meta.get("norm_title_key") or norm_title_key(str(cand.meta.get("title") or "")))
            # 同题只是线索：正文摘要也高度重合才按通稿折叠，同名不同文的作品必须各自保留
            if nk and any(swk != wk and same_story(cand.meta, smeta, bodies) for swk, smeta in seen_norm.get(nk, ())):
                continue
            if per_work.get(wk, 0) >= self.max_chunks_per_work:
                continue
            per_work[wk] = per_work.get(wk, 0) + 1
            if nk:
                seen_norm.setdefault(nk, []).append((wk, cand.meta))
            picked.append(cand)
            if len(picked) >= limit:
                break
        return picked


class MmrDiversityRanker:
    """轻量近重复多样性重排插件：避免同题通稿刷屏，优先保留不同视角与高可信认知页。"""

    capabilities = PluginCapabilities(
        name="mmr_diversity",
        slot="ranker",
        requires_model=False,
        recommended_max_docs=10_000_000,
    )

    def rank(
        self,
        pq: ParsedQuery,
        channels: dict[str, list[ScoredCandidate]],
        flt: RetrievalFilter,
        *,
        limit: int,
    ) -> list[ScoredCandidate]:
        cands = channels.get("ranked") or next(iter(channels.values()), [])
        if len(cands) <= 1:
            return list(cands[:limit])

        selected: list[ScoredCandidate] = []
        selected_titles: list[tuple[str, set[str], dict[str, Any]]] = []
        bodies: dict[str, set[str]] = {}
        for cand in cands:
            wk = cand.work_key
            ttoks = title_tokens(str(cand.meta.get("title") or ""))
            # 不同作品且标题高度近似只是线索：正文摘要也高度重合才判为同事件通稿复读
            is_dup_event = any(
                swk != wk and jaccard(ttoks, sttoks) >= 0.72 and same_story(cand.meta, smeta, bodies)
                for swk, sttoks, smeta in selected_titles
            )
            if is_dup_event:
                continue
            selected.append(cand)
            selected_titles.append((wk, ttoks, cand.meta))
            if len(selected) >= limit:
                break
        return selected


DEFAULT_REGISTRY.register(
    "ranker",
    "bm25_business",
    lambda **kw: Bm25BusinessRanker(max_chunks_per_work=int(kw.get("max_chunks_per_work", 2))),
    Bm25BusinessRanker.capabilities,
)
DEFAULT_REGISTRY.register(
    "ranker",
    "mmr_diversity",
    lambda **_: MmrDiversityRanker(),
    MmrDiversityRanker.capabilities,
)
