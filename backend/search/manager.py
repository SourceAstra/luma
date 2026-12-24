"""检索引擎插件管理器（配置持久化、外部插件自动发现、健康预检、原子热切换与规模预警）。"""

from __future__ import annotations

import copy
import importlib.metadata
import importlib.util
import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import search.plugins  # noqa: F401  # 确保内置 0 模型插件全部注册到 DEFAULT_REGISTRY
from search.pipeline import SearchRuntime, get_search_runtime
from search.plugins.lexical.sqlite_catalog import SqliteCatalogStore
from search.port import DEFAULT_REGISTRY, PluginCapabilities, SearchPluginRegistry

SETTINGS_KEY = "search_plugins"
ENTRY_POINT_GROUP = "luma.search_plugins"

DEFAULT_PLUGIN_CONFIG: dict[str, Any] = {
    "processor": {"name": "default_text", "config": {}},
    "lexical": {"name": "sqlite_fts5", "config": {}},
    "vector": {"name": "none", "config": {}},
    "rankers": [
        {"name": "bm25_business", "config": {"max_chunks_per_work": 2}},
        {"name": "mmr_diversity", "config": {}},
    ],
    "relation": {"name": "sqlite_idf_graph", "config": {}},
}


class PluginConfigError(ValueError):
    """插件配置无效或预检失败（触发自动回滚，不影响在线检索）。"""


from core.primitives import now_iso as _now


def _cap_to_dict(cap: PluginCapabilities) -> dict[str, Any]:
    return {
        "name": cap.name,
        "slot": cap.slot,
        "requires_model": cap.requires_model,
        "recommended_max_docs": cap.recommended_max_docs,
        "supports_acl": cap.supports_acl,
        "supports_multi_tenant": cap.supports_multi_tenant,
        "version": cap.version,
        "description": cap.description,
        "source": cap.source,
    }


def _normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_PLUGIN_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    for slot in ("processor", "lexical", "vector", "relation"):
        val = raw.get(slot)
        if isinstance(val, str) and val.strip():
            cfg[slot] = {"name": val.strip(), "config": {}}
        elif isinstance(val, dict):
            name = str(val.get("name") or cfg[slot]["name"]).strip()
            sub_cfg = val.get("config") if isinstance(val.get("config"), dict) else {}
            cfg[slot] = {"name": name, "config": dict(sub_cfg)}

    raw_rankers = raw.get("rankers")
    if isinstance(raw_rankers, list):
        parsed: list[dict[str, Any]] = []
        for item in raw_rankers:
            if isinstance(item, str) and item.strip():
                parsed.append({"name": item.strip(), "config": {}})
            elif isinstance(item, dict) and str(item.get("name") or "").strip():
                sub_cfg = item.get("config") if isinstance(item.get("config"), dict) else {}
                parsed.append({"name": str(item["name"]).strip(), "config": dict(sub_cfg)})
        cfg["rankers"] = parsed
    return cfg


class SearchPluginManager:
    """统一管理 5 大检索插件槽的发现、配置持久化、预检热切换与重建。"""

    def __init__(
        self,
        workspace: Any,
        *,
        registry: SearchPluginRegistry = DEFAULT_REGISTRY,
    ) -> None:
        self.workspace = workspace
        self.registry = registry
        self._lock = threading.RLock()
        self._loaded_local_files: dict[str, int] = {}
        self._discovery_errors: dict[str, dict[str, str]] = {}
        self._entry_points_loaded = False
        self._active_config: dict[str, Any] | None = None
        self._fallback_error = ""

    def _ensure_settings_table(self, db: sqlite3.Connection) -> None:
        from core.schema import ensure_shared_schema
        ensure_shared_schema(db)

    def load_config(self) -> dict[str, Any]:
        """从 runtime.sqlite 的 workspace_settings 读取当前插件配置（自动随 backup 备份）。"""
        try:
            with self.workspace.connection() as db:
                has_tbl = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_settings'"
                ).fetchone()
                if not has_tbl:
                    return copy.deepcopy(DEFAULT_PLUGIN_CONFIG)
                row = db.execute(
                    "SELECT value FROM workspace_settings WHERE key=?", (SETTINGS_KEY,)
                ).fetchone()
                if not row:
                    return copy.deepcopy(DEFAULT_PLUGIN_CONFIG)
                return _normalize_config(json.loads(str(row["value"])))
        except Exception:
            return copy.deepcopy(DEFAULT_PLUGIN_CONFIG)

    def save_config(self, config: dict[str, Any]) -> dict[str, Any]:
        clean = _normalize_config(config)
        with self.workspace.connection(write=True) as db:
            self._ensure_settings_table(db)
            db.execute(
                """INSERT INTO workspace_settings(key, value, revision_id, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       value=excluded.value,
                       revision_id=excluded.revision_id,
                       updated_at=excluded.updated_at""",
                (
                    SETTINGS_KEY,
                    json.dumps(clean, ensure_ascii=False),
                    uuid.uuid4().hex,
                    _now(),
                ),
            )
        return clean

    def discover_plugins(self, *, force_rescan: bool = False) -> dict[str, Any]:
        """自动发现外部插件：Python entry_points + <data_dir>/plugins/search/*.py。"""
        with self._lock:
            discovered_ep = 0
            discovered_local = 0
            if force_rescan:
                self._discovery_errors.clear()

            # 1. 标准 Python entry_points（如 pip install luma-plugin-qdrant）
            if not self._entry_points_loaded or force_rescan:
                for k in [k for k in self._discovery_errors if k.startswith("entry_point:")]:
                    self._discovery_errors.pop(k, None)
                try:
                    eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
                except Exception:
                    eps = ()
                for ep in eps:
                    src_key = f"entry_point:{ep.name}"
                    try:
                        fn = ep.load()
                        if callable(fn):
                            fn(self.registry)
                            discovered_ep += 1
                        self._discovery_errors.pop(src_key, None)
                    except Exception as exc:
                        self._discovery_errors[src_key] = {
                            "source": src_key,
                            "error": str(exc),
                        }
                self._entry_points_loaded = True

            # 2. 本地目录热加载：<workspace.root>/plugins/search/*.py
            local_dir = Path(self.workspace.root) / "plugins" / "search"
            seen_sources: set[str] = set()
            if local_dir.is_dir():
                for py_file in sorted(local_dir.glob("*.py")):
                    if py_file.name.startswith("_"):
                        continue
                    src_key = f"local_file:{py_file.name}"
                    seen_sources.add(src_key)
                    key = str(py_file.resolve())
                    try:
                        mtime_ns = py_file.stat().st_mtime_ns
                    except OSError:
                        continue
                    if not force_rescan and self._loaded_local_files.get(key) == mtime_ns:
                        continue
                    self._loaded_local_files[key] = mtime_ns
                    try:
                        mod_name = f"luma_ext_search_{py_file.stem}_{abs(hash(key)) & 0xFFFF:x}"
                        spec = importlib.util.spec_from_file_location(mod_name, py_file)
                        if spec is None or spec.loader is None:
                            continue
                        mod = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(mod)
                        register_fn = getattr(mod, "register", None)
                        if callable(register_fn):
                            register_fn(self.registry)
                        self._discovery_errors.pop(src_key, None)
                        discovered_local += 1
                    except Exception as exc:
                        self._discovery_errors[src_key] = {
                            "source": src_key,
                            "error": str(exc),
                        }
            for k in [k for k in self._discovery_errors if k.startswith("local_file:") and k not in seen_sources]:
                self._discovery_errors.pop(k, None)

            return {
                "entry_points_loaded": discovered_ep,
                "local_files_loaded": discovered_local,
                "errors": list(self._discovery_errors.values()),
            }

    def _build_runtime(self, config: dict[str, Any]) -> SearchRuntime:
        cfg = _normalize_config(config)
        # 校验所有槽位插件均已注册
        for slot in ("processor", "lexical", "vector", "relation"):
            name = cfg[slot]["name"]
            if not self.registry.has(slot, name):
                raise PluginConfigError(f"槽位 {slot} 未注册插件：{name}")
        for r in cfg["rankers"]:
            if not self.registry.has("ranker", r["name"]):
                raise PluginConfigError(f"槽位 ranker 未注册插件：{r['name']}")

        db_path = Path(self.workspace.root) / "search_index.db"
        catalog = SqliteCatalogStore(db_path)
        catalog.open()

        processor = self.registry.create(
            "processor", cfg["processor"]["name"], **cfg["processor"]["config"]
        )
        lexical = self.registry.create(
            "lexical", cfg["lexical"]["name"], catalog=catalog, **cfg["lexical"]["config"]
        )
        vector = self.registry.create(
            "vector", cfg["vector"]["name"], catalog=catalog, **cfg["vector"]["config"]
        )
        if not all(callable(getattr(vector, method, None)) for method in ("upsert_doc", "delete_doc", "search_docs", "search_chunks")):
            raise PluginConfigError("向量插件未实现文档写入与双路检索契约")
        rankers = [
            self.registry.create("ranker", r["name"], **r["config"])
            for r in cfg["rankers"]
        ]
        relation = self.registry.create(
            "relation", cfg["relation"]["name"], catalog=catalog, **cfg["relation"]["config"]
        )

        # Preflight 健康检查：任一插件自检失败立即抛错，阻断切换、保护在线检索
        for slot_label, plugin in (
            ("processor", processor),
            ("lexical", lexical),
            ("vector", vector),
            ("relation", relation),
            *(("ranker", rk) for rk in rankers),
        ):
            hc = getattr(plugin, "health_check", None)
            if callable(hc):
                res = hc()
                if res is False or (isinstance(res, dict) and res.get("ok") is False):
                    detail = res.get("error") if isinstance(res, dict) else "health_check returned False"
                    raise PluginConfigError(
                        f"插件预检失败（{slot_label}/{plugin.capabilities.name}）：{detail}"
                    )

        # 轻量冒烟验证
        processor.build_query("health_check")

        return SearchRuntime(
            workspace=self.workspace,
            catalog=catalog,
            processor=processor,
            lexical=lexical,
            vector=vector,
            rankers=rankers,
            relation=relation,
            index_config={k: cfg[k] for k in ("processor", "lexical", "vector", "relation")},
        )

    def ensure_runtime(self) -> SearchRuntime:
        """按持久化配置初始化并返回 SearchRuntime（若配置失效则安全降级回默认 0 模型插件）。"""
        with self._lock:
            self.discover_plugins()
            cfg = self.load_config()
            self._fallback_error = ""
            try:
                rt = self._build_runtime(cfg)
            except Exception as exc:
                rt = self._build_runtime(DEFAULT_PLUGIN_CONFIG)
                cfg = DEFAULT_PLUGIN_CONFIG
                self._fallback_error = type(exc).__name__
            self._active_config = copy.deepcopy(cfg)
            setattr(self.workspace, "_search_runtime", rt)
            return rt

    def apply_config(
        self,
        new_config: dict[str, Any],
        *,
        app_state: Any = None,
    ) -> dict[str, Any]:
        """校验、预检并原子热切换插件配置；失败自动回滚不中断检索服务。"""
        with self._lock:
            self.discover_plugins()
            prev_cfg = self._active_config or self.load_config()
            merged = copy.deepcopy(prev_cfg)
            for key in ("processor", "lexical", "vector", "rankers", "relation"):
                if key in new_config:
                    merged[key] = new_config[key]
            normalized = _normalize_config(merged)

            # 构建并预检候选运行时（若失败直接抛 PluginConfigError，不改动旧实例与落盘配置）
            new_runtime = self._build_runtime(normalized)

            # 原子持久化并替换运行时引用
            saved = self.save_config(normalized)
            self._active_config = copy.deepcopy(saved)
            self._fallback_error = ""
            setattr(self.workspace, "_search_runtime", new_runtime)
            if app_state is not None:
                app_state.search = new_runtime

            requires_reindex = any(
                saved[slot] != prev_cfg[slot]
                for slot in ("processor", "lexical", "vector", "relation")
            )
            return {
                "active": saved,
                "requires_reindex": requires_reindex,
                "status": self.status(),
            }

    def reindex(self, *, full_rebuild: bool = False) -> dict[str, Any]:
        """强制重建也按批更新，避免先删除正在服务的 SQLite 文件。"""
        t0 = time.perf_counter()
        with self._lock:
            rt = get_search_runtime(self.workspace)
            summary = rt.coordinator.ensure_indexed(sync_relations=True, force=full_rebuild)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            return {
                "full_rebuild": full_rebuild,
                "elapsed_ms": elapsed_ms,
                **summary,
            }

    def status(self) -> dict[str, Any]:
        """返回全部 5 槽位注册插件、能力画像、当前激活配置、索引统计与规模升级建议。"""
        self.discover_plugins()
        configured_cfg = self.load_config()
        active_cfg = copy.deepcopy(self._active_config or DEFAULT_PLUGIN_CONFIG)
        rt = get_search_runtime(self.workspace)
        maint = rt.coordinator.maintenance("estimate")
        doc_count = int(maint.get("docs") or maint.get("doc_count") or 0)

        slots: dict[str, list[dict[str, Any]]] = {}
        for slot in ("processor", "lexical", "vector", "ranker", "relation"):
            slots[slot] = [_cap_to_dict(c) for c in self.registry.list_plugins(slot)]

        lex_cap = rt.lexical.capabilities
        scale_advisory: str | None = None
        if doc_count >= int(lex_cap.recommended_max_docs * 0.8):
            scale_advisory = (
                f"当前文档量（{doc_count}）已接近 {lex_cap.name} 推荐上限（{lex_cap.recommended_max_docs}），"
                "建议切换至外置词法/向量检索引擎插件以保持毫秒级延迟。"
            )

        return {
            "active": active_cfg,
            "configured": configured_cfg,
            "fallback_error": self._fallback_error,
            "slots": slots,
            "index": {
                "db_path": str(rt.catalog.db_path.name),
                "doc_count": doc_count,
                "chunk_count": int(maint.get("chunks") or maint.get("chunk_count") or 0),
                "relation_count": int(maint.get("relations") or 0),
                "size_bytes": int(maint.get("bytes") or maint.get("size_bytes") or 0),
                "backfill_status": str(maint.get("backfill_status") or "ready"),
                "pending_relations": int(maint.get("pending_relations") or 0),
            },
            "scale_advisory": scale_advisory,
            "discovery_errors": list(self._discovery_errors.values()),
        }


def get_plugin_manager(workspace: Any) -> SearchPluginManager:
    mgr = getattr(workspace, "_search_plugin_manager", None)
    if mgr is None:
        mgr = SearchPluginManager(workspace)
        setattr(workspace, "_search_plugin_manager", mgr)
    return mgr
