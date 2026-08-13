# -*- coding: utf-8 -*-
"""
Шина событий для WebSocket-клиентов.

У каждого подключения своя очередь, поэтому несколько вкладок браузера
не «воруют» события друг у друга (в старом SSE-варианте очередь была общая).
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Set

QUEUE_LIMIT = 500


class EventHub:
    def __init__(self) -> None:
        self._subscribers: Set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, event_type: str, payload: Any = None) -> None:
        """Неблокирующая рассылка. Медленный клиент теряет старые события, а не тормозит бота."""
        event: Dict[str, Any] = {"type": event_type, "data": payload}
        for queue in list(self._subscribers):
            while True:
                try:
                    queue.put_nowait(event)
                    break
                except asyncio.QueueFull:
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break


hub = EventHub()
