"""极简线程安全进程内事件总线：单订阅者异常隔离，不阻断主事务提交。"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Callable
from typing import Any

LOGGER = logging.getLogger("luma.events")

EventHandler = Callable[[dict[str, Any]], Any]


class EventBus:
    """进程内同步发布-订阅总线，用于统一收口跨模块联动回调。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: dict[str, list[EventHandler]] = defaultdict(list)

    def subscribe(self, topic: str, handler: EventHandler) -> Callable[[], None]:
        """订阅指定主题，返回可幂等调用的取消订阅函数。"""
        with self._lock:
            self._subscribers[topic].append(handler)

        def unsubscribe() -> None:
            with self._lock:
                handlers = self._subscribers.get(topic)
                if handlers and handler in handlers:
                    handlers.remove(handler)

        return unsubscribe

    def emit(self, topic: str, payload: dict[str, Any] | None = None) -> list[Exception]:
        """向指定主题广播事件；单个订阅者异常会被隔离记录，不影响其余订阅者。"""
        with self._lock:
            handlers = list(self._subscribers.get(topic, ()))
        data = dict(payload) if payload is not None else {}
        errors: list[Exception] = []
        for handler in handlers:
            try:
                handler(data)
            except Exception as exc:
                LOGGER.exception("事件总线处理失败 topic=%s handler=%r", topic, handler)
                errors.append(exc)
        return errors

    def subscriber_count(self, topic: str) -> int:
        with self._lock:
            return len(self._subscribers.get(topic, ()))
