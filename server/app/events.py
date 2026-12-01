"""Fan-out of server-sent events: one asyncio queue per connected client."""

from __future__ import annotations

import asyncio
import json
from typing import Any


class Broker:
    def __init__(self, max_backlog: int = 1000) -> None:
        self._clients: set[asyncio.Queue[str]] = set()
        self._max = max_backlog

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(self._max)
        self._clients.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._clients.discard(q)

    def publish(self, event: str, data: Any) -> None:
        """Must run on the event loop thread. A client too slow to drain its backlog is dropped and reconnects."""
        message = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        for q in list(self._clients):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                self._clients.discard(q)
