"""Fan-out of server-sent events: one asyncio queue per connected client."""

from __future__ import annotations

import asyncio
import json
from typing import Any


class Broker:
    def __init__(self, max_backlog: int = 1000) -> None:
        self._clients: set[asyncio.Queue[str | None]] = set()
        self._max = max_backlog
        self._closed = False

    def subscribe(self) -> asyncio.Queue[str | None]:
        q: asyncio.Queue[str | None] = asyncio.Queue(self._max)
        if self._closed:
            q.put_nowait(None)
        else:
            self._clients.add(q)
        return q

    def close(self) -> None:
        """App shutdown: every open stream receives None and ends, so nothing waits on a live connection."""
        self._closed = True
        for q in list(self._clients):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._clients.clear()

    def unsubscribe(self, q: asyncio.Queue[str | None]) -> None:
        self._clients.discard(q)

    def publish(self, event: str, data: Any) -> None:
        """Must run on the event loop thread. A client too slow to drain its backlog is dropped and reconnects."""
        message = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        for q in list(self._clients):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                self._clients.discard(q)
