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
from .registry import MachineAlert, MachineRegistry, RegisteredMachine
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
    mac: str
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
    """Bridges PT MQTT messages to Home Mosquitto with MAC-anchored persistence & offline buffer."""

    def __init__(
        self,
        config: CollectorConfig,
        buffer: SQLiteBuffer,
        router: MessageRouter,
        destination: PublisherProtocol,
        registry: Optional[MachineRegistry] = None,
    ) -> None:
        self.config = config
        self.buffer = buffer
        self.router = router
        self.destination = destination
        self.registry = registry or MachineRegistry(config.buffer_db_path)
        self._owns_registry = registry is None
        self._source_connected = False
        self._started_at = time.time()
        self._lock = threading.Lock()

        self.source_messages_total = 0
        self.forwarded_messages_total = 0
        self.filtered_messages_total = 0
        self.buffer_enqueued_total = 0
        self.buffer_flushed_total = 0

        self._machines_by_mac: Dict[str, MachineRuntimeState] = {}
        for reg in self.registry.list_machines():
            self._machines_by_mac[reg.mac] = self._state_from_registered(reg)

    @staticmethod
    def _state_from_registered(reg: RegisteredMachine) -> MachineRuntimeState:
        return MachineRuntimeState(
            mac=reg.mac,
            machine_id=reg.machine_id,
            messages_total=reg.total_messages,
            last_seen_ts=reg.last_seen_at,
            metadata={
                "model": reg.iot_model,
                "ip": reg.ip,
                "mac": reg.mac,
                "firmware": reg.firmware,
                "supplier": reg.supplier,
                "process_id": reg.process_id,
            },
        )

    def set_source_connected(self, state: bool) -> None:
        self._source_connected = state

    def _register_and_update_machine(self, topic: str, hint: MachineHint, now: float) -> Optional[str]:
        """Anchor every machine by its unique MAC address in SQLite registry (never creates junk rows)."""
        if not hint.mac:
            return None

        reg_result = self.registry.upsert_machine(
            mac=hint.mac,
            explicit_mcid=hint.machine_id,
            iot_model=hint.metadata.get("model"),
            ip=hint.metadata.get("ip"),
            firmware=hint.metadata.get("firmware"),
            supplier=hint.metadata.get("supplier"),
            process_id=hint.metadata.get("process_id"),
            now=now,
        )
        reg = reg_result.machine

        with self._lock:
            st = self._machines_by_mac.get(reg.mac)
            if st is None:
                st = self._state_from_registered(reg)
                self._machines_by_mac[reg.mac] = st
            else:
                st.machine_id = reg.machine_id
                st.messages_total = reg.total_messages
                st.last_seen_ts = now
                st.metadata["model"] = reg.iot_model
                st.metadata["ip"] = reg.ip
                st.metadata["mac"] = reg.mac
                st.metadata["firmware"] = reg.firmware
                st.metadata["supplier"] = reg.supplier
                st.metadata["process_id"] = reg.process_id

            st.last_topic = topic.strip() or "-"
            st.explicit_offline = hint.explicit_sts == 0.0
            if hint.metrics:
                st.metrics.update(hint.metrics)

        for alert in reg_result.alerts:
            logger.warning("[ALERT:%s] %s", alert.alert_type, alert.detail)
            self._publish_alert(alert)

        return reg.mac

    def handle_source_message(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> None:
        """Process incoming message from PT broker: filter, anchor by MAC, forward or buffer."""
        dest_topic = self.router.map_topic(topic)
        if not dest_topic:
            with self._lock:
                self.filtered_messages_total += 1
            return

        now = time.time()
        hint = self.router.extract_machine_hint(topic, payload)

        with self._lock:
            self.source_messages_total += 1

        resolved_mac = self._register_and_update_machine(topic, hint, now)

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

        if resolved_mac and (hint.is_cycle_event or hint.explicit_sts is not None):
            self.publish_machine_snapshot_by_mac(resolved_mac, now=now)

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

    def _serialize_machine(self, st: MachineRuntimeState, ts: float, alerts_map: Dict[str, list]) -> dict:
        is_online = 1 if self._is_machine_online(st, ts) else 0
        age_sec = round(max(0.0, ts - st.last_seen_ts), 1) if st.last_seen_ts > 0 else -1.0
        mac_alerts = alerts_map.get(st.mac, [])
        alert_level = max((a.severity for a in mac_alerts), default=0)
        payload: Dict[str, object] = {
            "collector": self.config.collector_id,
            "machine_id": st.machine_id,
            "model": st.metadata.get("model", "-"),
            "ip": st.metadata.get("ip", "-"),
            "mac": st.mac,
            "firmware": st.metadata.get("firmware", "-"),
            "supplier": st.metadata.get("supplier", "-"),
            "process_id": st.metadata.get("process_id", "-"),
            "last_topic": st.last_topic or "-",
            "online": is_online,
            "alert_level": alert_level,
            "alert_count": len(mac_alerts),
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
        """Return collector KPIs & alert counts matching Grafana & /healthz."""
        ts = now if now is not None else time.time()
        pending = self.buffer.count()
        alerts = self.registry.list_alerts()
        with self._lock:
            total_registered = len(self._machines_by_mac)
            active_machines = sum(1 for m in self._machines_by_mac.values() if self._is_machine_online(m, ts))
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
                "registered_machines_count": total_registered,
                "active_machines_count": active_machines,
                "active_alerts_count": len(alerts),
                "critical_alerts_count": sum(1 for a in alerts if a.severity >= 2),
                "uptime_seconds": round(max(0.0, ts - self._started_at), 2),
                "timestamp": round(ts, 3),
            }

    def build_machine_snapshots(self, now: Optional[float] = None) -> Dict[str, dict]:
        """Return per-machine health & metric payloads keyed by unique machine_id."""
        ts = now if now is not None else time.time()
        alerts_map = self.registry.alerts_by_mac()
        with self._lock:
            items = list(self._machines_by_mac.values())
            return {st.machine_id: self._serialize_machine(st, ts, alerts_map) for st in items}

    def build_alert_snapshots(self) -> list:
        """Return persisted MAC/Model/MCID conflict alerts."""
        return [
            {
                "collector": self.config.collector_id,
                "alert_key": a.alert_key,
                "alert_type": a.alert_type,
                "severity": a.severity,
                "mac": a.mac,
                "iot_model": a.iot_model,
                "machine_id": a.machine_id,
                "detail": a.detail,
                "occurrences": a.occurrences,
                "active": 1,
                "last_seen_ts": round(a.last_seen_at, 3),
            }
            for a in self.registry.list_alerts()
        ]

    def _publish_alert(self, alert: MachineAlert) -> bool:
        if not self.destination.connected:
            return False
        safe_key = alert.alert_key.replace("/", "_").replace(":", "_")
        payload = {
            "collector": self.config.collector_id,
            "alert_key": alert.alert_key,
            "alert_type": alert.alert_type,
            "severity": alert.severity,
            "mac": alert.mac,
            "iot_model": alert.iot_model,
            "machine_id": alert.machine_id,
            "detail": alert.detail,
            "occurrences": alert.occurrences,
            "active": 1,
            "last_seen_ts": round(alert.last_seen_at, 3),
        }
        return self.destination.publish(
            f"{self.config.topic_prefix}/_collector/alert/{safe_key}",
            json.dumps(payload).encode("utf-8"),
            qos=0,
            retain=False,
        )

    def publish_machine_snapshot_by_mac(self, mac: str, now: Optional[float] = None) -> bool:
        """Publish an immediate heartbeat/telemetry snapshot for a single MAC-anchored machine."""
        if not self.destination.connected:
            return False
        ts = now if now is not None else time.time()
        alerts_map = self.registry.alerts_by_mac()
        with self._lock:
            st = self._machines_by_mac.get(mac)
            if not st:
                return False
            snap = self._serialize_machine(st, ts, alerts_map)
        safe_mac = mac.replace(":", "").replace("/", "_")
        return self.destination.publish(
            f"{self.config.topic_prefix}/_collector/machine/{safe_mac}",
            json.dumps(snap).encode("utf-8"),
            qos=0,
            retain=False,
        )

    def publish_telemetry(self) -> bool:
        """Publish collector status, machine heartbeats, and conflict alerts."""
        if not self.destination.connected:
            return False
        prefix = self.config.topic_prefix
        status_payload = json.dumps(self.build_status_snapshot()).encode("utf-8")
        self.destination.publish(f"{prefix}/_collector/status", status_payload, qos=0, retain=False)

        for mp in self.build_machine_snapshots().values():
            safe_mac = str(mp["mac"]).replace(":", "").replace("/", "_")
            self.destination.publish(
                f"{prefix}/_collector/machine/{safe_mac}",
                json.dumps(mp).encode("utf-8"),
                qos=0,
                retain=False,
            )

        for ap in self.build_alert_snapshots():
            safe_key = str(ap["alert_key"]).replace("/", "_").replace(":", "_")
            self.destination.publish(
                f"{prefix}/_collector/alert/{safe_key}",
                json.dumps(ap).encode("utf-8"),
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
            "# HELP pt_collector_active_alerts_count Active MAC/Model/MCID conflict alerts.",
            "# TYPE pt_collector_active_alerts_count gauge",
            f'pt_collector_active_alerts_count{{collector="{snap["collector"]}"}} {snap["active_alerts_count"]}',
            "# HELP pt_collector_uptime_seconds Collector process uptime in seconds.",
            "# TYPE pt_collector_uptime_seconds gauge",
            f'pt_collector_uptime_seconds{{collector="{snap["collector"]}"}} {snap["uptime_seconds"]}',
        ]
        for machine_id, mp in self.build_machine_snapshots().items():
            lines.append(
                f'pt_machine_online{{collector="{snap["collector"]}",machine_id="{machine_id}",mac="{mp["mac"]}"}} {mp["online"]}'
            )
            lines.append(
                f'pt_machine_messages_total{{collector="{snap["collector"]}",machine_id="{machine_id}",mac="{mp["mac"]}"}} {mp["messages_total"]}'
            )
        return "\n".join(lines) + "\n"

    def close(self) -> None:
        if self._owns_registry:
            self.registry.close()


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
            elif self.path == "/machines":
                body = json.dumps(list(service.build_machine_snapshots().values()), indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/alerts":
                body = json.dumps(service.build_alert_snapshots(), indent=2).encode("utf-8")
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
    registry = MachineRegistry(cfg.buffer_db_path)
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
    service = CollectorService(cfg, buffer=buffer, router=router, destination=dest, registry=registry)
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
        registry.close()
        buffer.close()
        logger.info("Collector stopped cleanly (pending buffer=%s).", os.path.exists(cfg.buffer_db_path))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
