"""插件化检索与关联微内核契约层（零数据库、零模型、零内部业务依赖）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class PluginCapabilities:
    name: str
    slot: str  # 'processor' | 'lexical' | 'vector' | 'ranker' | 'relation'
    requires_model: bool = False
    recommended_max_docs: int = 200_000
    supports_acl: bool = True
    supports_multi_tenant: bool = True
    version: str = "1.0.0"
    description: str = ""
    source: str = "builtin"  # 'builtin' | 'entry_point' | 'local_file' | 'custom'
    concurrent_reads: bool = False


@dataclass(frozen=True, slots=True)
class IndexDocument:
    doc_key: str                    # 'item:<id>' | 'page:<id>'
    work_key: str                   # source_item_id or doc_key（逻辑作品键，防原件与知识页自环）
    source_type: str                # 'item' | 'knowledge_page'
    source_id: str
    revision_id: str
    title: str
    text: str
    summary: str = ""
    text_hash: str = ""
    source_item_id: str = ""
    domains: tuple[str, ...] = ()
    disposition: str = "keep"       # 'core' | 'keep' | 'review' | 'archive' | 'merge'
    trust_tier: str = "archived_vault"
    visibility: str = "local_only"  # 'public_source' | 'local_only'
    knowledge_delta: str = ""
    concepts: tuple[str, ...] = ()
    updated_at: str = ""
    namespace: str = "default"      # 商业化预留：多租户 / 多知识库隔离
    acl_tags: tuple[str, ...] = ()  # 商业化预留：团队权限标签
    pdf_page_count: int = 0
    markdown: bool = True


@dataclass(frozen=True, slots=True)
class RetrievalFilter:
    namespace: str = "default"
    domains: tuple[str, ...] = ()
    visibility: str | None = None   # None=不限 | 'public_source'
    scope: str = "active"           # 'active' | 'core' | 'archived' | 'all'
    doc_keys: tuple[str, ...] = ()  # 工坊钉选范围限定
    exclude_work_keys: tuple[str, ...] = ()
    acl_tags: tuple[str, ...] = ()
    source_types: tuple[str, ...] = ()
    exclude_reports: bool = False


@dataclass(frozen=True, slots=True)
class ChunkSpec:
    chunk_index: int
    section_path: str
    char_start: int
    char_end: int
    passage_id: str
    chunk_hash: str
    tokens: str                     # 供词法索引消费，不落盘 chunks 表正文
    passage_end_id: str = ""
    page_start: int | None = None
    page_end: int | None = None


@dataclass(frozen=True, slots=True)
class WeightedConcept:
    concept: str
    weight: float


@dataclass(frozen=True, slots=True)
class ParsedQuery:
    raw: str
    terms: tuple[str, ...]          # 归一化去虚词后的语义词段
    fts_tokens: tuple[str, ...]     # 2-gram / 词元平铺列表（用于查 DF 与覆盖率）
    strict_expr: str                # 稀缺词优先精确表达
    relaxed_expr: str               # 放宽 OR 表达（仅用于 doc_fts 或小候选集）


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    item_id: int | str              # chunk_id 或 doc_key
    doc_key: str
    work_key: str
    score: float
    channel: str
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChunkHit:
    chunk_id: int
    doc_key: str
    work_key: str
    source_type: str
    source_id: str
    title: str
    domain: str
    trust_tier: str
    visibility: str
    section_path: str
    passage_id: str
    excerpt: str
    score: float
    updated_at: str = ""
    source_item_id: str = ""
    revision_id: str = ""
    passage_end_id: str = ""
    char_start: int = 0
    char_end: int = 0
    page_start: int | None = None
    page_end: int | None = None
    text_hash: str = ""
    evidence_text: str = ""  # 原文精确切片；excerpt 可含相邻块和补入的表头
    match_mode: str = "fts_chunk"
    start_line: int = 0
    end_line: int = 0


@dataclass(frozen=True, slots=True)
class RelatedWork:
    work_key: str
    doc_key: str
    source_type: str
    source_id: str
    title: str
    domain: str
    trust_tier: str
    visibility: str
    score: float
    relation_kind: str = "same_topic"  # 'same_topic' | 'counter_evidence' | 'cross_domain'
    shared_concepts: tuple[str, ...] = ()
    evidence_sections: tuple[str, ...] = ()
    updated_at: str = ""
    summary: str = ""
    evidence_chunks: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    hits: tuple[Any, ...]
    trace: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class DocumentProcessor(Protocol):
    capabilities: PluginCapabilities

    def chunk(self, doc: IndexDocument) -> list[ChunkSpec]: ...
    def tokenize(self, text: str) -> str: ...
    def build_query(self, query: str) -> ParsedQuery: ...
    def extract_concepts(self, doc: IndexDocument) -> list[WeightedConcept]: ...


@runtime_checkable
class LexicalIndexPlugin(Protocol):
    capabilities: PluginCapabilities

    def upsert_doc(
        self,
        doc: IndexDocument,
        chunks: list[ChunkSpec],
        *,
        title_tokens: str,
        headings_tokens: str,
        summary_tokens: str,
        concepts_tokens: str,
    ) -> list[int]: ...
    def delete_doc(self, doc_key: str) -> None: ...
    def search_docs(
        self, pq: ParsedQuery, flt: RetrievalFilter, *, limit: int = 100
    ) -> list[ScoredCandidate]: ...
    def search_chunks(
        self,
        pq: ParsedQuery,
        flt: RetrievalFilter,
        *,
        limit: int = 120,
        candidate_doc_keys: tuple[str, ...] = (),
    ) -> list[ScoredCandidate]: ...
    def maintenance(self, action: str) -> dict[str, Any]: ...


@runtime_checkable
class VectorIndexPlugin(Protocol):
    capabilities: PluginCapabilities

    def upsert_doc(
        self,
        doc: IndexDocument,
        chunks: list[ChunkSpec],
        chunk_ids: list[int],
    ) -> None: ...
    def delete_doc(self, doc_key: str, work_key: str) -> None: ...
    def search_docs(
        self, pq: ParsedQuery, flt: RetrievalFilter, *, limit: int = 100
    ) -> list[ScoredCandidate]: ...
    def search_chunks(
        self,
        pq: ParsedQuery,
        flt: RetrievalFilter,
        *,
        limit: int = 120,
        candidate_doc_keys: tuple[str, ...] = (),
    ) -> list[ScoredCandidate]: ...


@runtime_checkable
class RankerPlugin(Protocol):
    capabilities: PluginCapabilities

    def rank(
        self,
        pq: ParsedQuery,
        channels: dict[str, list[ScoredCandidate]],
        flt: RetrievalFilter,
        *,
        limit: int,
    ) -> list[ScoredCandidate]: ...


@runtime_checkable
class RelationEnginePlugin(Protocol):
    capabilities: PluginCapabilities

    def update_for_work(self, work_key: str, *, namespace: str = "default") -> int: ...
    def remove_work(self, work_key: str, *, namespace: str = "default") -> None: ...
    def related_works(
        self, work_key: str, flt: RetrievalFilter, *, limit: int = 8
    ) -> list[RelatedWork]: ...
    def expand_related(
        self, seed_work_keys: tuple[str, ...], flt: RetrievalFilter, *, limit: int = 8
    ) -> list[RelatedWork]: ...


class SearchPluginRegistry:
    """五大正交插件槽声明式注册表，支持运行时热替换与能力查询。"""

    def __init__(self) -> None:
        self._factories: dict[tuple[str, str], Callable[..., Any]] = {}
        self._caps: dict[tuple[str, str], PluginCapabilities] = {}

    def register(
        self,
        slot: str,
        name: str,
        factory: Callable[..., Any],
        capabilities: PluginCapabilities | None = None,
    ) -> None:
        key = (slot.strip().lower(), name.strip().lower())
        self._factories[key] = factory
        if capabilities is not None:
            self._caps[key] = capabilities

    def create(self, slot: str, name: str, **kwargs: Any) -> Any:
        key = (slot.strip().lower(), name.strip().lower())
        factory = self._factories.get(key)
        if factory is None:
            raise KeyError(f"未注册检索插件：{slot}/{name}")
        return factory(**kwargs)

    def has(self, slot: str, name: str) -> bool:
        return (slot.strip().lower(), name.strip().lower()) in self._factories

    def get_capabilities(self, slot: str, name: str) -> PluginCapabilities | None:
        return self._caps.get((slot.strip().lower(), name.strip().lower()))

    def list_plugins(self, slot: str | None = None) -> list[PluginCapabilities]:
        if slot is None:
            return list(self._caps.values())
        s = slot.strip().lower()
        return [cap for (k_slot, _), cap in self._caps.items() if k_slot == s]


DEFAULT_REGISTRY = SearchPluginRegistry()
