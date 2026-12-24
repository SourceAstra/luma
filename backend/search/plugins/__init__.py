"""内置 0 模型检索与关联插件集合（导入即自动注册到 DEFAULT_REGISTRY）。"""

from search.plugins.lexical import SqliteCatalogStore, SqliteFts5LexicalPlugin
from search.plugins.processor import DefaultTextProcessor
from search.plugins.ranker import Bm25BusinessRanker, MmrDiversityRanker
from search.plugins.relation import MAX_RELATED_RESULTS, SqliteIdfRelationPlugin
from search.plugins.vector import NullVectorPlugin

__all__ = [
    "Bm25BusinessRanker",
    "DefaultTextProcessor",
    "MAX_RELATED_RESULTS",
    "MmrDiversityRanker",
    "NullVectorPlugin",
    "SqliteCatalogStore",
    "SqliteFts5LexicalPlugin",
    "SqliteIdfRelationPlugin",
]
