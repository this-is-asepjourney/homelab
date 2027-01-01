import json
import os
from pathlib import Path
from typing import Any, Dict


class Settings:
    """Centralized configuration for Aaron Core v4.0 (NOC Command Center, Deploy Hub, ChatOps, Incident Brain & Device Twin)."""

    def __init__(self) -> None:
        self.app_name: str = "Aaron Core"
        self.version: str = "4.0.0"
        self.port: int = int(os.getenv("AARON_PORT", "8090"))
        self.tz: str = os.getenv("TZ", "Asia/Jakarta")
        self.server_lan_ip: str = os.getenv("SERVER_LAN_IP", "192.168.25.105")
        self.server_ts_ip: str = os.getenv("SERVER_TS_IP", "100.78.113.53")
        self.cloudflare_domain: str = os.getenv("CLOUDFLARE_DOMAIN", "homelabfa.online")

        # Security / Auth (Tahap 1 & Hardening)
        self.auth_enabled: bool = os.getenv("AARON_AUTH_ENABLED", "true").lower() == "true"
        self.admin_user: str = os.getenv("AARON_ADMIN_USER", "admin")
        self.admin_password: str = os.getenv("AARON_ADMIN_PASSWORD", "aaron123")
        self.api_key: str = os.getenv("AARON_API_KEY", "aaron-homelab-key-2026")
        self.secret_key: str = os.getenv("AARON_SECRET_KEY", "aaron-core-hmac-secret-2026")
        self.cookie_secure: bool = os.getenv("AARON_COOKIE_SECURE", "false").lower() == "true"
        raw_cs = os.getenv("AARON_COOKIE_SECURE", "auto").strip().lower()
        if raw_cs == "always":
            self.cookie_secure_mode: str = "always"
        elif raw_cs in ("false", "0", "off", "no"):
            self.cookie_secure_mode = "false"
        else:
            # "auto", "true", "1", "yes" -> Secure=True on HTTPS requests, False on plain LAN HTTP
            self.cookie_secure_mode = "auto"
        self.login_max_attempts: int = int(os.getenv("AARON_LOGIN_MAX_ATTEMPTS", "5"))
        self.login_window_sec: int = int(os.getenv("AARON_LOGIN_WINDOW_SEC", "60"))
        raw_cors = os.getenv("AARON_CORS_ORIGINS", "").strip()
        if raw_cors:
            self.cors_origins = [o.strip() for o in raw_cors.split(",") if o.strip()]
        else:
            self.cors_origins = [
                f"https://aaron.{self.cloudflare_domain}",
                f"https://{self.cloudflare_domain}",
                f"http://aaron.homelab",
                f"http://{self.server_lan_ip}:{self.port}",
                f"http://{self.server_ts_ip}:{self.port}",
                f"http://localhost:{self.port}",
                f"http://127.0.0.1:{self.port}",
            ]

        # Cloudflare DNS & Tunnel Management
        self.cloudflare_tunnel_token: str = os.getenv("CLOUDFLARE_TUNNEL_TOKEN", "").strip()
        self.cloudflare_api_token: str = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()

        # Backup & Retention Scheduler (Tahap 1 & 3)
        self.backup_enabled: bool = os.getenv("AARON_BACKUP_ENABLED", "true").lower() == "true"
        self.backup_interval_hours: int = int(os.getenv("AARON_BACKUP_INTERVAL_HOURS", "24"))
        self.backup_retention: int = int(os.getenv("AARON_BACKUP_RETENTION", "7"))
        self.mqtt_retention_days: int = int(os.getenv("AARON_MQTT_RETENTION_DAYS", "30"))

        # Docker Engine Control (Tahap 2 & v3.0 Exec/Reload)
        self.docker_socket: str = os.getenv("AARON_DOCKER_SOCKET", "/var/run/docker.sock")
        self.docker_host: str = os.getenv("AARON_DOCKER_HOST", "")
        self.router_container_name: str = os.getenv("AARON_ROUTER_CONTAINER", "homelab_router")

        # PostgreSQL & Connection Pooling (v3.0)
        self.pg_host: str = os.getenv("POSTGRES_HOST", "postgres")
        self.pg_port: int = int(os.getenv("POSTGRES_PORT", "5432"))
        self.pg_user: str = os.getenv("POSTGRES_USER", "fadb")
        self.pg_password: str = os.getenv("POSTGRES_PASSWORD", "wokeh123")
        self.pg_db: str = os.getenv("AARON_DB_NAME", "aaron_core")
        self.pg_pool_min: int = max(1, int(os.getenv("AARON_PG_POOL_MIN", "1")))
        self.pg_pool_max: int = max(2, int(os.getenv("AARON_PG_POOL_MAX", "4")))
        self.probe_concurrency: int = max(1, min(12, int(os.getenv("AARON_PROBE_CONCURRENCY", "4"))))
        self.docker_event_min_interval_sec: float = max(3.0, float(os.getenv("AARON_DOCKER_EVENT_COOLDOWN", "12.0")))

        # Eternal IoT Database (PostgreSQL eternal_iot + SQLite fallback)
        self.eternal_pg_db: str = os.getenv("IOT_POSTGRES_DB", "eternal_iot")
        self.eternal_telemetry_retention_days: int = int(os.getenv("ETERNAL_TELEMETRY_RETENTION_DAYS", "90"))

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

        # Observability, Telemetry, Efficiency & PLN Power Cost (v3.0 - v3.5)
        self.prometheus_url: str = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
        self.nodered_url: str = os.getenv("NODERED_URL", "http://nodered:1880")
        self.prometheus_cache_ttl_sec: int = max(5, int(os.getenv("AARON_PROM_CACHE_TTL", "15")))
        self.pln_tariff_idr: float = float(os.getenv("AARON_PLN_TARIFF_IDR", "1444.70"))
        self.power_base_watts: float = float(os.getenv("AARON_POWER_BASE_WATTS", "12.0"))
        self.efficiency_mode: str = os.getenv("AARON_EFFICIENCY_MODE", "auto").strip().lower()
        self.mqtt_batch_size: int = max(1, int(os.getenv("AARON_MQTT_BATCH_SIZE", "25")))
        self.mqtt_flush_interval_sec: float = max(0.5, float(os.getenv("AARON_MQTT_FLUSH_SEC", "2.0")))
        self.mqtt_dedup_window_sec: float = max(0.0, float(os.getenv("AARON_MQTT_DEDUP_SEC", "0.0")))

        # Storage, Legacy & Routing paths (Tahap 2 auto-routing)
        default_root = Path(__file__).resolve().parents[2]
        self.homelab_root: Path = Path(os.getenv("AARON_HOMELAB_ROOT", str(default_root)))
        self.deploy_script_path: Path = Path(
            os.getenv("AARON_DEPLOY_SCRIPT", str(self.homelab_root / "scripts" / "safe-deploy.sh"))
        )
        self.telegram_bot_enabled: bool = os.getenv("AARON_TELEGRAM_BOT_ENABLED", "false").lower() == "true"
        self.telegram_poll_interval_sec: int = max(3, int(os.getenv("AARON_TELEGRAM_POLL_SEC", "6")))
        self.metric_history_retention_days: int = max(1, int(os.getenv("AARON_METRIC_HISTORY_DAYS", "7")))
        self.iot_stale_minutes: int = max(5, int(os.getenv("AARON_IOT_STALE_MIN", "15")))
        self.iot_offline_minutes: int = max(10, int(os.getenv("AARON_IOT_OFFLINE_MIN", "60")))
        self.storage_dir: Path = Path(os.getenv("AARON_STORAGE_DIR", str(default_root / "storage")))
        self.legacy_psm_db: Path = Path(os.getenv("AARON_LEGACY_PSM_DB", str(default_root / "psm.db")))
        self.routes_json_path: Path = Path(
            os.getenv("AARON_ROUTES_JSON", str(default_root / "cloudflared" / "routes.json"))
        )
        self.router_projects_dir: Path = Path(
            os.getenv("AARON_ROUTER_PROJECTS_DIR", str(default_root / "router" / "conf.d" / "projects"))
        )
        self.dns_hosts_path: Path = Path(
            os.getenv("AARON_DNS_HOSTS_PATH", str(default_root / "dns" / "homelab.hosts"))
        )
        self.fallback_sqlite_path: Path = Path(
            os.getenv("AARON_FALLBACK_SQLITE", str(self.storage_dir / "aaron_core_local.db"))
        )
        self.eternal_fallback_sqlite_path: Path = Path(
            os.getenv("AARON_ETERNAL_SQLITE", str(self.storage_dir / "eternal_iot_local.db"))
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
