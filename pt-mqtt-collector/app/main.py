"""Main entrypoint and orchestrator for pt-mqtt-collector."""

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import signal
import sys
import threading
import time
from typing import Dict, Optional, Protocol

from .buffer import SQLiteBuffer
from .config import CollectorConfig, load_config
from .destination_client import DestinationMqttClient
from .message_router import MessageRouter
from .source_client import SourceMqttClient

logger = logging.getLogger("pt_collector.main")


class PublisherProtocol(Protocol):
    @property
    def connected(self) -> bool: ...

    def publish(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> bool: ...


@dataclass
class MachineRuntimeState:
    machine_id: str
    messages_total: int = 0
    last_seen_ts: float = 0.0
    last_topic: str = "-"
    metadata: Dict[str, str] = field(
        default_factory=lambda: {
            "model": "-",
            "ip": "-",
            "mac": "-",
            "firmware": "-",
            "status_text": "-",
        }
    )
    metrics: Dict[str, float] = field(default_factory=dict)


class CollectorService:
    """Bridges PT MQTT messages to Home Mosquitto with persistent FIFO offline buffering."""

    def __init__(
        self,
        config: CollectorConfig,
        buffer: SQLiteBuffer,
        router: MessageRouter,
        destination: PublisherProtocol,
    ) -> None:
        self.config = config
        self.buffer = buffer
        self.router = router
        self.destination = destination
        self._source_connected = False
        self._started_at = time.time()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

        self.source_messages_total = 0
        self.forwarded_messages_total = 0
        self.filtered_messages_total = 0
        self.buffer_enqueued_total = 0
        self.buffer_flushed_total = 0

        self._machines: Dict[str, MachineRuntimeState] = {
            m: MachineRuntimeState(machine_id=m) for m in config.tracked_machines
        }

    def set_source_connected(self, state: bool) -> None:
        self._source_connected = state

    def handle_source_message(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> None:
        """Process incoming message from PT broker: filter, track machine, forward or buffer."""
        dest_topic = self.router.map_topic(topic)
        if not dest_topic:
            with self._lock:
                self.filtered_messages_total += 1
            return

        now = time.time()
        hint = self.router.extract_machine_hint(topic, payload)

        with self._lock:
            self.source_messages_total += 1
            if hint.machine_id:
                st = self._machines.setdefault(
                    hint.machine_id, MachineRuntimeState(machine_id=hint.machine_id)
                )
                st.messages_total += 1
                st.last_seen_ts = now
                st.last_topic = topic.strip() or "-"
                if hint.metadata:
                    st.metadata.update(hint.metadata)
                if hint.metrics:
                    st.metrics.update(hint.metrics)

        eff_qos = self.config.qos
        if self.destination.connected and self.buffer.count() == 0:
            if self.destination.publish(dest_topic, payload, qos=eff_qos, retain=retain):
                with self._lock:
                    self.forwarded_messages_total += 1
                return

        self.buffer.enqueue(dest_topic, payload, qos=eff_qos, retain=retain)
        with self._lock:
            self.buffer_enqueued_total += 1

    def flush_once(self) -> int:
        """Drain up to one batch from SQLite buffer in FIFO order while destination is connected."""
        if not self.destination.connected:
            return 0
        batch = self.buffer.peek_batch(limit=self.config.buffer_flush_batch_size)
        if not batch:
            return 0

        delivered_ids = []
        for item in batch:
            if not self.destination.connected:
                break
            if self.destination.publish(item.topic, item.payload, qos=item.qos, retain=item.retain):
                delivered_ids.append(item.row_id)
            else:
                break

        if delivered_ids:
            self.buffer.delete_ids(delivered_ids)
            with self._lock:
                self.buffer_flushed_total += len(delivered_ids)
                self.forwarded_messages_total += len(delivered_ids)
        return len(delivered_ids)

    def build_status_snapshot(self, now: Optional[float] = None) -> dict:
        """Return collector KPIs matching Grafana & /healthz."""
        ts = now if now is not None else time.time()
        pending = self.buffer.count()
        with self._lock:
            active_machines = sum(
                1
                for m in self._machines.values()
                if m.last_seen_ts > 0 and (ts - m.last_seen_ts) <= self.config.machine_offline_timeout_sec
            )
            return {
                "collector": self.config.collector_id,
                "source_host": self.config.source_host,
                "dest_host": self.config.dest_host,
                "source_connected": 1 if self._source_connected else 0,
                "dest_connected": 1 if self.destination.connected else 0,
                "source_messages_total": self.source_messages_total,
                "forwarded_messages_total": self.forwarded_messages_total,
                "filtered_messages_total": self.filtered_messages_total,
                "pending_buffer_count": pending,
                "buffer_enqueued_total": self.buffer_enqueued_total,
                "buffer_flushed_total": self.buffer_flushed_total,
                "active_machines_count": active_machines,
                "uptime_seconds": round(max(0.0, ts - self._started_at), 2),
                "timestamp": round(ts, 3),
            }

    def build_machine_snapshots(self, now: Optional[float] = None) -> Dict[str, dict]:
        """Return per-machine health & metric payloads for tracked + discovered machines."""
        ts = now if now is not None else time.time()
        out: Dict[str, dict] = {}
        with self._lock:
            items = list(self._machines.values())
        for st in items:
            is_online = (
                1
                if st.last_seen_ts > 0 and (ts - st.last_seen_ts) <= self.config.machine_offline_timeout_sec
                else 0
            )
            age_sec = round(max(0.0, ts - st.last_seen_ts), 1) if st.last_seen_ts > 0 else -1.0
            payload = {
                "collector": self.config.collector_id,
                "machine_id": st.machine_id,
                "model": st.metadata.get("model", "-"),
                "ip": st.metadata.get("ip", "-"),
                "mac": st.metadata.get("mac", "-"),
                "firmware": st.metadata.get("firmware", "-"),
                "status_text": st.metadata.get("status_text", "-"),
                "last_topic": st.last_topic or "-",
                "online": is_online,
                "messages_total": st.messages_total,
                "last_seen_ts": round(st.last_seen_ts, 3),
                "last_seen_age_sec": age_sec,
            }
            payload.update(st.metrics)
            out[st.machine_id] = payload
        return out

    def publish_telemetry(self) -> bool:
        """Publish collector status & machine heartbeats under `company/pt/_collector/...`."""
        if not self.destination.connected:
            return False
        prefix = self.config.topic_prefix
        status_payload = json.dumps(self.build_status_snapshot()).encode("utf-8")
        self.destination.publish(f"{prefix}/_collector/status", status_payload, qos=0, retain=False)

        for machine_id, mp in self.build_machine_snapshots().items():
            safe_id = machine_id.replace("/", "_")
            self.destination.publish(
                f"{prefix}/_collector/machine/{safe_id}",
                json.dumps(mp).encode("utf-8"),
                qos=0,
                retain=False,
            )
        return True

    def render_prometheus_metrics(self) -> str:
        """Render Prometheus exposition text format for /metrics."""
        snap = self.build_status_snapshot()
        lines = [
            "# HELP pt_collector_source_connected PT source broker connection state (1=connected).",
            "# TYPE pt_collector_source_connected gauge",
            f'pt_collector_source_connected{{collector="{snap["collector"]}"}} {snap["source_connected"]}',
            "# HELP pt_collector_dest_connected Home destination broker connection state (1=connected).",
            "# TYPE pt_collector_dest_connected gauge",
            f'pt_collector_dest_connected{{collector="{snap["collector"]}"}} {snap["dest_connected"]}',
            "# HELP pt_collector_source_messages_total Total messages received from PT broker.",
            "# TYPE pt_collector_source_messages_total counter",
            f'pt_collector_source_messages_total{{collector="{snap["collector"]}"}} {snap["source_messages_total"]}',
            "# HELP pt_collector_forwarded_messages_total Total messages forwarded to Home broker.",
            "# TYPE pt_collector_forwarded_messages_total counter",
            f'pt_collector_forwarded_messages_total{{collector="{snap["collector"]}"}} {snap["forwarded_messages_total"]}',
            "# HELP pt_collector_pending_buffer_count Messages currently queued in SQLite buffer.",
            "# TYPE pt_collector_pending_buffer_count gauge",
            f'pt_collector_pending_buffer_count{{collector="{snap["collector"]}"}} {snap["pending_buffer_count"]}',
            "# HELP pt_collector_uptime_seconds Collector process uptime in seconds.",
            "# TYPE pt_collector_uptime_seconds gauge",
            f'pt_collector_uptime_seconds{{collector="{snap["collector"]}"}} {snap["uptime_seconds"]}',
        ]
        for machine_id, mp in self.build_machine_snapshots().items():
            lines.append(
                f'pt_machine_online{{collector="{snap["collector"]}",machine_id="{machine_id}"}} {mp["online"]}'
            )
            lines.append(
                f'pt_machine_messages_total{{collector="{snap["collector"]}",machine_id="{machine_id}"}} {mp["messages_total"]}'
            )
        return "\n".join(lines) + "\n"


def _start_http_server(service: CollectorService, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                body = json.dumps(service.build_status_snapshot()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/metrics":
                body = service.render_prometheus_metrics().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True, name="CollectorHTTP")
    t.start()
    return server


def main() -> int:
    cfg = load_config()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )

    buffer = SQLiteBuffer(cfg.buffer_db_path, max_messages=cfg.buffer_max_messages)
    router = MessageRouter(
        prefix=cfg.topic_prefix,
        exclude_prefixes=cfg.exclude_prefixes,
        tracked_machines=cfg.tracked_machines,
    )
    dest = DestinationMqttClient(
        host=cfg.dest_host,
        port=cfg.dest_port,
        client_id=cfg.dest_client_id,
        username=cfg.dest_username,
        password=cfg.dest_password,
    )
    service = CollectorService(cfg, buffer=buffer, router=router, destination=dest)
    source = SourceMqttClient(
        host=cfg.source_host,
        port=cfg.source_port,
        client_id=cfg.source_client_id,
        subscriptions=cfg.subscriptions,
        qos=cfg.qos,
        username=cfg.source_username,
        password=cfg.source_password,
        on_message_cb=service.handle_source_message,
    )

    stop_event = threading.Event()

    def _handle_signal(signum, frame) -> None:
        logger.info("Received signal %s; shutting down collector...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    http_server = _start_http_server(service, cfg.metrics_http_port)
    dest.start()
    source.start()

    last_status_ts = 0.0
    try:
        while not stop_event.is_set():
            service.set_source_connected(source.connected)
            service.flush_once()

            now = time.time()
            if (now - last_status_ts) >= cfg.status_publish_interval_sec:
                if service.publish_telemetry():
                    last_status_ts = now

            stop_event.wait(timeout=cfg.buffer_flush_interval_sec)
    finally:
        source.stop()
        dest.stop()
        http_server.shutdown()
        buffer.close()
        logger.info("Collector stopped cleanly (pending buffer=%s).", os.path.exists(cfg.buffer_db_path))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
