"""进程内事件总线，用于系统间广播（不代替数据库持久化）。"""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable

from core.utils import now_iso

_logger = logging.getLogger("elysia.event_bus")


@dataclass
class Event:
    topic: str
    payload: dict[str, Any]
    created_at: str = field(default_factory=now_iso)
    delivery_ok: bool = True


class EventBus:
    def __init__(self, history_limit: int = 200) -> None:
        self._handlers: dict[str, list[Callable[[Event], None]]] = defaultdict(list)
        self._history: list[Event] = []
        self.history_limit = history_limit
        self._lock = threading.Lock()

    def subscribe(self, topic: str, handler: Callable[[Event], None]) -> None:
        self._handlers[topic].append(handler)

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> Event:
        event = Event(topic=topic, payload=payload or {})
        with self._lock:
            self._history.append(event)
            if len(self._history) > self.history_limit:
                self._history = self._history[-self.history_limit:]
        for handler in list(self._handlers.get(topic, [])):
            try:
                handler(event)
            except Exception:
                event.delivery_ok = False
                # 事件总线不因单个订阅者失败而中断主体流程；但失败必须留下日志。
                _logger.exception("事件订阅者处理失败：%s", topic)
        return event

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        return [
            {"topic": event.topic, "payload": event.payload, "created_at": event.created_at}
            for event in self._history[-limit:]
        ]
