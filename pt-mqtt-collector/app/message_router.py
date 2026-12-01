"""Topic filtering, prefix mapping, and dynamic machine discovery for PT MQTT messages."""

from dataclasses import dataclass, field
import json
import re
from typing import Dict, Iterable, List, Optional

_PRIMARY_MACHINE_JSON_KEYS = (
    "MCID",
    "mcid",
    "machine_id",
    "machine",
    "device_id",
    "device",
    "serial",
    "seri",
    "nama",
    "name",
    "id",
)
_MAC_MACHINE_JSON_KEYS = ("IOT_MAC", "MAC", "mac")
_KNOWN_TOPIC_SEGMENTS = {
    "SysCtrl",
    "sysctrl",
    "Event",
    "event",
    "Cnt",
    "cnt",
    "Handling",
    "handling",
    "Mchn_time",
    "mchn_time",
    "Heatpress",
    "heatpress",
    "telemetry",
    "status",
}
_METADATA_ALIASES = {
    "model": ("IOT_MODEL", "model", "machine_model", "type"),
    "ip": ("MCIP", "ip", "ip_addr", "ip_address"),
    "mac": ("MAC", "IOT_MAC", "mac"),
    "firmware": ("VER", "ver", "fw", "firmware", "version"),
    "status_text": ("STS", "sts", "status", "state", "lock_status", "work_status"),
}
_NUMERIC_ALIASES = {
    "sts": ("STS", "sts", "status", "online", "state"),
    "count": ("count", "cnt", "CNT", "counter", "qty", "tap_count"),
    "temperature": ("temperature", "temp", "TEMP", "suhu"),
    "cycle_time": ("cycle_time", "mchn_time", "machine_time", "duration"),
    "handling_time": ("handling_time", "handling"),
    "rssi": ("rssi", "RSSI", "wifi_rssi"),
    "uptime": ("uptime", "uptime_sec"),
}
_CONSUMED_NUMERIC_KEYS = {k for aliases in _NUMERIC_ALIASES.values() for k in aliases}


@dataclass(frozen=True)
class MachineHint:
    """Best-effort machine identity, metadata, and numeric fields parsed without mutating payload."""

    machine_id: Optional[str] = None
    metadata: Dict[str, str] = field(default_factory=dict)
    metrics: Dict[str, float] = field(default_factory=dict)


def _to_float(value: object) -> Optional[float]:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        upper = value.strip().upper()
        if upper in ("ON", "TRUE", "RUN", "RUNNING", "ONLINE", "ACTIVE"):
            return 1.0
        if upper in ("OFF", "FALSE", "STOP", "STOPPED", "OFFLINE", "IDLE"):
            return 0.0
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _sanitize_metric_key(raw_key: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]", "_", raw_key.strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned


class MessageRouter:
    """Maps PT source topics to `company/pt/...` while keeping original payloads intact."""

    def __init__(
        self,
        prefix: str = "company/pt",
        exclude_prefixes: Optional[Iterable[str]] = None,
        tracked_machines: Optional[Iterable[str]] = None,
    ) -> None:
        self.prefix = prefix.strip().strip("/") or "company/pt"
        self.exclude_prefixes: List[str] = [
            p.strip() for p in (exclude_prefixes or []) if p and p.strip()
        ]
        self.tracked_machines: List[str] = [
            m.strip() for m in (tracked_machines or []) if m and m.strip()
        ]

    def should_ignore(self, source_topic: str) -> bool:
        """Return True if a topic belongs to excluded prefixes or is already prefixed."""
        raw = (source_topic or "").strip()
        if not raw:
            return True
        normalized = raw.lstrip("/")
        for excluded in self.exclude_prefixes:
            ex_norm = excluded.lstrip("/")
            if raw.startswith(excluded) or normalized.startswith(ex_norm):
                return True
        return False

    def map_topic(self, source_topic: str) -> Optional[str]:
        """Map `/SysCtrl` -> `company/pt/SysCtrl`, returning None if ignored."""
        if self.should_ignore(source_topic):
            return None
        clean_path = source_topic.strip().lstrip("/")
        if not clean_path:
            return None
        return f"{self.prefix}/{clean_path}"

    def _normalize_tracked_name(self, candidate: str) -> str:
        for tracked in self.tracked_machines:
            if candidate.lower() == tracked.lower():
                return tracked
        return candidate

    def extract_machine_hint(self, source_topic: str, payload: bytes) -> MachineHint:
        """Inspect topic segments and JSON payload for machine ID, metadata, and numeric metrics."""
        machine_id: Optional[str] = None
        metadata: Dict[str, str] = {}
        metrics: Dict[str, float] = {}

        parts = [p for p in source_topic.strip().split("/") if p]
        for part in parts:
            for tracked in self.tracked_machines:
                if part.lower() == tracked.lower():
                    machine_id = tracked
                    break
            if machine_id:
                break

        parsed: Optional[dict] = None
        if payload:
            try:
                candidate = json.loads(payload.decode("utf-8", errors="ignore"))
                if isinstance(candidate, dict):
                    parsed = candidate
            except Exception:
                parsed = None

        if parsed:
            if not machine_id:
                for key in _PRIMARY_MACHINE_JSON_KEYS:
                    raw_val = parsed.get(key)
                    if isinstance(raw_val, str) and raw_val.strip():
                        machine_id = self._normalize_tracked_name(raw_val.strip())
                        break

            for meta_key, aliases in _METADATA_ALIASES.items():
                for alias in aliases:
                    raw_val = parsed.get(alias)
                    if raw_val is not None:
                        val_str = str(raw_val).strip()
                        if val_str:
                            metadata[meta_key] = val_str[:64]
                            break

            for target_key, aliases in _NUMERIC_ALIASES.items():
                for alias in aliases:
                    if alias in parsed:
                        num = _to_float(parsed[alias])
                        if num is not None:
                            metrics[target_key] = num
                            break

            for raw_key, raw_val in parsed.items():
                if raw_key in _CONSUMED_NUMERIC_KEYS or isinstance(raw_val, (dict, list)):
                    continue
                if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                    safe_key = _sanitize_metric_key(str(raw_key))
                    if safe_key and safe_key not in metrics and safe_key not in (
                        "online",
                        "messages_total",
                        "last_seen_ts",
                        "last_seen_age_sec",
                    ):
                        metrics[safe_key] = float(raw_val)

        if not machine_id and parts:
            non_generic = [p for p in parts if p not in _KNOWN_TOPIC_SEGMENTS]
            if non_generic:
                machine_id = self._normalize_tracked_name(non_generic[-1])

        if not machine_id and parsed:
            for key in _MAC_MACHINE_JSON_KEYS:
                raw_val = parsed.get(key)
                if isinstance(raw_val, str) and raw_val.strip():
                    machine_id = raw_val.strip()
                    break

        if not machine_id and parts:
            machine_id = parts[0]

        return MachineHint(machine_id=machine_id, metadata=metadata, metrics=metrics)
