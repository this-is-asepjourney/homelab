"""Configuration loader for pt-mqtt-collector (.env + config/topics.yaml)."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import List

from dotenv import load_dotenv
import yaml

DEFAULT_TRACKED_MACHINES = [
    "SSE-03A",
    "LHZ-033",
    "AN-3015DP",
    "LHZ-034S",
    "WB013",
]

DEFAULT_SUBSCRIPTIONS = [
    "/SysCtrl",
    "SysCtrl",
    "+/SysCtrl",
    "/Event/Cnt",
    "Event/Cnt",
    "+/Event/Cnt",
    "/Event/Handling",
    "Event/Handling",
    "+/Event/Handling",
    "/Event/Mchn_time",
    "Event/Mchn_time",
    "+/Event/Mchn_time",
    "/Heatpress",
    "Heatpress",
    "+/Heatpress",
]

DEFAULT_EXCLUDE_PREFIXES = ["$SYS/", "company/pt/"]


@dataclass
class CollectorConfig:
    """Runtime settings for source/destination MQTT, topic routing, SQLite buffer, and metrics."""

    collector_id: str = "pt-mqtt-collector"

    # Source MQTT broker (PT local network)
    source_host: str = "10.109.25.97"
    source_port: int = 1883
    source_username: str = ""
    source_password: str = ""
    source_client_id: str = "pt-mqtt-collector-src"

    # Destination MQTT broker (Home Ubuntu server over Tailscale)
    dest_host: str = "100.78.113.53"
    dest_port: int = 1883
    dest_username: str = ""
    dest_password: str = ""
    dest_client_id: str = "pt-mqtt-collector-dst"

    # Forwarding & topic mapping
    qos: int = 1
    topic_prefix: str = "company/pt"
    preserve_payload: bool = True
    subscriptions: List[str] = field(default_factory=lambda: list(DEFAULT_SUBSCRIPTIONS))
    exclude_prefixes: List[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_PREFIXES))
    tracked_machines: List[str] = field(default_factory=lambda: list(DEFAULT_TRACKED_MACHINES))

    # Persistent SQLite queue
    buffer_db_path: str = "/app/data/collector.db"
    buffer_max_messages: int = 100000
    buffer_flush_batch_size: int = 100
    buffer_flush_interval_sec: float = 2.0

    # Health, heartbeat & metrics
    status_publish_interval_sec: float = 15.0
    machine_offline_timeout_sec: float = 120.0
    metrics_http_port: int = 9108
    log_level: str = "INFO"


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return int(raw)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return float(raw)


def load_config(topics_path: str | None = None, env_file: str | None = None) -> CollectorConfig:
    """Load configuration from environment variables and topics.yaml."""
    if env_file and Path(env_file).exists():
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)

    cfg = CollectorConfig(
        collector_id=os.getenv("COLLECTOR_ID", "pt-mqtt-collector").strip() or "pt-mqtt-collector",
        source_host=os.getenv("SOURCE_MQTT_HOST", "10.109.25.97").strip(),
        source_port=_int_env("SOURCE_MQTT_PORT", 1883),
        source_username=os.getenv("SOURCE_MQTT_USERNAME", "").strip(),
        source_password=os.getenv("SOURCE_MQTT_PASSWORD", ""),
        source_client_id=os.getenv("SOURCE_CLIENT_ID", "pt-mqtt-collector-src").strip() or "pt-mqtt-collector-src",
        dest_host=os.getenv("DEST_MQTT_HOST", "100.78.113.53").strip(),
        dest_port=_int_env("DEST_MQTT_PORT", 1883),
        dest_username=os.getenv("DEST_MQTT_USERNAME", "").strip(),
        dest_password=os.getenv("DEST_MQTT_PASSWORD", ""),
        dest_client_id=os.getenv("DEST_CLIENT_ID", "pt-mqtt-collector-dst").strip() or "pt-mqtt-collector-dst",
        qos=max(0, min(2, _int_env("MQTT_QOS", 1))),
        topic_prefix=os.getenv("TOPIC_PREFIX", "company/pt").strip().strip("/") or "company/pt",
        buffer_db_path=os.getenv("BUFFER_DB_PATH", "/app/data/collector.db").strip() or "/app/data/collector.db",
        buffer_max_messages=max(1, _int_env("BUFFER_MAX_MESSAGES", 100000)),
        buffer_flush_batch_size=max(1, _int_env("BUFFER_FLUSH_BATCH_SIZE", 100)),
        buffer_flush_interval_sec=max(0.2, _float_env("BUFFER_FLUSH_INTERVAL_SEC", 2.0)),
        status_publish_interval_sec=max(1.0, _float_env("STATUS_PUBLISH_INTERVAL_SEC", 15.0)),
        machine_offline_timeout_sec=max(5.0, _float_env("MACHINE_OFFLINE_TIMEOUT_SEC", 120.0)),
        metrics_http_port=_int_env("METRICS_HTTP_PORT", 9108),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )

    resolved_topics_path = Path(
        topics_path or os.getenv("TOPICS_CONFIG_PATH", "/app/config/topics.yaml")
    )
    if resolved_topics_path.exists():
        raw_yaml = yaml.safe_load(resolved_topics_path.read_text(encoding="utf-8")) or {}
        if isinstance(raw_yaml, dict):
            yaml_prefix = str(raw_yaml.get("prefix") or "").strip().strip("/")
            if yaml_prefix and not os.getenv("TOPIC_PREFIX"):
                cfg.topic_prefix = yaml_prefix
            if "preserve_payload" in raw_yaml:
                cfg.preserve_payload = bool(raw_yaml["preserve_payload"])
            if isinstance(raw_yaml.get("subscriptions"), list) and raw_yaml["subscriptions"]:
                cfg.subscriptions = [str(s).strip() for s in raw_yaml["subscriptions"] if str(s).strip()]
            if isinstance(raw_yaml.get("exclude_prefixes"), list):
                cfg.exclude_prefixes = [str(p).strip() for p in raw_yaml["exclude_prefixes"] if str(p).strip()]
            if isinstance(raw_yaml.get("tracked_machines"), list) and raw_yaml["tracked_machines"]:
                cfg.tracked_machines = [str(m).strip() for m in raw_yaml["tracked_machines"] if str(m).strip()]

    return cfg
