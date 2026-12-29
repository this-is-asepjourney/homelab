import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

from .config import settings
from .db_manager import AaronDBManager
from .realtime import realtime_hub

logger = logging.getLogger("aaron.mqtt")

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None  # type: ignore


SUBSCRIPTION_TOPICS = [
    ("Eternal/#", 0),
    ("/Eternal/#", 0),
    ("eternal/#", 0),
    ("/eternal/#", 0),
    ("+/SysCtrl", 0),
    ("/SysCtrl", 0),
    ("SysCtrl", 0),
    ("company/pt/#", 0),
    ("aaron/#", 0),
]


def classify_mqtt_message(topic: str, payload_obj: Any) -> Dict[str, str]:
    t_lower = topic.lower()
    if t_lower.startswith("company/pt/"):
        group = "pt"
    elif "eternal" in t_lower:
        group = "eternal"
    elif "sysctrl" in t_lower:
        # Route Eternal ESP32 /SysCtrl heartbeats & LWT to group 'eternal'
        if isinstance(payload_obj, dict) and (
            str(payload_obj.get("device", "")).strip().lower() == "eternal"
            or str(payload_obj.get("MCID", "")).strip().upper().startswith("ETL-")
        ):
            group = "eternal"
        else:
            group = "sysctrl"
    elif t_lower.startswith("aaron/"):
        group = "aaron"
    else:
        group = "general"

    device_id = "-"
    event_type = "telemetry"
    if isinstance(payload_obj, dict):
        for key in ("MCID", "mcid", "machine_id", "device_serial", "serial", "seri", "MAC", "IOT_MAC", "mac", "device_id", "device"):
            val = payload_obj.get(key)
            if val:
                device_id = str(val).strip()
                break

        # Topic-aware event_type aligned with MQTT_DATA_SPEC.md (VER 3.4.0)
        if t_lower.endswith("/suhu"):
            event_type = "thermal"
        elif t_lower.endswith("/power_time"):
            event_type = "power_health"
        elif t_lower.endswith("/sysctrl") or t_lower == "sysctrl":
            sts = str(payload_obj.get("STS", "")).strip().upper()
            online_flag = payload_obj.get("online")
            if sts == "OFF" or online_flag == 0:
                event_type = str(payload_obj.get("disconnect_reason") or "offline").strip()
            elif sts == "ON" or online_flag == 1:
                event_type = "online"
            else:
                event_type = "heartbeat"
        elif t_lower.endswith("/attendance/status"):
            event_type = str(payload_obj.get("work_status") or "session_status").strip()
        elif t_lower.endswith("/attendance"):
            event_type = str(payload_obj.get("event") or payload_obj.get("work_status") or "attendance").strip()
        elif t_lower.endswith("/rfid"):
            event_type = str(payload_obj.get("action") or payload_obj.get("status") or "rfid").strip()
        else:
            for key in ("event", "action", "trigger", "alert_type", "work_status", "lock_status", "status"):
                val = payload_obj.get(key)
                if val:
                    event_type = str(val).strip()
                    break
    elif "/" in topic:
        parts = [p for p in topic.split("/") if p]
        if len(parts) >= 2:
            device_id = parts[-1]

    return {"source_group": group, "device_id": device_id[:120], "event_type": event_type[:60]}


PT_TARGET_MACHINES = ["SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"]


class AaronMQTTHub:
    """Persistent MQTT Listener, Batch DB Writer, Noise Detector, PT Tracker & Publisher (v3.5)."""

    def __init__(self, db: AaronDBManager, rule_engine=None, eternal_manager=None) -> None:
        self.db = db
        self.rule_engine = rule_engine
        self.eternal_manager = eternal_manager
        self.connected: bool = False
        self.last_message_at: Optional[str] = None
        self.total_received: int = 0
        self.group_counts: Dict[str, int] = {"eternal": 0, "pt": 0, "sysctrl": 0, "aaron": 0, "general": 0}
        self._recent: Deque[Dict[str, Any]] = deque(maxlen=250)
        self._timestamps: Deque[float] = deque(maxlen=600)
        self._pt_collector: Dict[str, Any] = {"status": "unknown", "last_seen_at": None, "payload": {}}
        self._pt_machines: Dict[str, Dict[str, Any]] = {
            m: {"machine_id": m, "status": "unknown", "last_topic": "", "last_event": "-", "last_seen_at": None, "payload": {}}
            for m in PT_TARGET_MACHINES
        }
        # v3.5 Batch DB Writer & Noise/Duplicate Tracker
        self._batch_mode: bool = False
        self._db_buffer: List[tuple] = []
        self._batches_flushed: int = 0
        self._dedup_window_sec: float = max(0.0, settings.mqtt_dedup_window_sec)
        self._dedup_suppressed: int = 0
        self._topic_stats: Dict[str, Dict[str, Any]] = {}
        self._flusher_stop = threading.Event()
        self._flusher_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._client = None

    def set_dedup_window(self, seconds: float) -> None:
        with self._lock:
            self._dedup_window_sec = max(0.0, float(seconds))

    def set_batch_mode(self, enabled: bool) -> None:
        with self._lock:
            self._batch_mode = bool(enabled)
        if not enabled:
            self.flush_db_buffer()

    def _start_flusher(self) -> None:
        if self._flusher_thread is not None and self._flusher_thread.is_alive():
            return
        self._flusher_stop.clear()

        def _loop() -> None:
            while not self._flusher_stop.wait(settings.mqtt_flush_interval_sec):
                self.flush_db_buffer()

        self._flusher_thread = threading.Thread(target=_loop, name="aaron-mqtt-flusher", daemon=True)
        self._flusher_thread.start()

    def flush_db_buffer(self) -> int:
        with self._lock:
            if not self._db_buffer:
                return 0
            batch = list(self._db_buffer)
            self._db_buffer.clear()
        try:
            written = self.db.insert_mqtt_logs_batch(batch)
            with self._lock:
                self._batches_flushed += 1
            return written
        except Exception as exc:
            logger.debug("MQTT batch DB insert error: %s", exc)
            return 0

    def start(self) -> None:
        if not settings.mqtt_enabled or mqtt is None:
            logger.info("Aaron MQTT Hub disabled or paho-mqtt not installed.")
            return
        try:
            self._client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=f"aaron-core-hub-{int(time.time()) % 10000}",
                clean_session=True,
            )
            if settings.mqtt_user:
                self._client.username_pw_set(settings.mqtt_user, settings.mqtt_password)
            self._client.on_connect = self._on_connect
            self._client.on_disconnect = self._on_disconnect
            self._client.on_message = self._on_message
            self._client.reconnect_delay_set(min_delay=2, max_delay=30)
            self._client.connect_async(settings.mqtt_host, settings.mqtt_port, keepalive=60)
            self._client.loop_start()
            self._batch_mode = True
            self._start_flusher()
            logger.info("Aaron MQTT Hub connecting to %s:%s (batch_writer=on)", settings.mqtt_host, settings.mqtt_port)
        except Exception as exc:
            logger.warning("Aaron MQTT Hub failed to start: %s", exc)

    def stop(self) -> None:
        self._flusher_stop.set()
        self.flush_db_buffer()
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        self.connected = True
        logger.info("Aaron MQTT Hub connected to Mosquitto (%s:%s)", settings.mqtt_host, settings.mqtt_port)
        for topic, qos in SUBSCRIPTION_TOPICS:
            client.subscribe(topic, qos=qos)
        self.db.record_event("info", "mqtt-hub", "mqtt_connected", f"Connected to {settings.mqtt_host}:{settings.mqtt_port}")

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties=None) -> None:
        self.connected = False

    def _on_message(self, client, userdata, msg) -> None:
        raw = msg.payload.decode("utf-8", errors="replace")
        self.ingest_message(topic=msg.topic, payload_raw=raw, qos=msg.qos, retained=bool(msg.retain))

    def ingest_message(self, topic: str, payload_raw: str, qos: int = 0, retained: bool = False) -> Dict[str, Any]:
        # Ignore empty retained-clear cleanup packets sent by Eternal ESP32 on reconnect
        if not payload_raw or not str(payload_raw).strip():
            return {"ignored": True, "reason": "empty_retained_clear", "topic": topic}

        payload_obj: Any = payload_raw
        try:
            payload_obj = json.loads(payload_raw)
        except Exception:
            pass

        meta = classify_mqtt_message(topic, payload_obj)
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()

        entry = {
            "source_group": meta["source_group"],
            "topic": topic,
            "device_id": meta["device_id"],
            "event_type": meta["event_type"],
            "payload_json": payload_obj if isinstance(payload_obj, (dict, list)) else None,
            "payload_raw": payload_raw[:4000],
            "qos": qos,
            "retained": retained,
            "received_at": now_iso,
        }

        suppress_db_dup = False
        is_critical = any(k in topic.lower() for k in ("attendance", "rfid", "alert")) or meta["event_type"] in ("offline", "LWT_CONNECTION_LOST", "NFC_DENIED")

        with self._lock:
            self.total_received += 1
            self.last_message_at = now_iso
            self.group_counts[meta["source_group"]] = self.group_counts.get(meta["source_group"], 0) + 1
            self._recent.appendleft(entry)
            self._timestamps.append(now_ts)
            if meta["source_group"] == "pt":
                self._update_pt_tracker(topic, payload_obj, meta, now_iso)

            # Track per-topic rate & duplicate payload ratio for Efficiency Engine
            st = self._topic_stats.get(topic)
            if st is None:
                if len(self._topic_stats) > 200:
                    # Evict oldest topic entry to keep memory strictly bounded
                    oldest = min(self._topic_stats.items(), key=lambda kv: kv[1]["last_ts"])[0]
                    self._topic_stats.pop(oldest, None)
                st = {"timestamps": deque(maxlen=120), "total": 0, "dups": 0, "last_raw": "", "last_ts": 0.0}
                self._topic_stats[topic] = st

            is_dup = bool(st["last_raw"] and st["last_raw"] == payload_raw[:512])
            if is_dup:
                st["dups"] += 1
                if not is_critical and self._dedup_window_sec > 0 and (now_ts - st["last_ts"]) < self._dedup_window_sec:
                    suppress_db_dup = True
                    self._dedup_suppressed += 1
            st["total"] += 1
            st["last_raw"] = payload_raw[:512]
            st["last_ts"] = now_ts
            st["timestamps"].append(now_ts)

            should_flush_now = False
            if not suppress_db_dup and self._batch_mode and not is_critical:
                self._db_buffer.append((
                    meta["source_group"], topic, meta["device_id"], meta["event_type"],
                    payload_obj, payload_raw, qos, retained,
                ))
                if len(self._db_buffer) >= settings.mqtt_batch_size:
                    should_flush_now = True

        if not suppress_db_dup:
            if not self._batch_mode or is_critical:
                try:
                    self.db.insert_mqtt_log(
                        source_group=meta["source_group"],
                        topic=topic,
                        device_id=meta["device_id"],
                        event_type=meta["event_type"],
                        payload_obj=payload_obj,
                        payload_raw=payload_raw,
                        qos=qos,
                        retained=retained,
                    )
                except Exception as exc:
                    logger.debug("MQTT DB insert error: %s", exc)
            elif should_flush_now:
                self.flush_db_buffer()

        # Single-Writer PostgreSQL sync for Eternal IoT (eternal_iot database)
        if meta["source_group"] == "eternal" and isinstance(payload_obj, dict) and self.eternal_manager is not None:
            try:
                self.eternal_manager.handle_mqtt_message(topic, payload_obj)
            except Exception as exc:
                logger.debug("Eternal manager ingest error: %s", exc)

        # Tahap 3: Push live MQTT packet over SSE & evaluate Rule Engine ("Aaron Brain")
        realtime_hub.publish_threadsafe("mqtt", entry)
        if self.rule_engine is not None:
            try:
                self.rule_engine.evaluate_mqtt(entry)
            except Exception as exc:
                logger.debug("Rule engine eval error: %s", exc)

        return entry

    def publish(self, topic: str, payload: Any, qos: int = 0, retain: bool = False) -> Dict[str, Any]:
        raw = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)
        if self._client is None or not self.connected:
            # Record locally even if broker is currently offline so history stays consistent
            self.ingest_message(topic=topic, payload_raw=raw, qos=qos, retained=retain)
            return {"published": False, "queued_locally": True, "topic": topic, "reason": "MQTT broker not connected"}
        info = self._client.publish(topic, raw, qos=qos, retain=retain)
        self.db.record_event("action", "mqtt-hub", "mqtt_publish", f"Published to {topic}", {"payload": raw[:300]})
        return {"published": info.rc == 0, "topic": topic, "mid": info.mid}

    def messages_per_minute(self) -> float:
        cutoff = time.time() - 60.0
        with self._lock:
            while self._timestamps and self._timestamps[0] < cutoff:
                self._timestamps.popleft()
            return float(len(self._timestamps))

    def status(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "broker": f"{settings.mqtt_host}:{settings.mqtt_port}",
            "total_received_session": self.total_received,
            "messages_per_min": self.messages_per_minute(),
            "last_message_at": self.last_message_at,
            "group_counts": dict(self.group_counts),
        }

    def _update_pt_tracker(self, topic: str, payload_obj: Any, meta: Dict[str, str], now_iso: str) -> None:
        t_low = topic.lower()
        parts = [p for p in topic.split("/") if p]
        if t_low.startswith("company/pt/_collector/status"):
            st = "online"
            if isinstance(payload_obj, dict):
                st = str(payload_obj.get("status") or ("online" if payload_obj.get("connected", True) else "offline")).lower()
            self._pt_collector = {
                "status": st,
                "last_seen_at": now_iso,
                "payload": payload_obj if isinstance(payload_obj, dict) else {"raw": str(payload_obj)[:200]},
            }
            return

        machine_id = ""
        if t_low.startswith("company/pt/_collector/machine/") and len(parts) >= 5:
            machine_id = parts[4].upper()
        elif len(parts) >= 3 and parts[2].upper() in self._pt_machines:
            machine_id = parts[2].upper()
        elif meta.get("device_id") and meta["device_id"] != "-":
            cand = meta["device_id"].upper()
            if cand in self._pt_machines or any(cand.startswith(p) for p in ("SSE-", "LHZ-", "AN-", "WB")):
                machine_id = cand

        if machine_id:
            st = "online"
            if isinstance(payload_obj, dict):
                raw_st = str(payload_obj.get("status") or payload_obj.get("STS") or "").strip().lower()
                if raw_st in ("offline", "off", "down", "error", "fault"):
                    st = "offline"
                elif raw_st in ("warn", "warning", "degraded", "idle"):
                    st = "degraded"
            self._pt_machines[machine_id] = {
                "machine_id": machine_id,
                "status": st,
                "last_topic": topic,
                "last_event": meta.get("event_type", "telemetry"),
                "last_seen_at": now_iso,
                "payload": payload_obj if isinstance(payload_obj, dict) else {"raw": str(payload_obj)[:200]},
            }

    def pt_summary(self) -> Dict[str, Any]:
        with self._lock:
            machines = sorted(self._pt_machines.values(), key=lambda x: x["machine_id"])
            collector = dict(self._pt_collector)
            total_pt = self.group_counts.get("pt", 0)
        recent_logs = self.db.query_mqtt_logs(source_group="pt", limit=25)
        return {
            "ok": True,
            "collector": collector,
            "machines": machines,
            "online_machines": sum(1 for m in machines if m["status"] == "online"),
            "total_machines": len(machines),
            "messages_session": total_pt,
            "recent_logs": recent_logs,
        }

    def flow_efficiency_stats(self) -> Dict[str, Any]:
        """Return MQTT noise, duplicate ratio & batch writer efficiency metrics for v3.5."""
        cutoff = time.time() - 60.0
        topics_out: List[Dict[str, Any]] = []
        noisy: List[Dict[str, Any]] = []
        with self._lock:
            for topic, st in self._topic_stats.items():
                while st["timestamps"] and st["timestamps"][0] < cutoff:
                    st["timestamps"].popleft()
                per_min = len(st["timestamps"])
                total = max(1, int(st["total"]))
                dup_pct = round((st["dups"] / total) * 100.0, 1)
                row = {"topic": topic, "per_min": per_min, "total": total, "dup_pct": dup_pct}
                topics_out.append(row)
                if per_min >= 25 or (total >= 6 and dup_pct >= 60.0):
                    noisy.append(row)
            buf_len = len(self._db_buffer)
            flushed = self._batches_flushed
            suppressed = self._dedup_suppressed
            dedup_win = self._dedup_window_sec
            batch_on = self._batch_mode

        topics_out.sort(key=lambda x: (-x["per_min"], -x["dup_pct"]))
        noisy.sort(key=lambda x: (-x["per_min"], -x["dup_pct"]))
        return {
            "batch_mode": batch_on,
            "buffer_pending": buf_len,
            "batches_flushed": flushed,
            "dedup_window_sec": dedup_win,
            "dedup_suppressed": suppressed,
            "tracked_topics": len(topics_out),
            "top_topics": topics_out[:12],
            "noisy_topics": noisy[:8],
        }

    def recent_live(self, source_group: Optional[str] = None, limit: int = 80) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._recent)
        if source_group and source_group != "all":
            items = [i for i in items if i["source_group"] == source_group]
        return items[:limit]
