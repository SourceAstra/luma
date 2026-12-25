"""默认 0 模型文本处理插件（纯 Python 2-gram 中文分词 + 结构感知切块 + 概念提取）。"""

from __future__ import annotations

from search.port import (
    ChunkSpec,
    DEFAULT_REGISTRY,
    IndexDocument,
    ParsedQuery,
    PluginCapabilities,
    WeightedConcept,
)
from search.primitives import (
    build_fts_query,
    chunk_document,
    GENERIC_CONCEPTS,
    _EN_STOPWORDS,
    _ZH_STOPWORDS,
    extract_concepts,
    tokenize_for_fts,
)


class DefaultTextProcessor:
    """默认 0 模型跨学科文本预处理插件。"""

    capabilities = PluginCapabilities(
        name="default_text",
        slot="processor",
        requires_model=False,
        recommended_max_docs=10_000_000,
    )

    def chunk(self, doc: IndexDocument) -> list[ChunkSpec]:
        return chunk_document(doc.text, doc.title, pdf_page_count=doc.pdf_page_count, markdown=doc.markdown)

    def tokenize(self, text: str) -> str:
        return tokenize_for_fts(text)

    def build_query(self, query: str) -> ParsedQuery:
        return build_fts_query(query)

    def extract_concepts(self, doc: IndexDocument) -> list[WeightedConcept]:
        """三源融合跨学科概念提取：已有筛选 concepts > 标题/摘要实词 > 通用兜底。"""
        scores: dict[str, float] = {}

        def _add(c: str, w: float) -> None:
            key = (c or "").strip().lower()
            if len(key) < 2 or key in _EN_STOPWORDS or key in _ZH_STOPWORDS:
                return
            if w > scores.get(key, 0.0):
                scores[key] = w

        # 源 1：入库/筛选阶段已产出的高质量 concepts（0 额外开销）
        for c in doc.concepts:
            _add(c, 3.0)
        # 源 2：标题概念（高权重）
        for c in extract_concepts(doc.title, limit=10):
            _add(c, 2.5)
        # 源 3：摘要 / 正文首段兜底
        body_probe = doc.summary or doc.text[:600]
        for c in extract_concepts(body_probe, limit=12):
            _add(c, 1.2)

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
        return [WeightedConcept(concept=k, weight=v) for k, v in ranked]


DEFAULT_REGISTRY.register(
    "processor",
    "default_text",
    lambda **_: DefaultTextProcessor(),
    DefaultTextProcessor.capabilities,
)
