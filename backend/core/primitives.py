"""全库零业务依赖的基础原语与统一异常定义。"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable, Iterator


class WorkspaceError(Exception):
    """带 HTTP 状态码与结构化错误码的统一业务异常。"""

    def __init__(
        self,
        message: str,
        status: int = 400,
        *,
        code: str = "",
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


_clock: ContextVar[Callable[[], datetime] | None] = ContextVar("workspace_clock", default=None)


def utc_now() -> datetime:
    clock = _clock.get()
    return clock() if clock else datetime.now(timezone.utc)


@contextmanager
def workspace_clock(clock: Callable[[], datetime]) -> Iterator[None]:
    token = _clock.set(clock)
    try:
        yield
    finally:
        _clock.reset(token)


def now_iso() -> str:
    return utc_now().isoformat(timespec="microseconds")


def new_id() -> str:
    return uuid.uuid4().hex


def json_dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def json_loads(raw: str | bytes | None, default: Any = None) -> Any:
    if raw is None or raw == "" or raw == b"":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def require_field(body: dict[str, Any], key: str, *, max_len: int = 0) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(f"缺少必填字段 {key}", 422)
    cleaned = value.strip()
    if max_len > 0 and len(cleaned) > max_len:
        raise WorkspaceError(f"字段 {key} 长度超过上限 {max_len}", 422)
    return cleaned
