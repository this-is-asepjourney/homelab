import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, Optional, Set

logger = logging.getLogger("aaron.realtime")


class RealtimeHub:
    """Lightweight asyncio Server-Sent Events (SSE) pub/sub broadcaster."""

    def __init__(self) -> None:
        self._subscribers: Set[asyncio.Queue] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def client_count(self) -> int:
        return len(self._subscribers)

    async def publish(self, event_name: str, data: Dict[str, Any]) -> None:
        if not self._subscribers:
            return
        payload = {
            "event": event_name,
            "data": data,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        dead = []
        for q in list(self._subscribers):
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def publish_threadsafe(self, event_name: str, data: Dict[str, Any]) -> None:
        """Safe to call from background threads (e.g., Paho MQTT thread)."""
        if self._loop is None or not self._subscribers:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.publish(event_name, data), self._loop)
        except Exception as exc:
            logger.debug("SSE threadsafe publish skipped: %s", exc)

    async def subscribe(self) -> AsyncGenerator[str, None]:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'status': 'connected', 'clients': len(self._subscribers)})}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield f": heartbeat {datetime.now(timezone.utc).isoformat()}\n\n"
        finally:
            self._subscribers.discard(q)


realtime_hub = RealtimeHub()
