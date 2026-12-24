"""统一扩展目录热加载原语：mtime_ns 增量检测 + 按 source 去重错误隔离。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ExtensionError:
    source: str
    error: str

    def to_dict(self) -> dict[str, str]:
        return {"source": self.source, "error": self.error}


class HotDirectoryLoader(Generic[T]):
    """按 glob 模式扫描多个目录，自动追踪 mtime_ns 变更、清理已删文件并隔离解析错误。"""

    def __init__(
        self,
        *,
        pattern: str,
        parser: Callable[[Path], T],
        source_key: Callable[[Path], str] | None = None,
    ) -> None:
        self._pattern = pattern
        self._parser = parser
        self._source_key = source_key or (lambda path: f"local_file:{path.name}")
        self._lock = threading.RLock()
        self._mtimes: dict[str, int] = {}
        self._items: dict[str, T] = {}
        self._errors: dict[str, ExtensionError] = {}

    def scan(self, directories: list[Path], *, force: bool = False) -> dict[str, T]:
        with self._lock:
            if force:
                self._mtimes.clear()
                self._items.clear()
                self._errors.clear()

            seen_keys: set[str] = set()
            seen_sources: set[str] = set()

            for directory in directories:
                if not directory.is_dir():
                    continue
                for candidate in sorted(directory.glob(self._pattern)):
                    if not candidate.is_file() or candidate.name.startswith("_"):
                        continue
                    resolved = str(candidate.resolve())
                    src_key = self._source_key(candidate)
                    seen_keys.add(resolved)
                    seen_sources.add(src_key)
                    try:
                        mtime_ns = candidate.stat().st_mtime_ns
                    except OSError:
                        continue
                    if not force and self._mtimes.get(resolved) == mtime_ns:
                        continue
                    self._mtimes[resolved] = mtime_ns
                    try:
                        parsed = self._parser(candidate)
                        self._items[resolved] = parsed
                        self._errors.pop(src_key, None)
                    except Exception as exc:
                        self._items.pop(resolved, None)
                        self._errors[src_key] = ExtensionError(source=src_key, error=str(exc))

            for stale in [k for k in self._mtimes if k not in seen_keys]:
                self._mtimes.pop(stale, None)
                self._items.pop(stale, None)
            for stale_src in [k for k in self._errors if k not in seen_sources]:
                self._errors.pop(stale_src, None)

            return dict(self._items)

    def errors(self) -> list[dict[str, str]]:
        with self._lock:
            return [err.to_dict() for err in self._errors.values()]


class PluginRegistry(Generic[T]):
    """线程安全的通用具名注册表（命令、动作、处理器等统一扩展基座）。"""

    def __init__(self, namespace: str) -> None:
        self.namespace = namespace
        self._lock = threading.RLock()
        self._entries: dict[str, T] = {}

    def register(self, name: str, item: T, *, override: bool = False) -> None:
        key = (name or "").strip()
        if not key:
            raise ValueError(f"{self.namespace}: 注册名称不能为空")
        with self._lock:
            if not override and key in self._entries:
                raise ValueError(f"{self.namespace}: 重复注册 '{key}'")
            self._entries[key] = item

    def unregister(self, name: str) -> T | None:
        with self._lock:
            return self._entries.pop((name or "").strip(), None)

    def get(self, name: str) -> T | None:
        with self._lock:
            return self._entries.get((name or "").strip())

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._entries.keys())

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        with self._lock:
            return name.strip() in self._entries

    def items(self) -> list[tuple[str, T]]:
        with self._lock:
            return list(self._entries.items())
