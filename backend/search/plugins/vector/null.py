"""默认 0 模型空向量插件（0 字节、0 API 调用、0 延迟）。"""

from __future__ import annotations

from search.port import (
    ChunkSpec, DEFAULT_REGISTRY, IndexDocument, ParsedQuery,
    PluginCapabilities, RetrievalFilter, ScoredCandidate,
)


class NullVectorPlugin:
    """默认 0 模型空向量插件（0 字节、0 API 调用、0 延迟）。"""

    capabilities = PluginCapabilities(
        name="none",
        slot="vector",
        requires_model=False,
        recommended_max_docs=10_000_000,
    )

    def upsert_doc(
        self,
        doc: IndexDocument,
        chunks: list[ChunkSpec],
        chunk_ids: list[int],
    ) -> None:
        return None

    def delete_doc(self, doc_key: str, work_key: str) -> None:
        return None

    def search_docs(
        self, pq: ParsedQuery, flt: RetrievalFilter, *, limit: int = 100
    ) -> list[ScoredCandidate]:
        return []

    def search_chunks(
        self,
        pq: ParsedQuery,
        flt: RetrievalFilter,
        *,
        limit: int = 120,
        candidate_doc_keys: tuple[str, ...] = (),
    ) -> list[ScoredCandidate]:
        return []


DEFAULT_REGISTRY.register(
    "vector",
    "none",
    lambda **_: NullVectorPlugin(),
    NullVectorPlugin.capabilities,
)
