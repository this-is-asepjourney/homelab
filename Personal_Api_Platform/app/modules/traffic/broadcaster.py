"""Real-time Multiplexed API Traffic & Pulse Broadcaster for Homelab Central Engine.

Design goals (Lightweight & Zero-Idle-Overhead):
1. Event-driven push over a single shared WebSocket (/api/v1/traffic/ws) or SSE (/api/v1/traffic/stream).
2. Micro-coalescing (220ms dedup) & token-bucket burst cap (12 frames/sec) so high-throughput bursts
   never saturate CPU, event loop, or browser rendering.
3. Subscriber-aware shared pulse loop: runs ONLY while >=1 browser is connected (0% CPU when idle),
   pushing cached `system_pulse` snapshots over the same stream to eliminate client HTTP polling storms.
4. Non-blocking concurrent fan-out with per-socket 350ms send timeout so slow Tailscale/mobile clients
   never stall other listeners.
"""

import asyncio
from collections import deque
import json
import logging
import os
import queue
import threading
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Set
from fastapi import WebSocket

logger = logging.getLogger("homelab.traffic")


def _is_test_mode() -> bool:
    return os.getenv("TESTING", "").lower() == "true" or "PYTEST_CURRENT_TEST" in os.environ


class TrafficBroadcaster:
    """Manages real-time API traffic & system pulse streaming to UI clients via WebSocket and SSE."""

    def __init__(self, max_history: int = 100, max_events_per_sec: int = 12):
        self._websockets: Set[WebSocket] = set()
        self._history: deque = deque(maxlen=max_history)
        self._subscribers: Set[asyncio.Queue] = set()
        self._total_requests: int = 0
        self._total_latency_ms: float = 0.0
        self._coalesced_events: int = 0
        self._started_at: float = time.time()

        # Micro-coalescing & burst rate guard
        self._last_sig_ts: Dict[str, float] = {}
        self._window_sec: int = 0
        self._window_count: int = 0
        self._max_events_per_sec: int = max_events_per_sec

        # Demand-driven shared pulse task (runs ONLY when subscribers > 0)
        self._pulse_task: Optional[asyncio.Task] = None
        self._pulse_interval_sec: float = 10.0

        # Bounded single background forwarder queue for decoupled worker role (no thread-per-event)
        self._forward_queue: "queue.Queue[tuple[str, Dict[str, Any]]]" = queue.Queue(maxsize=64)
        self._forward_thread_started: bool = False
        self._forward_lock = threading.Lock()

    @property
    def has_subscribers(self) -> bool:
        return bool(self._websockets or self._subscribers)

    @property
    def total_requests(self) -> int:
        return self._total_requests

    @property
    def avg_latency_ms(self) -> float:
        if self._total_requests == 0:
            return 1.2
        return round(self._total_latency_ms / self._total_requests, 1)

    def _should_coalesce(self, sig: str, is_simulated: bool = False) -> bool:
        if is_simulated:
            return False
        now = time.monotonic()
        prev = self._last_sig_ts.get(sig, 0.0)
        if (now - prev) < 0.22:
            self._coalesced_events += 1
            return True
        self._last_sig_ts[sig] = now
        if len(self._last_sig_ts) > 128:
            cutoff = now - 5.0
            self._last_sig_ts = {k: v for k, v in self._last_sig_ts.items() if v > cutoff}

        sec_bucket = int(now)
        if sec_bucket != self._window_sec:
            self._window_sec = sec_bucket
            self._window_count = 0
        self._window_count += 1
        if self._window_count > self._max_events_per_sec:
            self._coalesced_events += 1
            return True
        return False

    def record_and_broadcast(
        self,
        method: str,
        path: str,
        status: int,
        duration_ms: float,
        client_ip: str = "127.0.0.1",
        source: Optional[str] = None,
        target: str = "core",
        sub_target: Optional[str] = None,
        tag: Optional[str] = None,
        color: Optional[str] = None,
        detail: Optional[str] = None,
        simulated: bool = False,
    ):
        """Record an API/IoT request in O(1) and push to live subscribers if any are connected."""
        if path.startswith(("/api/v1/traffic", "/ws/traffic", "/favicon.ico")):
            return

        if not source:
            source = self._classify_source(client_ip, path)
        if target == "core" and self._is_attendance_path(path):
            # Requests hitting Attendance UI/API flow through core -> attendance -> postgres
            if not sub_target:
                sub_target = "attendance"
        if not sub_target:
            sub_target = self._classify_sub_target(path, source, target)
        if not tag:
            tag = self._classify_tag(path, status)
        if not color:
            color = self._classify_color(source, target, sub_target, status)
        if not detail:
            detail = f"{method} {path} -> {status} ({duration_ms:.1f}ms) from {client_ip}"

        self._total_requests += 1
        self._total_latency_ms += duration_ms

        sig = f"{method}:{source}:{target}:{sub_target}:{tag}:{status}"
        throttled = self._should_coalesce(sig, is_simulated=simulated)

        event = {
            "id": f"tr-{int(time.time() * 1000) % 1000000}",
            "type": "api_traffic",
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": round(duration_ms, 2),
            "client_ip": client_ip,
            "source": source,
            "target": target,
            "sub_target": sub_target,
            "tag": tag,
            "color": color,
            "detail": detail,
            "total_requests": self._total_requests,
            "avg_latency_ms": self.avg_latency_ms,
            "timestamp": time.time(),
        }

        if not throttled:
            self._history.append(event)

        # Forward to central gateway only if running as external decoupled worker
        role = os.getenv("ROLE", "api").lower()
        pap_api_url = os.getenv("PAP_API_URL")
        if role == "worker" and pap_api_url and not throttled:
            self._enqueue_gateway_forward(pap_api_url, event)

        # Zero broadcast overhead if no client is watching or burst is throttled
        if throttled or not self.has_subscribers:
            return

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._broadcast_frame(event))
        except RuntimeError:
            pass

    def _enqueue_gateway_forward(self, pap_api_url: str, event: Dict[str, Any]):
        """Enqueues event to a single reusable daemon worker instead of spawning threads per packet."""
        with self._forward_lock:
            if not self._forward_thread_started:
                self._forward_thread_started = True
                t = threading.Thread(target=self._forward_worker_loop, daemon=True, name="TrafficForwarder")
                t.start()
        try:
            self._forward_queue.put_nowait((pap_api_url, event))
        except queue.Full:
            pass

    def _forward_worker_loop(self):
        import urllib.request
        while True:
            item = self._forward_queue.get()
            if item is None:
                break
            pap_api_url, event = item
            try:
                url = f"{pap_api_url.rstrip('/')}/api/v1/traffic/event"
                payload = json.dumps(event).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=1.0):
                    pass
            except Exception:
                pass

    @staticmethod
    def _is_attendance_path(path: str) -> bool:
        p = path.lower()
        return (
            p.startswith(("/eternal", "/attendance", "/api/eternal"))
            or "/nfc/attendance" in p
            or "/eternal/" in p
        )

    def _classify_source(self, client_ip: str, path: str) -> str:
        p = path.lower()
        if "192.168.25.104" in client_ip or p.startswith("/api/nfc") or "/devices" in p or "/iot" in p:
            return "esp32"
        if self._is_attendance_path(p):
            return "attendance"
        if ":3005" in client_ip or p.startswith((
            "/api/v1/projects",
            "/api/v1/servers",
            "/api/v1/containers",
            "/api/v1/deployments",
            "/api/v1/psm",
            "/psm/api",
            "/ws/servers",
        )):
            return "psm"
        if p.startswith(("/api/v1/stock", "/stock")):
            return "apps"
        if p.startswith("/metrics") or "Prometheus" in client_ip:
            return "prometheus"
        if p.startswith("/api/v1/backups"):
            return "core"
        if p.startswith("/api/v1/dns"):
            return "router"
        return "apps"

    def _classify_sub_target(self, path: str, source: str = "", target: str = "core") -> Optional[str]:
        p = path.lower()
        if p.startswith("/api/v1/stock"):
            return "mysql"
        if self._is_attendance_path(p) or source == "attendance" or target == "attendance":
            return "postgres"
        if "/nfc" in p or "/telemetry" in p or "/iot" in p:
            return "postgres"
        if p.startswith((
            "/api/v1/projects",
            "/api/v1/servers",
            "/api/v1/auth",
            "/api/v1/users",
            "/api/v1/deployments",
            "/api/v1/infra",
        )):
            return "postgres"
        if p.startswith("/api/v1/backups"):
            return "minio"
        if "/dns" in p:
            return "router"
        if "/mqtt" in p or "/devices" in p:
            return "mqtt"
        if "/metrics" in p:
            return "nodered"
        return None

    def _classify_tag(self, path: str, status: int) -> str:
        p = path.lower()
        if status >= 400:
            return "ERR_HTTP"
        if self._is_attendance_path(p):
            return "ATTENDANCE"
        if "/nfc" in p:
            return "NFC_PG"
        if "/stock" in p:
            return "STOCK_API"
        if "/projects" in p or "/deployments" in p:
            return "PSM_CORE"
        if "/devices" in p or "/iot" in p:
            return "IOT_FLEET"
        if "/backups" in p:
            return "S3_BACKUP"
        if "/metrics" in p:
            return "PROM_SCRAPE"
        if "/dns" in p:
            return "LOCAL_DNS"
        if "/infra" in p or "/central-pulse" in p:
            return "CENTRAL_HUB"
        return "API_REAL"

    def _classify_color(
        self,
        source: str,
        target: str,
        sub_target: Optional[str],
        status: int,
    ) -> str:
        if status >= 400:
            return "#ef4444"
        colors = {
            "attendance": "#10b981",  # Emerald Attendance
            "esp32": "#38bdf8",       # Sky blue IoT
            "apps": "#34d399",        # Mint Apps
            "core": "#3b82f6",        # Royal blue PAP Core
            "psm": "#a78bfa",         # Purple PSM
            "nodered": "#f43f5e",     # Rose Node-RED Dashboards
            "prometheus": "#f59e0b",  # Amber Prometheus/RAPL
            "mysql": "#fbbf24",       # Gold MySQL
            "postgres": "#60a5fa",    # Blue PostgreSQL
            "mqtt": "#06b6d4",        # Cyan Mosquitto/Telegraf
            "minio": "#22d3ee",       # Cyan MinIO S3
            "router": "#38bdf8",      # Sky Blue Ingress
        }
        if target == "attendance" or sub_target == "attendance":
            return "#10b981"
        return colors.get(source, "#3b82f6")

    async def _send_ws_safe(self, ws: WebSocket, message: str) -> Optional[WebSocket]:
        try:
            await asyncio.wait_for(ws.send_text(message), timeout=0.35)
            return None
        except Exception:
            return ws

    async def _broadcast_frame(self, frame: Dict[str, Any]):
        if not self.has_subscribers:
            return

        message = json.dumps(frame, separators=(",", ":"))

        # 1. Concurrent non-blocking WebSocket fan-out
        ws_list = list(self._websockets)
        if ws_list:
            results = await asyncio.gather(
                *(self._send_ws_safe(ws, message) for ws in ws_list),
                return_exceptions=True,
            )
            dead_ws = {res for res in results if isinstance(res, WebSocket)}
            if dead_ws:
                self._websockets.difference_update(dead_ws)

        # 2. Bounded SSE queues (drop oldest item on backpressure so memory never grows)
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except Exception:
                    pass
            try:
                q.put_nowait(message)
            except Exception:
                pass

    def _ensure_pulse_loop(self):
        """Starts the shared subscriber-aware pulse loop if not already running."""
        if _is_test_mode():
            return
        try:
            loop = asyncio.get_running_loop()
            if self._pulse_task is None or self._pulse_task.done():
                self._pulse_task = loop.create_task(self._shared_pulse_loop())
        except RuntimeError:
            pass

    @staticmethod
    def _compute_cached_pulse() -> Optional[Dict[str, Any]]:
        try:
            from app.core.database import SessionLocal
            from app.modules.infra.service import InfraService
            with SessionLocal() as db:
                return InfraService(db).get_central_pulse(force_refresh=False)
        except Exception as exc:
            logger.debug("Shared pulse snapshot skipped: %s", exc)
            return None

    async def _shared_pulse_loop(self):
        """Pushes cached central-pulse every 10s ONLY while >=1 browser subscriber is active."""
        try:
            while self.has_subscribers:
                await asyncio.sleep(self._pulse_interval_sec)
                if not self.has_subscribers:
                    break
                pulse_data = await asyncio.to_thread(self._compute_cached_pulse)
                if pulse_data and self.has_subscribers:
                    await self._broadcast_frame({
                        "type": "system_pulse",
                        "data": pulse_data,
                        "timestamp": time.time(),
                    })
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Pulse broadcaster loop ended: %s", exc)

    async def connect_ws(self, websocket: WebSocket):
        await websocket.accept()
        self._websockets.add(websocket)
        self._ensure_pulse_loop()
        logger.info("Traffic WebSocket client connected (active: %d)", len(self._websockets))

        # Push immediate hydration frame (recent 8 events + cached pulse) in a single WS message
        try:
            init_frame: Dict[str, Any] = {
                "type": "init_snapshot",
                "recent": list(self._history)[-8:],
                "stats": self.get_stats(),
                "timestamp": time.time(),
            }
            if not _is_test_mode():
                pulse_data = await asyncio.to_thread(self._compute_cached_pulse)
                if pulse_data:
                    init_frame["pulse"] = pulse_data
            await asyncio.wait_for(
                websocket.send_text(json.dumps(init_frame, separators=(",", ":"))),
                timeout=0.8,
            )
        except Exception:
            pass

    def disconnect_ws(self, websocket: WebSocket):
        self._websockets.discard(websocket)

    async def subscribe_sse(self) -> AsyncGenerator[str, None]:
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        self._ensure_pulse_loop()
        try:
            # Initial hydration frame over SSE
            init_payload = json.dumps(
                {
                    "type": "init_snapshot",
                    "recent": list(self._history)[-8:],
                    "stats": self.get_stats(),
                    "timestamp": time.time(),
                },
                separators=(",", ":"),
            )
            yield f"data: {init_payload}\n\n"

            while True:
                try:
                    raw_msg = await asyncio.wait_for(q.get(), timeout=25.0)
                except asyncio.TimeoutError:
                    # Lightweight SSE comment keep-alive (15 bytes) to prevent proxy idle drop
                    yield ": keepalive\n\n"
                    continue
                if raw_msg is None:
                    break
                if isinstance(raw_msg, str):
                    yield f"data: {raw_msg}\n\n"
                else:
                    yield f"data: {json.dumps(raw_msg, separators=(',', ':'))}\n\n"
        finally:
            self._subscribers.discard(q)

    async def shutdown(self):
        """Immediately closes all live WebSocket connections, stops pulse loop, and wakes SSE."""
        if self._pulse_task and not self._pulse_task.done():
            self._pulse_task.cancel()
            try:
                await self._pulse_task
            except Exception:
                pass
        self._pulse_task = None

        for ws in list(self._websockets):
            try:
                await ws.close(code=1001, reason="Server shutdown")
            except Exception:
                pass
        self._websockets.clear()

        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except Exception:
                pass
        self._subscribers.clear()

    def get_recent(self) -> List[Dict[str, Any]]:
        return list(self._history)

    def get_stats(self) -> Dict[str, Any]:
        return {
            "total_requests": self._total_requests,
            "avg_latency_ms": self.avg_latency_ms,
            "coalesced_events": self._coalesced_events,
            "transport_mode": "multiplexed_ws_sse_zero_idle",
            "pulse_loop_active": bool(self._pulse_task and not self._pulse_task.done()),
            "connected_ws_clients": len(self._websockets),
            "active_sse_subscribers": len(self._subscribers),
            "recent_count": len(self._history),
            "uptime_seconds": round(time.time() - self._started_at, 1),
        }


traffic_broadcaster = TrafficBroadcaster()
