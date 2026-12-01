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
from .message_router import MachineHint, MessageRouter
from .source_client import SourceMqttClient

logger = logging.getLogger("pt_collector.main")

_DEFAULT_METRIC_KEYS = (
    "cur_cycle",
    "sum_cycle",
    "temp_pv",
    "temp_sv",
    "temp_diff",
    "pow_time_sec",
    "moto_time_sec",
    "act_time_sec",
    "sum_sti",
    "utilization_pct",
    "handling_time_sec",
    "teach_sti",
    "teach_tri",
    "teach_dly",
)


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
    explicit_offline: bool = False
    metadata: Dict[str, str] = field(
        default_factory=lambda: {
            "model": "-",
            "ip": "-",
            "mac": "-",
            "firmware": "-",
            "supplier": "-",
            "process_id": "-",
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

        self.source_messages_total = 0
        self.forwarded_messages_total = 0
        self.filtered_messages_total = 0
        self.buffer_enqueued_total = 0
        self.buffer_flushed_total = 0

        self._machines: Dict[str, MachineRuntimeState] = {
            m: MachineRuntimeState(machine_id=m) for m in config.tracked_machines
        }
        self._mac_to_machine: Dict[str, str] = {}

    def set_source_connected(self, state: bool) -> None:
        self._source_connected = state

    def _choose_canonical_name_locked(self, hint: MachineHint) -> Optional[str]:
        if hint.machine_id:
            return hint.machine_id

        model = hint.metadata.get("model")
        mac = hint.mac
        if model:
            existing = self._machines.get(model)
            existing_mac = existing.metadata.get("mac") if existing else None
            if existing is None or existing_mac in (None, "-", mac):
                return model
            if mac:
                suffix = mac.replace(":", "")[-4:]
                return f"{model}-{suffix}"
            return model

        if mac:
            return mac
        return None

    def _resolve_and_update_machine_locked(self, topic: str, hint: MachineHint, now: float) -> Optional[str]:
        mac = hint.mac
        canonical = self._choose_canonical_name_locked(hint)

        if mac and mac in self._mac_to_machine:
            current_id = self._mac_to_machine[mac]
            # Promote temporary MAC ID (e.g. AA:BB:CC:DD:EE:FF) or update once /SysCtrl gives model/MCID
            is_upgradable = current_id == mac or bool(hint.machine_id and hint.machine_id != current_id)
            if canonical and is_upgradable and canonical != current_id:
                old_state = self._machines.pop(current_id, None)
                target_state = self._machines.get(canonical)
                if target_state is None:
                    target_state = MachineRuntimeState(machine_id=canonical)
                    self._machines[canonical] = target_state
                if old_state:
                    target_state.messages_total += old_state.messages_total
                    target_state.last_seen_ts = max(target_state.last_seen_ts, old_state.last_seen_ts)
                    if target_state.last_topic == "-" and old_state.last_topic != "-":
                        target_state.last_topic = old_state.last_topic
                    for k, v in old_state.metadata.items():
                        if v != "-" and target_state.metadata.get(k, "-") == "-":
                            target_state.metadata[k] = v
                    merged_metrics = dict(old_state.metrics)
                    merged_metrics.update(target_state.metrics)
                    target_state.metrics = merged_metrics
                self._mac_to_machine[mac] = canonical
                resolved_id = canonical
            else:
                resolved_id = current_id
        else:
            if not canonical:
                return None
            resolved_id = canonical
            if mac:
                self._mac_to_machine[mac] = resolved_id

        st = self._machines.setdefault(resolved_id, MachineRuntimeState(machine_id=resolved_id))
        st.messages_total += 1
        st.last_seen_ts = now
        st.last_topic = topic.strip() or "-"
        if hint.explicit_sts == 0.0:
            st.explicit_offline = True
        else:
            st.explicit_offline = False

        for k, v in hint.metadata.items():
            if v and v != "-":
                st.metadata[k] = v
        if hint.metrics:
            st.metrics.update(hint.metrics)

        return resolved_id

    def handle_source_message(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> None:
        """Process incoming message from PT broker: filter, correlate by MAC, forward or buffer."""
        dest_topic = self.router.map_topic(topic)
        if not dest_topic:
            with self._lock:
                self.filtered_messages_total += 1
            return

        now = time.time()
        hint = self.router.extract_machine_hint(topic, payload)

        with self._lock:
            self.source_messages_total += 1
            resolved_id = self._resolve_and_update_machine_locked(topic, hint, now)

        eff_qos = self.config.qos
        forwarded = False
        if self.destination.connected and self.buffer.count() == 0:
            if self.destination.publish(dest_topic, payload, qos=eff_qos, retain=retain):
                with self._lock:
                    self.forwarded_messages_total += 1
                forwarded = True

        if not forwarded:
            self.buffer.enqueue(dest_topic, payload, qos=eff_qos, retain=retain)
            with self._lock:
                self.buffer_enqueued_total += 1
            return

        # Push instant machine snapshot on press cycles or SysCtrl ON/OFF LWT transitions
        if resolved_id and (hint.is_cycle_event or hint.explicit_sts is not None):
            self.publish_machine_snapshot(resolved_id, now=now)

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

    def _is_machine_online(self, st: MachineRuntimeState, ts: float) -> bool:
        if st.explicit_offline or st.last_seen_ts <= 0:
            return False
        return (ts - st.last_seen_ts) <= self.config.machine_offline_timeout_sec

    def _serialize_machine(self, st: MachineRuntimeState, ts: float) -> dict:
        is_online = 1 if self._is_machine_online(st, ts) else 0
        age_sec = round(max(0.0, ts - st.last_seen_ts), 1) if st.last_seen_ts > 0 else -1.0
        payload: Dict[str, object] = {
            "collector": self.config.collector_id,
            "machine_id": st.machine_id,
            "model": st.metadata.get("model", "-"),
            "ip": st.metadata.get("ip", "-"),
            "mac": st.metadata.get("mac", "-"),
            "firmware": st.metadata.get("firmware", "-"),
            "supplier": st.metadata.get("supplier", "-"),
            "process_id": st.metadata.get("process_id", "-"),
            "last_topic": st.last_topic or "-",
            "online": is_online,
            "messages_total": st.messages_total,
            "last_seen_ts": round(st.last_seen_ts, 3),
            "last_seen_age_sec": age_sec,
        }
        for key in _DEFAULT_METRIC_KEYS:
            payload[key] = st.metrics.get(key, 0.0)
        for k, v in st.metrics.items():
            if k not in payload:
                payload[k] = v
        return payload

    def build_status_snapshot(self, now: Optional[float] = None) -> dict:
        """Return collector KPIs matching Grafana & /healthz."""
        ts = now if now is not None else time.time()
        pending = self.buffer.count()
        with self._lock:
            active_machines = sum(1 for m in self._machines.values() if self._is_machine_online(m, ts))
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
        with self._lock:
            items = list(self._machines.values())
            return {st.machine_id: self._serialize_machine(st, ts) for st in items}

    def publish_machine_snapshot(self, machine_id: str, now: Optional[float] = None) -> bool:
        """Publish an immediate heartbeat/telemetry snapshot for a single machine."""
        if not self.destination.connected:
            return False
        ts = now if now is not None else time.time()
        with self._lock:
            st = self._machines.get(machine_id)
            if not st:
                return False
            snap = self._serialize_machine(st, ts)
        safe_id = machine_id.replace("/", "_")
        return self.destination.publish(
            f"{self.config.topic_prefix}/_collector/machine/{safe_id}",
            json.dumps(snap).encode("utf-8"),
            qos=0,
            retain=False,
        )

    def publish_telemetry(self) -> bool:
        """Publish collector status & all machine heartbeats under `company/pt/_collector/...`."""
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
