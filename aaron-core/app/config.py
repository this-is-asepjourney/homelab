import json
import os
from pathlib import Path
from typing import Any, Dict


class Settings:
    """Centralized configuration for Aaron Core."""

    def __init__(self) -> None:
        self.app_name: str = "Aaron Core"
        self.version: str = "1.0.0"
        self.port: int = int(os.getenv("AARON_PORT", "8090"))
        self.tz: str = os.getenv("TZ", "Asia/Jakarta")
        self.server_lan_ip: str = os.getenv("SERVER_LAN_IP", "192.168.25.105")
        self.server_ts_ip: str = os.getenv("SERVER_TS_IP", "100.78.113.53")
        self.cloudflare_domain: str = os.getenv("CLOUDFLARE_DOMAIN", "homelabfa.com")

        # PostgreSQL
        self.pg_host: str = os.getenv("POSTGRES_HOST", "postgres")
        self.pg_port: int = int(os.getenv("POSTGRES_PORT", "5432"))
        self.pg_user: str = os.getenv("POSTGRES_USER", "fadb")
        self.pg_password: str = os.getenv("POSTGRES_PASSWORD", "wokeh123")
        self.pg_db: str = os.getenv("AARON_DB_NAME", "aaron_core")

        # MySQL
        self.mysql_host: str = os.getenv("MYSQL_HOST", "mysql")
        self.mysql_port: int = int(os.getenv("MYSQL_PORT", "3306"))
        self.mysql_user: str = os.getenv("MYSQL_USER", "fadb")
        self.mysql_password: str = os.getenv("MYSQL_PASSWORD", "wokeh123")
        self.mysql_root_password: str = os.getenv("MYSQL_ROOT_PASSWORD", "")
        self.mysql_db: str = os.getenv("MYSQL_DATABASE", "fadb")

        # Redis
        self.redis_host: str = os.getenv("REDIS_HOST", "redis")
        self.redis_port: int = int(os.getenv("REDIS_PORT", "6379"))

        # MinIO / Silo S3
        self.minio_endpoint: str = os.getenv("MINIO_ENDPOINT", "minio:9000")
        self.minio_access_key: str = os.getenv("MINIO_ROOT_USER", "admin")
        self.minio_secret_key: str = os.getenv("MINIO_ROOT_PASSWORD", "admin12345")
        self.minio_secure: bool = os.getenv("MINIO_SECURE", "false").lower() == "true"

        # MQTT (Mosquitto)
        self.mqtt_host: str = os.getenv("MQTT_BROKER_HOST", "mosquitto")
        self.mqtt_port: int = int(os.getenv("MQTT_BROKER_PORT", "1883"))
        self.mqtt_user: str = os.getenv("MQTT_USERNAME", "useriot")
        self.mqtt_password: str = os.getenv("MQTT_PASSWORD", "25022002")
        self.mqtt_enabled: bool = os.getenv("AARON_MQTT_ENABLED", "true").lower() == "true"

        # Observability & Node-RED
        self.prometheus_url: str = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
        self.nodered_url: str = os.getenv("NODERED_URL", "http://nodered:1880")

        # Storage & Legacy paths
        default_root = Path(__file__).resolve().parents[2]
        self.storage_dir: Path = Path(os.getenv("AARON_STORAGE_DIR", str(default_root / "storage")))
        self.legacy_psm_db: Path = Path(os.getenv("AARON_LEGACY_PSM_DB", str(default_root / "psm.db")))
        self.routes_json_path: Path = Path(
            os.getenv("AARON_ROUTES_JSON", str(default_root / "cloudflared" / "routes.json"))
        )
        self.fallback_sqlite_path: Path = Path(
            os.getenv("AARON_FALLBACK_SQLITE", str(self.storage_dir / "aaron_core_local.db"))
        )

    def read_storage_json(self, rel_path: str, default: Any = None) -> Any:
        target = self.storage_dir / rel_path
        if not target.exists():
            return default if default is not None else {}
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return default if default is not None else {}

    def write_storage_json(self, rel_path: str, payload: Dict[str, Any]) -> Path:
        target = self.storage_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return target


settings = Settings()
