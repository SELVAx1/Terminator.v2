"""Per-run async pub/sub event bus powering SSE streaming."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator


class RunEventBus:
    """Broadcasts live run events to any connected SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    async def publish(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        message = {"type": event_type, "run_id": run_id, "data": payload}
        for queue in list(self._subscribers.get(run_id, ())):
            await queue.put(message)

    @asynccontextmanager
    async def subscription(self, run_id: str) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """Register a subscriber queue immediately so events during replay cannot be lost."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers[run_id].add(queue)
        try:
            yield queue
        finally:
            subs = self._subscribers.get(run_id)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subscribers.pop(run_id, None)

    async def subscribe(self, run_id: str) -> AsyncIterator[dict[str, Any]]:
        async with self.subscription(run_id) as queue:
            while True:
                yield await queue.get()
