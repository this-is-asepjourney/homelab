"""Topic filtering, prefix mapping, and ESP32/Industrial IoT payload parsing."""

from dataclasses import dataclass, field
import json
import re
from typing import Dict, Iterable, List, Optional

_PLACEHOLDER_IDS = {"", "-", "--", "---", "0-0", "unknown", "none", "null", "n/a", "na"}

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
)
_MAC_JSON_KEYS = ("IOT_MAC", "MAC", "mac")

_KNOWN_TOPIC_SEGMENTS_LOWER = {
    "sysctrl",
    "event",
    "cnt",
    "handling",
    "mchn_time",
    "teaching",
    "heatpress",
    "nonsewing",
    "data",
    "telemetry",
    "status",
    "iot",
}

_CLOCK_AND_SKIP_KEYS = {
    "YEAR",
    "MON",
    "DAY",
    "HOUR",
    "MIN",
    "SEC",
    "TYPE",
    "UID",
    "MCID",
    "mcid",
    "IOT_MAC",
    "AP_MAC",
    "IOT_SPPL_CD",
    "IOT_MODEL",
    "MCIP",
    "VER",
    "STS",
    "PROCESSID",
    "PROCESS_ID",
    "MAC",
    "mac",
    "DATA",
    "PV",
    "SV",
    "CUR_CYCLE",
    "SUM_CYCLE",
    "POW_TIME",
    "MOTO_TIME",
    "ACT_TIME",
    "SUM_STI",
    "HANDLING_TIME",
}

_METADATA_ALIASES = {
    "model": ("IOT_MODEL", "model", "machine_model", "type"),
    "ip": ("MCIP", "ip", "ip_addr", "ip_address"),
    "firmware": ("VER", "ver", "fw", "firmware", "version"),
    "supplier": ("IOT_SPPL_CD", "supplier", "vendor"),
    "process_id": ("PROCESSID", "PROCESS_ID", "process_id"),
    "ap_mac": ("AP_MAC", "ap_mac"),
}

_RESERVED_METRIC_KEYS = {
    "online",
    "messages_total",
    "last_seen_ts",
    "last_seen_age_sec",
}


@dataclass(frozen=True)
class MachineHint:
    """Best-effort machine identity, MAC correlation, metadata, and metrics from a PT packet."""

    machine_id: Optional[str] = None
    mac: Optional[str] = None
    explicit_sts: Optional[float] = None
    is_cycle_event: bool = False
    metadata: Dict[str, str] = field(default_factory=dict)
    metrics: Dict[str, float] = field(default_factory=dict)


def normalize_mac(raw_mac: object) -> Optional[str]:
    """Normalize MAC strings like `aa:bb:cc:dd:ee:ff` to uppercase."""
    if not isinstance(raw_mac, str):
        return None
    cleaned = raw_mac.strip().upper()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_IDS:
        return None
    return cleaned[:32]


def _is_valid_id(val: object) -> Optional[str]:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if cleaned.lower() in _PLACEHOLDER_IDS:
        return None
    return cleaned[:64]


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
        """Parse ESP32 & industrial IoT topic/JSON without modifying forwarded payload."""
        machine_id: Optional[str] = None
        mac: Optional[str] = None
        explicit_sts: Optional[float] = None
        metadata: Dict[str, str] = {}
        metrics: Dict[str, float] = {}

        parts = [p for p in source_topic.strip().split("/") if p]
        topic_lower = source_topic.strip().lower()
        is_cycle_event = "event/cnt" in topic_lower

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
            for mac_key in _MAC_JSON_KEYS:
                mac = normalize_mac(parsed.get(mac_key))
                if mac:
                    metadata["mac"] = mac
                    break

            if not machine_id:
                for key in _PRIMARY_MACHINE_JSON_KEYS:
                    valid = _is_valid_id(parsed.get(key))
                    if valid:
                        machine_id = self._normalize_tracked_name(valid)
                        break

            for meta_key, aliases in _METADATA_ALIASES.items():
                for alias in aliases:
                    raw_val = parsed.get(alias)
                    if raw_val is not None:
                        val_str = str(raw_val).strip()
                        if val_str and val_str != "-":
                            metadata[meta_key] = val_str[:64]
                            break

            # /SysCtrl status (ON / OFF LWT)
            for sts_key in ("STS", "sts"):
                if sts_key in parsed:
                    sts_num = _to_float(parsed[sts_key])
                    if sts_num is not None:
                        explicit_sts = 1.0 if sts_num > 0 else 0.0
                        metrics["sts"] = explicit_sts
                    break

            # /Event/Cnt exact fields
            for src_key, dst_key in (
                ("CUR_CYCLE", "cur_cycle"),
                ("SUM_CYCLE", "sum_cycle"),
            ):
                if src_key in parsed:
                    val = _to_float(parsed[src_key])
                    if val is not None:
                        metrics[dst_key] = val

            # /HeatPress/NonSewing/Data exact fields (PV vs SV)
            pv_val = _to_float(parsed["PV"]) if "PV" in parsed else None
            sv_val = _to_float(parsed["SV"]) if "SV" in parsed else None
            if pv_val is not None:
                metrics["temp_pv"] = pv_val
            if sv_val is not None:
                metrics["temp_sv"] = sv_val
            if pv_val is not None and sv_val is not None:
                metrics["temp_diff"] = round(pv_val - sv_val, 2)

            # /Event/Mchn_time exact fields
            for src_key, dst_key in (
                ("POW_TIME", "pow_time_sec"),
                ("MOTO_TIME", "moto_time_sec"),
                ("ACT_TIME", "act_time_sec"),
                ("SUM_STI", "sum_sti"),
            ):
                if src_key in parsed:
                    val = _to_float(parsed[src_key])
                    if val is not None:
                        metrics[dst_key] = val
            if metrics.get("pow_time_sec", 0.0) > 0 and "act_time_sec" in metrics:
                metrics["utilization_pct"] = round(
                    min(100.0, (metrics["act_time_sec"] / metrics["pow_time_sec"]) * 100.0),
                    1,
                )

            # /Event/Handling exact field
            if "HANDLING_TIME" in parsed:
                val = _to_float(parsed["HANDLING_TIME"])
                if val is not None:
                    metrics["handling_time_sec"] = val

            # /Event/Teaching DATA array [{"SEQ_NAME":"STI","SEQ_VALUE":1}, ...]
            if "DATA" in parsed:
                raw_data = parsed["DATA"]
                if isinstance(raw_data, list):
                    for item in raw_data:
                        if not isinstance(item, dict):
                            continue
                        seq_name = str(item.get("SEQ_NAME") or "").strip().upper()
                        seq_val = _to_float(item.get("SEQ_VALUE"))
                        if seq_val is None:
                            continue
                        if seq_name == "STI":
                            metrics["teach_sti"] = seq_val
                        elif seq_name == "TRI":
                            metrics["teach_tri"] = seq_val
                        elif seq_name == "DLY":
                            metrics["teach_dly"] = seq_val
                else:
                    cycle_ms = _to_float(raw_data)
                    if cycle_ms is not None:
                        metrics["cycle_data_ms"] = cycle_ms

            # Generic fallback for other PT machine JSON numeric fields
            for raw_key, raw_val in parsed.items():
                if raw_key in _CLOCK_AND_SKIP_KEYS or isinstance(raw_val, (dict, list, bool)):
                    continue
                if isinstance(raw_val, (int, float)):
                    safe_key = _sanitize_metric_key(str(raw_key))
                    if safe_key and safe_key not in metrics and safe_key not in _RESERVED_METRIC_KEYS:
                        metrics[safe_key] = float(raw_val)

        if not machine_id and parts:
            non_generic = [p for p in parts if p.lower() not in _KNOWN_TOPIC_SEGMENTS_LOWER]
            if non_generic:
                machine_id = self._normalize_tracked_name(non_generic[-1])

        return MachineHint(
            machine_id=machine_id,
            mac=mac,
            explicit_sts=explicit_sts,
            is_cycle_event=is_cycle_event,
            metadata=metadata,
            metrics=metrics,
        )
