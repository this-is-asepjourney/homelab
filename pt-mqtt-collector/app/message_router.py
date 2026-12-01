"""Topic filtering, prefix mapping, and machine identity extraction for PT MQTT messages."""

from dataclasses import dataclass, field
import json
from typing import Dict, Iterable, List, Optional

_MACHINE_JSON_KEYS = (
    "MCID",
    "mcid",
    "machine_id",
    "machine",
    "device",
    "serial",
    "seri",
    "nama",
)
_KNOWN_TOPIC_SEGMENTS = {"SysCtrl", "Event", "Cnt", "Handling", "Mchn_time", "Heatpress"}


@dataclass(frozen=True)
class MachineHint:
    """Best-effort machine metadata parsed from topic or JSON payload without mutating payload."""

    machine_id: Optional[str] = None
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

    def extract_machine_hint(self, source_topic: str, payload: bytes) -> MachineHint:
        """Inspect topic segments and JSON payload for machine ID and optional numeric fields."""
        machine_id: Optional[str] = None
        metrics: Dict[str, float] = {}

        parts = [p for p in source_topic.strip().split("/") if p]
        for part in parts:
            for tracked in self.tracked_machines:
                if part.lower() == tracked.lower():
                    machine_id = tracked
                    break
            if machine_id:
                break

        if not machine_id and parts and parts[0] not in _KNOWN_TOPIC_SEGMENTS:
            machine_id = parts[0]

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
                for key in _MACHINE_JSON_KEYS:
                    raw_val = parsed.get(key)
                    if isinstance(raw_val, str) and raw_val.strip():
                        val = raw_val.strip()
                        for tracked in self.tracked_machines:
                            if val.lower() == tracked.lower():
                                val = tracked
                                break
                        machine_id = val
                        break

            metric_aliases = {
                "sts": ("STS", "sts", "status", "online"),
                "count": ("count", "cnt", "CNT", "counter", "qty"),
                "temperature": ("temperature", "temp", "TEMP", "suhu"),
                "cycle_time": ("cycle_time", "mchn_time", "machine_time", "duration"),
                "handling_time": ("handling_time", "handling"),
            }
            for target_key, aliases in metric_aliases.items():
                for alias in aliases:
                    if alias in parsed:
                        num = _to_float(parsed[alias])
                        if num is not None:
                            metrics[target_key] = num
                            break

        return MachineHint(machine_id=machine_id, metrics=metrics)
