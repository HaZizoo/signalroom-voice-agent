"""Dashboard WebSocket connection manager and broadcast hub."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket

from app.models import DashboardEvent, DashboardEventType
from app.repositories.base import jsonable

logger = logging.getLogger(__name__)


@dataclass
class _DashboardClient:
    websocket: WebSocket
    queue: asyncio.Queue[str]
    task: asyncio.Task[Any] | None = None
    closed: bool = False


class ConnectionManager:
    """One bounded outbound queue and sender task per dashboard client."""

    def __init__(self, *, max_queue: int = 256) -> None:
        self._clients: dict[WebSocket, _DashboardClient] = {}
        self._lock = asyncio.Lock()
        self._max_queue = max_queue

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @staticmethod
    def _encode(event_type: str, data: Any) -> str:
        event = DashboardEvent(type=event_type, data=jsonable(data))  # type: ignore[arg-type]
        return event.model_dump_json()

    async def connect(self, websocket: WebSocket) -> None:
        client = _DashboardClient(websocket=websocket, queue=asyncio.Queue(maxsize=self._max_queue))
        async with self._lock:
            self._clients[websocket] = client
        client.task = asyncio.create_task(self._sender(client), name="dashboard-sender")

    async def send_event(self, websocket: WebSocket, event_type: DashboardEventType, data: Any) -> None:
        client = self._clients.get(websocket)
        if client is None:
            return
        self._enqueue(client, self._encode(event_type, data))

    async def broadcast(self, event_type: DashboardEventType, data: Any) -> None:
        if not self._clients:
            return
        payload = self._encode(event_type, data)
        for client in list(self._clients.values()):
            self._enqueue(client, payload)

    def _enqueue(self, client: _DashboardClient, payload: str) -> None:
        if client.closed:
            return
        try:
            client.queue.put_nowait(payload)
        except asyncio.QueueFull:
            logger.warning("Dropping slow dashboard client")
            self._remove_client(client)
            asyncio.create_task(self._safe_close(client.websocket, 1013))

    def _remove_client(self, client: _DashboardClient) -> None:
        if self._clients.get(client.websocket) is client:
            self._clients.pop(client.websocket, None)
        if client.closed:
            return
        client.closed = True
        task = client.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    @staticmethod
    async def _safe_close(websocket: WebSocket, code: int) -> None:
        try:
            await websocket.close(code=code)
        except Exception:
            pass

    async def _sender(self, client: _DashboardClient) -> None:
        try:
            while not client.closed:
                payload = await client.queue.get()
                if client.closed:
                    break
                await client.websocket.send_text(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("Dashboard client send failed: %s", type(exc).__name__)
        finally:
            client.closed = True
            if self._clients.get(client.websocket) is client:
                self._clients.pop(client.websocket, None)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            client = self._clients.pop(websocket, None)
        if client is None:
            return
        client.closed = True
        task = client.task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def close_all(self) -> None:
        for websocket in list(self._clients):
            await self.disconnect(websocket)
