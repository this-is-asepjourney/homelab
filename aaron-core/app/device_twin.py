import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .config import settings

logger = logging.getLogger("aaron.device_twin")


def _parse_ts(ts: Any) -> Optional[datetime]:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    raw = str(ts).strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _extract_metrics(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return {}
    if not isinstance(payload, dict):
        return {}
    return {
        "temperature_c": payload.get("temperature_c") if payload.get("temperature_c") is not None else payload.get("suhu", payload.get("temp")),
        "rssi": payload.get("rssi"),
        "uptime_sec": payload.get("uptime_sec") if payload.get("uptime_sec") is not None else payload.get("uptime"),
        "firmware": payload.get("firmware") or payload.get("fw_version") or "",
        "ip": payload.get("ip") or payload.get("ip_address") or "",
    }


class AaronDeviceTwinManager:
    """Unified IoT Device Twin & Dead-Device Watchdog across Eternal & PT Industrial MQTT streams."""

    def __init__(self, db_manager, eternal_manager=None, incident_engine=None) -> None:
        self.db = db_manager
        self.eternal = eternal_manager
        self.incidents = incident_engine

    def list_twins(
        self,
        stale_minutes: Optional[int] = None,
        offline_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        stale_min = max(1, int(stale_minutes or settings.iot_stale_minutes))
        offline_min = max(stale_min + 1, int(offline_minutes or settings.iot_offline_minutes))
        now = datetime.now(timezone.utc)

        twins_map: Dict[str, Dict[str, Any]] = {}

        # 1. Seed from Eternal registered devices if available (fail-soft)
        if self.eternal is not None and hasattr(self.eternal, "list_devices"):
            try:
                et_devices = self.eternal.list_devices() or []
                for d in et_devices:
                    serial = str(d.get("device_serial") or d.get("serial") or d.get("device_id") or "").strip()
                    if not serial:
                        continue
                    twins_map[serial] = {
                        "device_serial": serial,
                        "source_group": "eternal",
                        "label": str(d.get("name") or d.get("location") or serial),
                        "last_topic": "",
                        "last_seen": str(d.get("last_seen") or ""),
                        "temperature_c": None,
                        "rssi": None,
                        "uptime_sec": None,
                        "firmware": str(d.get("firmware_version") or ""),
                        "ip": str(d.get("ip_address") or ""),
                    }
            except Exception as exc:
                logger.debug("DeviceTwin eternal seed skipped: %s", exc)

        # 2. Overlay latest MQTT logs (most recent first)
        try:
            logs = self.db.query_mqtt_logs(limit=500)
        except Exception:
            logs = []

        for row in logs:
            serial = str(row.get("device_serial") or row.get("device_id") or row.get("device") or "").strip()
            if not serial or serial == "-":
                continue
            ts_str = str(row.get("received_at") or "")
            metrics = _extract_metrics(row.get("payload_json") or row.get("payload") or row.get("raw_payload"))
            existing = twins_map.get(serial)
            if existing is None:
                twins_map[serial] = {
                    "device_serial": serial,
                    "source_group": str(row.get("source_group") or "unknown"),
                    "label": serial,
                    "last_topic": str(row.get("topic") or ""),
                    "last_seen": ts_str,
                    **metrics,
                }
            else:
                ex_dt = _parse_ts(existing.get("last_seen"))
                cur_dt = _parse_ts(ts_str)
                if ex_dt is None or (cur_dt is not None and cur_dt >= ex_dt):
                    existing["last_seen"] = ts_str
                    existing["last_topic"] = str(row.get("topic") or existing.get("last_topic") or "")
                    existing["source_group"] = str(row.get("source_group") or existing.get("source_group") or "unknown")
                for k, v in metrics.items():
                    if v not in (None, "") and existing.get(k) in (None, ""):
                        existing[k] = v

        # 3. Compute connectivity status & age
        devices: List[Dict[str, Any]] = []
        summary = {"total": 0, "online": 0, "stale": 0, "offline": 0}
        for twin in twins_map.values():
            dt = _parse_ts(twin.get("last_seen"))
            if dt is None:
                age_sec: Optional[int] = None
                connectivity = "offline"
            else:
                age_sec = max(0, int((now - dt).total_seconds()))
                if age_sec <= stale_min * 60:
                    connectivity = "online"
                elif age_sec <= offline_min * 60:
                    connectivity = "stale"
                else:
                    connectivity = "offline"
            twin["age_sec"] = age_sec
            twin["connectivity"] = connectivity
            summary["total"] += 1
            summary[connectivity] += 1
            devices.append(twin)

        order = {"offline": 0, "stale": 1, "online": 2}
        devices.sort(key=lambda x: (order.get(x["connectivity"], 3), x["device_serial"]))
        return {
            "summary": summary,
            "sla": {"stale_minutes": stale_min, "offline_minutes": offline_min},
            "devices": devices,
        }

    def check_watchdog(self, actor: str = "watchdog") -> Dict[str, Any]:
        snap = self.list_twins()
        devices = snap["devices"]
        triggered: List[Dict[str, Any]] = []
        offline_count = 0

        for d in devices:
            if d["connectivity"] != "offline":
                continue
            offline_count += 1
            serial = d["device_serial"]
            age_label = f"{round(d['age_sec'] / 60)} menit lalu" if d.get("age_sec") is not None else "belum pernah melapor"
            if self.incidents is not None:
                inc = self.incidents.open_or_bump_incident(
                    fingerprint=f"iot-offline:{serial}",
                    source="iot-watchdog",
                    severity="warn",
                    title=f"Perangkat IoT Offline: {serial}",
                    message=f"Device {serial} ({d['source_group']}) tidak mengirim heartbeat ({age_label}). Rekomendasikan masuk Daily Repair Plan.",
                    target=serial,
                )
                triggered.append({"device_serial": serial, "incident_id": inc.get("id")})

        return {
            "checked": len(devices),
            "offline_detected": offline_count,
            "incidents_triggered": triggered,
            "actor": actor,
        }
