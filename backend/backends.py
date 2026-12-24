"""寻知 · Luma 版本契约、插件化引擎注册表与平滑升级工具。

设计原则（方案 A 单机 + 方案 B 多机联邦统一一套代码，平滑升级零破坏）：
1. 通过 LUMA_ROLE=standalone|gateway|node 切换启动形态，无需维护两套系统；
2. 词法/向量/OCR 后端均通过插件工厂与环境变量解耦，未来替换引擎不改上层代码与权限；
3. 升级前可通过 online sqlite3.backup() 无锁热备份全部数据库。
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
from typing import Any

from search.plugins.lexical.sqlite_fts5 import SqliteFts5LexicalPlugin
from search.plugins.relation.sqlite_idf_graph import SqliteIdfRelationPlugin
from search.plugins.vector.null import NullVectorPlugin

APP_VERSION = "0.1.0"
META_SCHEMA_VERSION = 3
SPACE_SCHEMA_VERSION = 3

VALID_ROLES = ("standalone", "gateway", "node")


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """通过环境变量驱动的运行时、集群角色与可插拔后端配置。"""

    role: str = "standalone"  # standalone | gateway | node
    node_secret: str = ""
    federation_timeout_sec: float = 3.0
    lexical_backend: str = "sqlite_fts5"
    vector_backend: str = "none"
    ocr_backend: str = "local"  # local | http_ocr
    ocr_url: str = ""
    ocr_timeout_sec: float = 15.0
    ingest_workers: int = 4
    lazy_pdf_render: bool = True
    page_cache_mb: int = 2048
    sqlite_cache_kb: int = 65536
    sqlite_mmap_bytes: int = 268435456
    sqlite_busy_timeout_ms: int = 30000

    @classmethod
    def from_env(cls) -> RuntimeSettings:
        def _int(name: str, default: int, lo: int, hi: int) -> int:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                return max(lo, min(hi, int(raw)))
            except ValueError:
                return default

        def _float(name: str, default: float, lo: float, hi: float) -> float:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return default
            try:
                return max(lo, min(hi, float(raw)))
            except ValueError:
                return default

        def _bool(name: str, default: bool) -> bool:
            raw = os.environ.get(name, "").strip().lower()
            if not raw:
                return default
            return raw in {"1", "true", "yes", "on"}

        role = (os.environ.get("LUMA_ROLE", "standalone").strip().lower() or "standalone")
        if role not in VALID_ROLES:
            role = "standalone"

        return cls(
            role=role,
            node_secret=os.environ.get("LUMA_NODE_SECRET", "").strip(),
            federation_timeout_sec=_float("LUMA_FEDERATION_TIMEOUT_SEC", 3.0, 0.5, 30.0),
            lexical_backend=(os.environ.get("LUMA_LEXICAL_BACKEND", "sqlite_fts5").strip().lower() or "sqlite_fts5"),
            vector_backend=(os.environ.get("LUMA_VECTOR_BACKEND", "none").strip().lower() or "none"),
            ocr_backend=(os.environ.get("LUMA_OCR_BACKEND", "local").strip().lower() or "local"),
            ocr_url=os.environ.get("LUMA_OCR_URL", "").strip(),
            ocr_timeout_sec=_float("LUMA_OCR_TIMEOUT_SEC", 15.0, 2.0, 120.0),
            ingest_workers=_int("LUMA_INGEST_WORKERS", 4, 1, 16),
            lazy_pdf_render=_bool("LUMA_LAZY_PDF_RENDER", True),
            page_cache_mb=_int("LUMA_PAGE_CACHE_MB", 2048, 64, 102400),
            sqlite_cache_kb=_int("LUMA_SQLITE_CACHE_KB", 65536, 4096, 1048576),
            sqlite_mmap_bytes=_int("LUMA_SQLITE_MMAP_BYTES", 268435456, 0, 4294967296),
            sqlite_busy_timeout_ms=_int("LUMA_SQLITE_BUSY_TIMEOUT_MS", 30000, 3000, 120000),
        )

    def public_summary(self) -> dict[str, Any]:
        return {
            "app_version": APP_VERSION,
            "meta_schema_version": META_SCHEMA_VERSION,
            "space_schema_version": SPACE_SCHEMA_VERSION,
            "role": self.role,
            "federation_timeout_sec": self.federation_timeout_sec,
            "lexical_backend": self.lexical_backend,
            "vector_backend": self.vector_backend,
            "ocr_backend": self.ocr_backend,
            "has_ocr_url": bool(self.ocr_url),
            "ingest_workers": self.ingest_workers,
            "lazy_pdf_render": self.lazy_pdf_render,
            "page_cache_mb": self.page_cache_mb,
        }


def apply_sqlite_pragmas(conn: sqlite3.Connection, settings: RuntimeSettings) -> None:
    """高并发读 + 安全持久化 PRAGMA 调优（适配 100+ 并发用户与 5W+ 文档库）。"""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={int(settings.sqlite_busy_timeout_ms)}")
    conn.execute(f"PRAGMA cache_size=-{int(settings.sqlite_cache_kb)}")
    conn.execute("PRAGMA temp_store=MEMORY")
    if settings.sqlite_mmap_bytes > 0:
        try:
            conn.execute(f"PRAGMA mmap_size={int(settings.sqlite_mmap_bytes)}")
        except sqlite3.Error:
            pass


def build_lexical_plugin(catalog: Any, settings: RuntimeSettings) -> Any:
    """词法检索引擎工厂：当前内置 sqlite_fts5，预留外部检索引擎平滑接入点。"""
    if settings.lexical_backend == "sqlite_fts5":
        return SqliteFts5LexicalPlugin(catalog)
    raise ValueError(f"未注册的词法检索后端: {settings.lexical_backend}（支持: sqlite_fts5）")


def build_vector_plugin(catalog: Any, settings: RuntimeSettings) -> Any:
    """向量检索引擎工厂：当前默认 none，后续可无缝挂载 Qdrant/Milvus 插件。"""
    if settings.vector_backend in {"none", "null", ""}:
        return NullVectorPlugin()
    raise ValueError(f"未注册的向量检索后端: {settings.vector_backend}（支持: none）")


def build_relation_plugin(catalog: Any, settings: RuntimeSettings) -> Any:
    """文档关联图谱计算插件工厂。"""
    return SqliteIdfRelationPlugin(catalog)


def backup_sqlite_file(src_path: Path, dst_path: Path) -> int:
    """使用 SQLite 在线热备份 API（无需停服、兼容 WAL 模式），返回备份字节数。"""
    if not src_path.exists():
        return 0
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(src_path), timeout=30.0)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst, pages=256)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return dst_path.stat().st_size if dst_path.exists() else 0
