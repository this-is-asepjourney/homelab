import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import settings

logger = logging.getLogger("aaron.db")

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:
    psycopg2 = None  # type: ignore
    ThreadedConnectionPool = None  # type: ignore

try:
    import pymysql
except ImportError:
    pymysql = None  # type: ignore

try:
    import redis as redis_lib
except ImportError:
    redis_lib = None  # type: ignore


SAFE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")

SEED_SERVICES: List[Dict[str, Any]] = [
    {"slug": "aaron-core", "name": "Aaron Core", "category": "orchestrator", "description": "Sang Jenius sistem penghubung semua komponen, database, storage & event homelab", "internal_url": "http://aaron-core:8090", "local_domain": "aaron.homelab", "public_domain": "aaron.homelabfa.online", "port": 8090, "protocol": "http", "health_endpoint": "http://aaron-core:8090/api/health", "container_name": "aaron-core", "managed_by": "docker-compose"},
    {"slug": "postgres", "name": "PostgreSQL 16", "category": "core-db", "description": "Database relasional utama (aaron_core, eternal_iot, nextcloud, pap_core, psm, fadb)", "internal_url": "postgres:5432", "local_domain": "", "public_domain": "", "port": 5432, "protocol": "tcp", "health_endpoint": "", "container_name": "postgres", "managed_by": "docker-compose"},
    {"slug": "mysql", "name": "MySQL 8.4", "category": "core-db", "description": "Database relasional aplikasi web (fadb)", "internal_url": "mysql:3306", "local_domain": "", "public_domain": "", "port": 3306, "protocol": "tcp", "health_endpoint": "", "container_name": "mysql", "managed_by": "docker-compose"},
    {"slug": "redis", "name": "Redis 7", "category": "core-db", "description": "In-memory cache, session store & Aaron live event bus", "internal_url": "redis:6379", "local_domain": "", "public_domain": "", "port": 6379, "protocol": "tcp", "health_endpoint": "", "container_name": "redis", "managed_by": "docker-compose"},
    {"slug": "minio", "name": "MinIO / Silo S3", "category": "storage", "description": "Object storage S3 terpusat (aaron-core, backups, images, stock-umkm, homelab-storage)", "internal_url": "http://minio:9000", "local_domain": "minio.homelab", "public_domain": "minio.homelabfa.online", "port": 9000, "protocol": "http", "health_endpoint": "http://minio:9000/minio/health/live", "container_name": "minio", "managed_by": "docker-compose"},
    {"slug": "nextcloud", "name": "Nextcloud", "category": "storage", "description": "Personal cloud drive & kolaborasi file", "internal_url": "http://nextcloud:80", "local_domain": "nextcloud.homelab", "public_domain": "cloud.homelabfa.online", "port": 8085, "protocol": "http", "health_endpoint": "http://nextcloud:80/status.php", "container_name": "nextcloud", "managed_by": "docker-compose"},
    {"slug": "mosquitto", "name": "Eclipse Mosquitto", "category": "iot", "description": "MQTT Broker utama untuk Eternal IoT & PT Industrial Collector", "internal_url": "mosquitto:1883", "local_domain": "", "public_domain": "", "port": 1883, "protocol": "tcp", "health_endpoint": "", "container_name": "mosquitto", "managed_by": "docker-compose"},
    {"slug": "telegraf", "name": "Telegraf Agent", "category": "iot", "description": "MQTT-to-Prometheus telemetry collector", "internal_url": "http://telegraf:9273", "local_domain": "", "public_domain": "", "port": 9273, "protocol": "http", "health_endpoint": "http://telegraf:9273/metrics", "container_name": "telegraf", "managed_by": "docker-compose"},
    {"slug": "nodered", "name": "Node-RED & IoT Dashboards", "category": "iot", "description": "Flow automation, Eternal IoT & PT Industrial dashboards", "internal_url": "http://nodered:1880", "local_domain": "nodered.homelab", "public_domain": "nodered.homelabfa.online", "port": 1880, "protocol": "http", "health_endpoint": "http://nodered:1880/api/dash/health", "container_name": "nodered", "managed_by": "docker-compose"},
    {"slug": "prometheus", "name": "Prometheus", "category": "observability", "description": "Time-series metrics engine untuk server, container & IoT", "internal_url": "http://prometheus:9090", "local_domain": "prometheus.homelab", "public_domain": "prom.homelabfa.online", "port": 9090, "protocol": "http", "health_endpoint": "http://prometheus:9090/-/healthy", "container_name": "prometheus", "managed_by": "docker-compose"},
    {"slug": "node-exporter", "name": "Node Exporter", "category": "observability", "description": "Linux host CPU, RAM, Disk & Network metrics", "internal_url": "http://node-exporter:9100", "local_domain": "", "public_domain": "", "port": 9100, "protocol": "http", "health_endpoint": "http://node-exporter:9100/metrics", "container_name": "node-exporter", "managed_by": "docker-compose"},
    {"slug": "rapl-exporter", "name": "RAPL Power Exporter", "category": "observability", "description": "Sensor konsumsi daya listrik CPU (Watt) untuk kalkulasi PLN", "internal_url": "http://rapl-exporter:9112", "local_domain": "", "public_domain": "", "port": 9112, "protocol": "http", "health_endpoint": "http://rapl-exporter:9112/metrics", "container_name": "rapl-exporter", "managed_by": "docker-compose"},
    {"slug": "cadvisor", "name": "cAdvisor", "category": "observability", "description": "Monitoring resource Docker containers", "internal_url": "http://cadvisor:8080", "local_domain": "cadvisor.homelab", "public_domain": "cadvisor.homelabfa.online", "port": 8081, "protocol": "http", "health_endpoint": "http://cadvisor:8080/healthz", "container_name": "cadvisor", "managed_by": "docker-compose"},
    {"slug": "uptime-kuma", "name": "Uptime Kuma", "category": "observability", "description": "Status page & uptime monitoring", "internal_url": "http://uptime-kuma:3001", "local_domain": "kuma.homelab", "public_domain": "status.homelabfa.online", "port": 3001, "protocol": "http", "health_endpoint": "http://uptime-kuma:3001", "container_name": "uptime-kuma", "managed_by": "docker-compose"},
    {"slug": "homelab-router", "name": "Nginx Homelab Router", "category": "ingress", "description": "Reverse proxy LAN & Tailscale (*.homelab)", "internal_url": "http://homelab-router:80", "local_domain": "homelab", "public_domain": "router.homelabfa.online", "port": 8088, "protocol": "http", "health_endpoint": "http://homelab-router:80", "container_name": "homelab_router", "managed_by": "docker-compose"},
    {"slug": "homelab-dns", "name": "CoreDNS Local DNS", "category": "ingress", "description": "Local DNS resolver untuk domain *.homelab", "internal_url": "homelab-dns:53", "local_domain": "", "public_domain": "", "port": 53, "protocol": "udp", "health_endpoint": "", "container_name": "homelab_dns", "managed_by": "docker-compose"},
    {"slug": "cloudflared", "name": "Cloudflare Tunnel", "category": "ingress", "description": "Zero-Trust public ingress untuk *.homelabfa.online", "internal_url": "", "local_domain": "", "public_domain": "homelabfa.online", "port": 0, "protocol": "tunnel", "health_endpoint": "", "container_name": "cloudflared", "managed_by": "docker-compose"},
    {"slug": "financial-app", "name": "Financial App", "category": "web-app", "description": "Aplikasi manajemen keuangan pribadi", "internal_url": "http://host.docker.internal:3100", "local_domain": "financial-app.homelab", "public_domain": "finance.homelabfa.online", "port": 3100, "protocol": "http", "health_endpoint": "http://host.docker.internal:3100", "container_name": "", "managed_by": "host"},
    {"slug": "stock-umkm", "name": "Stock UMKM", "category": "web-app", "description": "Aplikasi inventaris & stok UMKM (terhubung MinIO stock-umkm)", "internal_url": "http://host.docker.internal:3101", "local_domain": "stock-umkm.homelab", "public_domain": "stock.homelabfa.online", "port": 3101, "protocol": "http", "health_endpoint": "http://host.docker.internal:3101", "container_name": "", "managed_by": "host"},
    {"slug": "archflow", "name": "ArchFlow", "category": "web-app", "description": "Aplikasi workflow & arsitektur sistem", "internal_url": "http://host.docker.internal:3103", "local_domain": "archflow.homelab", "public_domain": "archflow.homelabfa.online", "port": 3103, "protocol": "http", "health_endpoint": "http://host.docker.internal:3103", "container_name": "", "managed_by": "host"},
    {"slug": "iot-device-registry", "name": "IoT Device Registry", "category": "web-app", "description": "Registry perangkat IoT & integrasi Eternal", "internal_url": "http://host.docker.internal:3104", "local_domain": "", "public_domain": "iot.homelabfa.online", "port": 3104, "protocol": "http", "health_endpoint": "http://host.docker.internal:3104", "container_name": "", "managed_by": "host"},
    {"slug": "tio-dashboard", "name": "TIO Dashboard", "category": "web-app", "description": "Frontend dashboard TIO", "internal_url": "http://host.docker.internal:3010", "local_domain": "", "public_domain": "tio.homelabfa.online", "port": 3010, "protocol": "http", "health_endpoint": "http://host.docker.internal:3010", "container_name": "", "managed_by": "host"},
    {"slug": "tio-api", "name": "TIO Backend API", "category": "web-app", "description": "Backend API service TIO", "internal_url": "http://host.docker.internal:8010", "local_domain": "", "public_domain": "tio-api.homelabfa.online", "port": 8010, "protocol": "http", "health_endpoint": "http://host.docker.internal:8010", "container_name": "", "managed_by": "host"},
    {"slug": "dozzle", "name": "Dozzle Logs", "category": "observability", "description": "Real-time Docker container log viewer", "internal_url": "http://dozzle:8080", "local_domain": "dozzle.homelab", "public_domain": "logs.homelabfa.online", "port": 8095, "protocol": "http", "health_endpoint": "http://dozzle:8080", "container_name": "dozzle", "managed_by": "docker-compose"},
    {"slug": "atlaspedia", "name": "AtlasPedia", "category": "web-app", "description": "AtlasPedia Framework Web App", "internal_url": "http://host.docker.internal:3105", "local_domain": "atlaspedia.homelab", "public_domain": "atlaspedia.homelabfa.online", "port": 3105, "protocol": "http", "health_endpoint": "http://host.docker.internal:3105", "container_name": "atlaspedia-web", "managed_by": "docker"},
    {"slug": "adminer", "name": "Adminer DB GUI", "category": "core-db", "description": "Lightweight database management GUI (PostgreSQL & MySQL)", "internal_url": "http://adminer:8080", "local_domain": "adminer.homelab", "public_domain": "adminer.homelabfa.online", "port": 8082, "protocol": "http", "health_endpoint": "http://adminer:8080", "container_name": "adminer", "managed_by": "docker-compose"},
    {"slug": "syncthing", "name": "Syncthing File Sync", "category": "storage", "description": "Continuous peer-to-peer file synchronization", "internal_url": "http://syncthing:8384", "local_domain": "syncthing.homelab", "public_domain": "syncthing.homelabfa.online", "port": 8384, "protocol": "http", "health_endpoint": "http://syncthing:8384/rest/noauth/health", "container_name": "syncthing", "managed_by": "docker-compose"},
    {"slug": "coolify", "name": "Coolify Platform", "category": "web-app", "description": "Self-hosted PaaS deployment platform", "internal_url": "http://host.docker.internal:8000", "local_domain": "", "public_domain": "coolify.homelabfa.online", "port": 8000, "protocol": "http", "health_endpoint": "http://host.docker.internal:8000", "container_name": "", "managed_by": "coolify"},
]

SEED_PROJECTS: List[Dict[str, Any]] = [
    {"slug": "homelab-core", "name": "Homelab Core Infrastructure", "description": "Orkestrator utama, database, storage, DNS, router, dan observability homelab", "status": "active", "local_domain": "aaron.homelab", "public_domain": "aaron.homelabfa.online", "db_name": "aaron_core", "minio_bucket": "aaron-core", "mqtt_prefix": "", "service_slugs": ["aaron-core", "postgres", "mysql", "redis", "minio", "homelab-router", "homelab-dns", "prometheus", "uptime-kuma", "dozzle"]},
    {"slug": "eternal-iot", "name": "Eternal IoT Platform", "description": "Pipeline telemetry MQTT, Node-RED dashboard, dan monitoring perangkat Eternal", "status": "active", "local_domain": "nodered.homelab", "public_domain": "nodered.homelabfa.online", "db_name": "eternal_iot", "minio_bucket": "homelab-storage", "mqtt_prefix": "/Eternal/#, /SysCtrl", "service_slugs": ["mosquitto", "telegraf", "nodered", "iot-device-registry"]},
    {"slug": "tio", "name": "TIO System", "description": "Backend API, worker, TimescaleDB, dan dashboard TIO", "status": "active", "local_domain": "", "public_domain": "tio.homelabfa.online", "db_name": "tio", "minio_bucket": "", "mqtt_prefix": "", "service_slugs": ["tio-dashboard", "tio-api"]},
    {"slug": "stock-umkm", "name": "Stock UMKM", "description": "Aplikasi inventaris & manajemen stok UMKM terhubung MinIO", "status": "active", "local_domain": "stock-umkm.homelab", "public_domain": "stock.homelabfa.online", "db_name": "fadb", "minio_bucket": "stock-umkm", "mqtt_prefix": "", "service_slugs": ["stock-umkm"]},
    {"slug": "financial-app", "name": "Financial App", "description": "Aplikasi manajemen keuangan pribadi", "status": "active", "local_domain": "financial-app.homelab", "public_domain": "finance.homelabfa.online", "db_name": "fadb", "minio_bucket": "", "mqtt_prefix": "", "service_slugs": ["financial-app"]},
    {"slug": "archflow", "name": "ArchFlow", "description": "Aplikasi workflow & arsitektur sistem", "status": "active", "local_domain": "archflow.homelab", "public_domain": "archflow.homelabfa.online", "db_name": "fadb", "minio_bucket": "", "mqtt_prefix": "", "service_slugs": ["archflow"]},
    {"slug": "atlaspedia", "name": "AtlasPedia Framework", "description": "AtlasPedia Framework Web App", "status": "active", "local_domain": "atlaspedia.homelab", "public_domain": "atlaspedia.homelabfa.online", "db_name": "", "minio_bucket": "", "mqtt_prefix": "", "service_slugs": ["atlaspedia"]},
]


class AaronDBManager:
    """Unified Database Manager owned by Aaron Core (PostgreSQL, MySQL, Redis, SQLite)."""

    def __init__(self) -> None:
        self.backend: str = "sqlite"
        self.pg_ready: bool = False
        self._pg_pool = None
        self._init_control_plane()

    # ------------------------------------------------------------------
    # Control-plane bootstrap (PostgreSQL primary with pool, SQLite fallback)
    # ------------------------------------------------------------------
    def _pg_connect(self, dbname: Optional[str] = None, autocommit: bool = False):
        if psycopg2 is None:
            raise RuntimeError("psycopg2 is not installed")
        conn = psycopg2.connect(
            host=settings.pg_host,
            port=settings.pg_port,
            user=settings.pg_user,
            password=settings.pg_password,
            dbname=dbname or settings.pg_db,
            connect_timeout=4,
        )
        conn.autocommit = autocommit
        return conn

    def _init_pg_pool(self) -> None:
        if ThreadedConnectionPool is None:
            return
        try:
            self._pg_pool = ThreadedConnectionPool(
                minconn=settings.pg_pool_min,
                maxconn=settings.pg_pool_max,
                host=settings.pg_host,
                port=settings.pg_port,
                user=settings.pg_user,
                password=settings.pg_password,
                dbname=settings.pg_db,
                connect_timeout=4,
            )
        except Exception as exc:
            logger.debug("PG pool init skipped: %s", exc)
            self._pg_pool = None

    @contextmanager
    def _pg_conn(self, autocommit: bool = False):
        if self._pg_pool is not None:
            conn = self._pg_pool.getconn()
            broken = False
            try:
                if not conn.closed and getattr(conn.info, "transaction_status", 0) != 0:
                    conn.rollback()
                conn.autocommit = autocommit
                yield conn
            except Exception as exc:
                if psycopg2 is not None and isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
                    broken = True
                elif not autocommit:
                    try:
                        conn.rollback()
                    except Exception:
                        broken = True
                raise
            finally:
                try:
                    self._pg_pool.putconn(conn, close=broken or bool(conn.closed))
                except Exception:
                    pass
            return
        conn = self._pg_connect(autocommit=autocommit)
        try:
            yield conn
        finally:
            conn.close()

    def _sqlite_connect(self) -> sqlite3.Connection:
        settings.fallback_sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(settings.fallback_sqlite_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_control_plane(self) -> None:
        # Try PostgreSQL first
        if psycopg2 is not None:
            try:
                # Ensure aaron_core database exists
                admin_conn = self._pg_connect(dbname="postgres", autocommit=True)
                try:
                    with admin_conn.cursor() as cur:
                        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (settings.pg_db,))
                        if not cur.fetchone():
                            cur.execute(f'CREATE DATABASE "{settings.pg_db}" OWNER "{settings.pg_user}"')
                finally:
                    admin_conn.close()

                conn = self._pg_connect(dbname=settings.pg_db, autocommit=True)
                try:
                    self._bootstrap_pg_schema(conn)
                finally:
                    conn.close()
                self._init_pg_pool()
                self.backend = "postgresql"
                self.pg_ready = True
                logger.info("Aaron Core control-plane connected to PostgreSQL (%s/%s, pool=%s)", settings.pg_host, settings.pg_db, "on" if self._pg_pool else "direct")
                return
            except Exception as exc:
                logger.warning("PostgreSQL unavailable (%s); using local SQLite control-plane fallback.", exc)

        # Fallback to local SQLite
        conn = self._sqlite_connect()
        try:
            self._bootstrap_sqlite_schema(conn)
        finally:
            conn.close()
        self.backend = "sqlite"
        self.pg_ready = False

    def _bootstrap_pg_schema(self, conn) -> None:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS aaron_services (
                    id SERIAL PRIMARY KEY,
                    slug VARCHAR(64) NOT NULL UNIQUE,
                    name VARCHAR(120) NOT NULL,
                    category VARCHAR(32) NOT NULL DEFAULT 'web-app',
                    description TEXT DEFAULT '',
                    internal_url VARCHAR(255) DEFAULT '',
                    local_domain VARCHAR(255) DEFAULT '',
                    public_domain VARCHAR(255) DEFAULT '',
                    port INT DEFAULT NULL,
                    protocol VARCHAR(24) DEFAULT 'http',
                    health_endpoint VARCHAR(255) DEFAULT '',
                    container_name VARCHAR(120) DEFAULT '',
                    managed_by VARCHAR(32) DEFAULT 'docker-compose',
                    status VARCHAR(24) DEFAULT 'unknown',
                    latency_ms REAL DEFAULT NULL,
                    is_enabled BOOLEAN DEFAULT TRUE,
                    metadata JSONB DEFAULT '{}'::jsonb,
                    last_checked_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS aaron_mqtt_logs (
                    id BIGSERIAL PRIMARY KEY,
                    source_group VARCHAR(32) NOT NULL DEFAULT 'general',
                    topic VARCHAR(255) NOT NULL,
                    device_id VARCHAR(128) DEFAULT '-',
                    event_type VARCHAR(64) DEFAULT 'telemetry',
                    payload_json JSONB DEFAULT NULL,
                    payload_raw TEXT DEFAULT '',
                    qos SMALLINT DEFAULT 0,
                    retained BOOLEAN DEFAULT FALSE,
                    received_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS aaron_storage_backups (
                    id SERIAL PRIMARY KEY,
                    backup_type VARCHAR(32) NOT NULL,
                    target_name VARCHAR(128) NOT NULL,
                    bucket_name VARCHAR(128) DEFAULT 'backups',
                    object_key VARCHAR(255) NOT NULL,
                    size_bytes BIGINT DEFAULT 0,
                    status VARCHAR(24) DEFAULT 'completed',
                    notes TEXT DEFAULT '',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS aaron_events (
                    id BIGSERIAL PRIMARY KEY,
                    level VARCHAR(16) NOT NULL DEFAULT 'info',
                    source VARCHAR(64) NOT NULL DEFAULT 'aaron-core',
                    event_type VARCHAR(64) NOT NULL,
                    message TEXT NOT NULL,
                    details JSONB DEFAULT '{}'::jsonb,
                    actor VARCHAR(64) DEFAULT 'system',
                    project_slug VARCHAR(64) DEFAULT '',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                ALTER TABLE aaron_events ADD COLUMN IF NOT EXISTS actor VARCHAR(64) DEFAULT 'system';
                ALTER TABLE aaron_events ADD COLUMN IF NOT EXISTS project_slug VARCHAR(64) DEFAULT '';
                CREATE INDEX IF NOT EXISTS idx_aaron_events_project_time ON aaron_events(project_slug, created_at DESC);
                CREATE TABLE IF NOT EXISTS aaron_users (
                    id SERIAL PRIMARY KEY,
                    username VARCHAR(64) NOT NULL UNIQUE,
                    display_name VARCHAR(120) DEFAULT '',
                    email VARCHAR(160) DEFAULT '',
                    password_hash TEXT NOT NULL,
                    role VARCHAR(24) NOT NULL DEFAULT 'developer',
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS aaron_projects (
                    id SERIAL PRIMARY KEY,
                    slug VARCHAR(64) NOT NULL UNIQUE,
                    name VARCHAR(120) NOT NULL,
                    description TEXT DEFAULT '',
                    status VARCHAR(24) NOT NULL DEFAULT 'active',
                    owner_username VARCHAR(64) DEFAULT 'admin',
                    repo_url VARCHAR(255) DEFAULT '',
                    docs_url VARCHAR(255) DEFAULT '',
                    local_domain VARCHAR(255) DEFAULT '',
                    public_domain VARCHAR(255) DEFAULT '',
                    db_name VARCHAR(128) DEFAULT '',
                    minio_bucket VARCHAR(128) DEFAULT '',
                    mqtt_prefix VARCHAR(128) DEFAULT '',
                    runbook_md TEXT DEFAULT '',
                    service_slugs JSONB DEFAULT '[]'::jsonb,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS aaron_project_members (
                    id SERIAL PRIMARY KEY,
                    project_slug VARCHAR(64) NOT NULL,
                    username VARCHAR(64) NOT NULL,
                    role VARCHAR(24) NOT NULL DEFAULT 'viewer',
                    added_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (project_slug, username)
                );
                CREATE TABLE IF NOT EXISTS aaron_api_keys (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(120) NOT NULL,
                    key_prefix VARCHAR(24) NOT NULL,
                    key_hash VARCHAR(128) NOT NULL UNIQUE,
                    project_slug VARCHAR(64) DEFAULT NULL,
                    role VARCHAR(24) NOT NULL DEFAULT 'developer',
                    created_by VARCHAR(64) DEFAULT 'admin',
                    is_active BOOLEAN DEFAULT TRUE,
                    last_used_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_aaron_api_keys_project ON aaron_api_keys(project_slug);
                CREATE TABLE IF NOT EXISTS aaron_rules (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(120) NOT NULL UNIQUE,
                    trigger_type VARCHAR(24) NOT NULL DEFAULT 'mqtt',
                    source_group VARCHAR(32) NOT NULL DEFAULT 'all',
                    topic_contains VARCHAR(128) DEFAULT '',
                    field_name VARCHAR(64) NOT NULL,
                    operator VARCHAR(16) NOT NULL DEFAULT '>',
                    threshold VARCHAR(128) NOT NULL,
                    action_notify BOOLEAN DEFAULT TRUE,
                    action_mqtt_topic VARCHAR(255) DEFAULT '',
                    action_mqtt_payload TEXT DEFAULT '',
                    action_webhook_url TEXT DEFAULT '',
                    action_restart_container VARCHAR(128) DEFAULT '',
                    quiet_hours VARCHAR(32) DEFAULT '',
                    cooldown_sec INT DEFAULT 300,
                    is_enabled BOOLEAN DEFAULT TRUE,
                    trigger_count INT DEFAULT 0,
                    last_triggered_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                ALTER TABLE aaron_rules ADD COLUMN IF NOT EXISTS trigger_type VARCHAR(24) NOT NULL DEFAULT 'mqtt';
                ALTER TABLE aaron_rules ADD COLUMN IF NOT EXISTS action_webhook_url TEXT DEFAULT '';
                ALTER TABLE aaron_rules ADD COLUMN IF NOT EXISTS action_restart_container VARCHAR(128) DEFAULT '';
                ALTER TABLE aaron_rules ADD COLUMN IF NOT EXISTS quiet_hours VARCHAR(32) DEFAULT '';
                INSERT INTO aaron_rules (name, source_group, topic_contains, field_name, operator, threshold, action_notify, cooldown_sec, is_enabled)
                VALUES
                  ('Eternal Suhu Tinggi (>35C)', 'eternal', '', 'temperature_c', '>', '35', TRUE, 300, TRUE),
                  ('Eternal Suhu DHT11 Tinggi (>35C)', 'eternal', '/Eternal/suhu', 'suhu', '>', '35', TRUE, 300, TRUE),
                  ('Eternal Chip Temp Tinggi (>70C)', 'eternal', '/Eternal/Power_time', 'chip_temp', '>', '70', TRUE, 300, TRUE),
                  ('Eternal Offline / LWT Alert', 'eternal', '/SysCtrl', 'STS', '==', 'OFF', TRUE, 180, TRUE),
                  ('Eternal Kartu RFID Ditolak', 'eternal', '/Eternal/rfid', 'status', '==', 'denied', TRUE, 60, TRUE),
                  ('PT Industrial Conflict Alert', 'pt', 'alert', 'alert_type', '!=', '', TRUE, 300, TRUE)
                ON CONFLICT (name) DO NOTHING;
                CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_time ON aaron_mqtt_logs(received_at DESC);
                CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_group_time ON aaron_mqtt_logs(source_group, received_at DESC);
                CREATE TABLE IF NOT EXISTS aaron_incidents (
                    id SERIAL PRIMARY KEY,
                    fingerprint VARCHAR(180) NOT NULL,
                    source VARCHAR(64) NOT NULL,
                    severity VARCHAR(16) NOT NULL DEFAULT 'warn',
                    status VARCHAR(24) NOT NULL DEFAULT 'open',
                    title VARCHAR(200) NOT NULL,
                    message TEXT DEFAULT '',
                    target VARCHAR(128) DEFAULT '',
                    occurrence_count INT NOT NULL DEFAULT 1,
                    opened_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    acknowledged_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    acknowledged_by VARCHAR(64) DEFAULT '',
                    resolved_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    resolved_by VARCHAR(64) DEFAULT '',
                    resolution_note TEXT DEFAULT '',
                    mttr_sec INT DEFAULT NULL,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_aaron_incidents_status_sev ON aaron_incidents(status, severity);
                CREATE INDEX IF NOT EXISTS idx_aaron_incidents_fp_status ON aaron_incidents(fingerprint, status);
                CREATE TABLE IF NOT EXISTS aaron_metric_history (
                    id SERIAL PRIMARY KEY,
                    recorded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    cpu_pct DOUBLE PRECISION DEFAULT 0,
                    ram_pct DOUBLE PRECISION DEFAULT 0,
                    disk_pct DOUBLE PRECISION DEFAULT 0,
                    power_watts DOUBLE PRECISION DEFAULT 0,
                    temp_c DOUBLE PRECISION DEFAULT 0,
                    mqtt_rate DOUBLE PRECISION DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_aaron_metric_history_time ON aaron_metric_history(recorded_at DESC);
            """)
            for svc in SEED_SERVICES:
                cur.execute(
                    """
                    INSERT INTO aaron_services (slug, name, category, description, internal_url, local_domain, public_domain, port, protocol, health_endpoint, container_name, managed_by)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (slug) DO NOTHING
                    """,
                    (
                        svc["slug"], svc["name"], svc["category"], svc["description"],
                        svc["internal_url"], svc["local_domain"], svc["public_domain"],
                        svc["port"], svc["protocol"], svc["health_endpoint"],
                        svc["container_name"], svc["managed_by"],
                    ),
                )
            from .auth import hash_password

            cur.execute(
                """
                INSERT INTO aaron_users (username, display_name, email, password_hash, role, is_active)
                VALUES (%s, %s, %s, %s, 'owner', TRUE)
                ON CONFLICT (username) DO NOTHING
                """,
                (settings.admin_user, "Administrator", "", hash_password(settings.admin_password)),
            )
            for proj in SEED_PROJECTS:
                cur.execute(
                    """
                    INSERT INTO aaron_projects (slug, name, description, status, owner_username, local_domain, public_domain, db_name, minio_bucket, mqtt_prefix, service_slugs)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                    ON CONFLICT (slug) DO NOTHING
                    """,
                    (
                        proj["slug"], proj["name"], proj["description"], proj["status"],
                        settings.admin_user, proj["local_domain"], proj["public_domain"],
                        proj["db_name"], proj["minio_bucket"], proj["mqtt_prefix"],
                        json.dumps(proj["service_slugs"], ensure_ascii=False),
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO aaron_project_members (project_slug, username, role)
                    VALUES (%s, %s, 'owner')
                    ON CONFLICT (project_slug, username) DO NOTHING
                    """,
                    (proj["slug"], settings.admin_user),
                )
            # Auto-migrate stale .homelabfa.com / .homelab.com domains to configured domain
            target_dom = settings.cloudflare_domain
            cur.execute("UPDATE aaron_services SET public_domain = REPLACE(public_domain, 'homelabfa.com', %s) WHERE public_domain LIKE '%%homelabfa.com%%'", (target_dom,))
            cur.execute("UPDATE aaron_services SET public_domain = REPLACE(public_domain, 'homelab.com', %s) WHERE public_domain LIKE '%%homelab.com%%'", (target_dom,))
            cur.execute("UPDATE aaron_services SET internal_url = 'http://' || internal_url WHERE internal_url <> '' AND internal_url NOT LIKE 'http://%%' AND internal_url NOT LIKE 'https://%%' AND protocol = 'http'")
            cur.execute("UPDATE aaron_projects SET public_domain = REPLACE(public_domain, 'homelabfa.com', %s) WHERE public_domain LIKE '%%homelabfa.com%%'", (target_dom,))
            cur.execute("UPDATE aaron_services SET internal_url = 'http://dozzle:8080', health_endpoint = 'http://dozzle:8080', local_domain = 'dozzle.homelab', container_name = 'dozzle', managed_by = 'docker-compose' WHERE slug = 'dozzle' AND internal_url = 'http://host.docker.internal:8095'")

    def _bootstrap_sqlite_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS aaron_services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'web-app',
                description TEXT DEFAULT '',
                internal_url TEXT DEFAULT '',
                local_domain TEXT DEFAULT '',
                public_domain TEXT DEFAULT '',
                port INTEGER DEFAULT NULL,
                protocol TEXT DEFAULT 'http',
                health_endpoint TEXT DEFAULT '',
                container_name TEXT DEFAULT '',
                managed_by TEXT DEFAULT 'docker-compose',
                status TEXT DEFAULT 'unknown',
                latency_ms REAL DEFAULT NULL,
                is_enabled INTEGER DEFAULT 1,
                metadata TEXT DEFAULT '{}',
                last_checked_at TEXT DEFAULT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS aaron_mqtt_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_group TEXT NOT NULL DEFAULT 'general',
                topic TEXT NOT NULL,
                device_id TEXT DEFAULT '-',
                event_type TEXT DEFAULT 'telemetry',
                payload_json TEXT DEFAULT NULL,
                payload_raw TEXT DEFAULT '',
                qos INTEGER DEFAULT 0,
                retained INTEGER DEFAULT 0,
                received_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS aaron_storage_backups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                backup_type TEXT NOT NULL,
                target_name TEXT NOT NULL,
                bucket_name TEXT DEFAULT 'backups',
                object_key TEXT NOT NULL,
                size_bytes INTEGER DEFAULT 0,
                status TEXT DEFAULT 'completed',
                notes TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS aaron_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT NOT NULL DEFAULT 'info',
                source TEXT NOT NULL DEFAULT 'aaron-core',
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                details TEXT DEFAULT '{}',
                actor TEXT DEFAULT 'system',
                project_slug TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS aaron_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT DEFAULT '',
                email TEXT DEFAULT '',
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'developer',
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS aaron_projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                owner_username TEXT DEFAULT 'admin',
                repo_url TEXT DEFAULT '',
                docs_url TEXT DEFAULT '',
                local_domain TEXT DEFAULT '',
                public_domain TEXT DEFAULT '',
                db_name TEXT DEFAULT '',
                minio_bucket TEXT DEFAULT '',
                mqtt_prefix TEXT DEFAULT '',
                runbook_md TEXT DEFAULT '',
                service_slugs TEXT DEFAULT '[]',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS aaron_project_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_slug TEXT NOT NULL,
                username TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                added_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (project_slug, username)
            );
            CREATE TABLE IF NOT EXISTS aaron_api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                project_slug TEXT DEFAULT NULL,
                role TEXT NOT NULL DEFAULT 'developer',
                created_by TEXT DEFAULT 'admin',
                is_active INTEGER DEFAULT 1,
                last_used_at TEXT DEFAULT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_aaron_api_keys_project ON aaron_api_keys(project_slug);
            CREATE TABLE IF NOT EXISTS aaron_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                trigger_type TEXT NOT NULL DEFAULT 'mqtt',
                source_group TEXT NOT NULL DEFAULT 'all',
                topic_contains TEXT DEFAULT '',
                field_name TEXT NOT NULL,
                operator TEXT NOT NULL DEFAULT '>',
                threshold TEXT NOT NULL,
                action_notify INTEGER DEFAULT 1,
                action_mqtt_topic TEXT DEFAULT '',
                action_mqtt_payload TEXT DEFAULT '',
                action_webhook_url TEXT DEFAULT '',
                action_restart_container TEXT DEFAULT '',
                quiet_hours TEXT DEFAULT '',
                cooldown_sec INTEGER DEFAULT 300,
                is_enabled INTEGER DEFAULT 1,
                trigger_count INTEGER DEFAULT 0,
                last_triggered_at TEXT DEFAULT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            INSERT OR IGNORE INTO aaron_rules (name, source_group, topic_contains, field_name, operator, threshold, action_notify, cooldown_sec, is_enabled)
            VALUES
              ('Eternal Suhu Tinggi (>35C)', 'eternal', '', 'temperature_c', '>', '35', 1, 300, 1),
              ('Eternal Suhu DHT11 Tinggi (>35C)', 'eternal', '/Eternal/suhu', 'suhu', '>', '35', 1, 300, 1),
              ('Eternal Chip Temp Tinggi (>70C)', 'eternal', '/Eternal/Power_time', 'chip_temp', '>', '70', 1, 300, 1),
              ('Eternal Offline / LWT Alert', 'eternal', '/SysCtrl', 'STS', '==', 'OFF', 1, 180, 1),
              ('Eternal Kartu RFID Ditolak', 'eternal', '/Eternal/rfid', 'status', '==', 'denied', 1, 60, 1),
              ('PT Industrial Conflict Alert', 'pt', 'alert', 'alert_type', '!=', '', 1, 300, 1);
            CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_time ON aaron_mqtt_logs(received_at DESC);
            CREATE TABLE IF NOT EXISTS aaron_incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL,
                source TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'warn',
                status TEXT NOT NULL DEFAULT 'open',
                title TEXT NOT NULL,
                message TEXT DEFAULT '',
                target TEXT DEFAULT '',
                occurrence_count INTEGER NOT NULL DEFAULT 1,
                opened_at TEXT DEFAULT CURRENT_TIMESTAMP,
                acknowledged_at TEXT DEFAULT NULL,
                acknowledged_by TEXT DEFAULT '',
                resolved_at TEXT DEFAULT NULL,
                resolved_by TEXT DEFAULT '',
                resolution_note TEXT DEFAULT '',
                mttr_sec INTEGER DEFAULT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_aaron_incidents_status_sev ON aaron_incidents(status, severity);
            CREATE INDEX IF NOT EXISTS idx_aaron_incidents_fp_status ON aaron_incidents(fingerprint, status);
            CREATE TABLE IF NOT EXISTS aaron_metric_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT DEFAULT CURRENT_TIMESTAMP,
                cpu_pct REAL DEFAULT 0,
                ram_pct REAL DEFAULT 0,
                disk_pct REAL DEFAULT 0,
                power_watts REAL DEFAULT 0,
                temp_c REAL DEFAULT 0,
                mqtt_rate REAL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_aaron_metric_history_time ON aaron_metric_history(recorded_at DESC);
        """)
        for svc in SEED_SERVICES:
            conn.execute(
                """
                INSERT OR IGNORE INTO aaron_services
                (slug, name, category, description, internal_url, local_domain, public_domain, port, protocol, health_endpoint, container_name, managed_by)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    svc["slug"], svc["name"], svc["category"], svc["description"],
                    svc["internal_url"], svc["local_domain"], svc["public_domain"],
                    svc["port"], svc["protocol"], svc["health_endpoint"],
                    svc["container_name"], svc["managed_by"],
                ),
            )
        # Safe migration for existing SQLite databases created before Tahap 1 / v3.0
        ev_cols = {row[1] for row in conn.execute("PRAGMA table_info(aaron_events)").fetchall()}
        if "actor" not in ev_cols:
            conn.execute("ALTER TABLE aaron_events ADD COLUMN actor TEXT DEFAULT 'system'")
        if "project_slug" not in ev_cols:
            conn.execute("ALTER TABLE aaron_events ADD COLUMN project_slug TEXT DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_aaron_events_project_time ON aaron_events(project_slug, created_at DESC)")

        rule_cols = {row[1] for row in conn.execute("PRAGMA table_info(aaron_rules)").fetchall()}
        if "trigger_type" not in rule_cols:
            conn.execute("ALTER TABLE aaron_rules ADD COLUMN trigger_type TEXT NOT NULL DEFAULT 'mqtt'")
        if "action_webhook_url" not in rule_cols:
            conn.execute("ALTER TABLE aaron_rules ADD COLUMN action_webhook_url TEXT DEFAULT ''")
        if "action_restart_container" not in rule_cols:
            conn.execute("ALTER TABLE aaron_rules ADD COLUMN action_restart_container TEXT DEFAULT ''")
        if "quiet_hours" not in rule_cols:
            conn.execute("ALTER TABLE aaron_rules ADD COLUMN quiet_hours TEXT DEFAULT ''")

        from .auth import hash_password

        conn.execute(
            """
            INSERT OR IGNORE INTO aaron_users (username, display_name, email, password_hash, role, is_active)
            VALUES (?, ?, ?, ?, 'owner', 1)
            """,
            (settings.admin_user, "Administrator", "", hash_password(settings.admin_password)),
        )
        for proj in SEED_PROJECTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO aaron_projects (slug, name, description, status, owner_username, local_domain, public_domain, db_name, minio_bucket, mqtt_prefix, service_slugs)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    proj["slug"], proj["name"], proj["description"], proj["status"],
                    settings.admin_user, proj["local_domain"], proj["public_domain"],
                    proj["db_name"], proj["minio_bucket"], proj["mqtt_prefix"],
                    json.dumps(proj["service_slugs"], ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO aaron_project_members (project_slug, username, role)
                VALUES (?, ?, 'owner')
                """,
                (proj["slug"], settings.admin_user),
            )
        target_dom = settings.cloudflare_domain
        conn.execute("UPDATE aaron_services SET public_domain = REPLACE(public_domain, 'homelabfa.com', ?) WHERE public_domain LIKE '%homelabfa.com%'", (target_dom,))
        conn.execute("UPDATE aaron_services SET public_domain = REPLACE(public_domain, 'homelab.com', ?) WHERE public_domain LIKE '%homelab.com%'", (target_dom,))
        conn.execute("UPDATE aaron_services SET internal_url = 'http://' || internal_url WHERE internal_url <> '' AND internal_url NOT LIKE 'http://%' AND internal_url NOT LIKE 'https://%' AND protocol = 'http'")
        conn.execute("UPDATE aaron_projects SET public_domain = REPLACE(public_domain, 'homelabfa.com', ?) WHERE public_domain LIKE '%homelabfa.com%'", (target_dom,))
        conn.execute("UPDATE aaron_services SET internal_url = 'http://dozzle:8080', health_endpoint = 'http://dozzle:8080', local_domain = 'dozzle.homelab', container_name = 'dozzle', managed_by = 'docker-compose' WHERE slug = 'dozzle' AND internal_url = 'http://host.docker.internal:8095'")
        conn.commit()

    # ------------------------------------------------------------------
    # Control-plane CRUD helpers
    # ------------------------------------------------------------------
    def _serialize_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, datetime):
                out[k] = v.isoformat()
            else:
                out[k] = v
        return out

    def query_all(self, sql_pg: str, sql_sqlite: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
        if self.backend == "postgresql":
            with self._pg_conn(autocommit=True) as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(sql_pg, params)
                    return [self._serialize_row(dict(r)) for r in cur.fetchall()]
        conn = self._sqlite_connect()
        try:
            rows = conn.execute(sql_sqlite, params).fetchall()
            return [self._serialize_row(dict(r)) for r in rows]
        finally:
            conn.close()

    def execute(self, sql_pg: str, sql_sqlite: str, params: Tuple[Any, ...] = ()) -> None:
        if self.backend == "postgresql":
            with self._pg_conn(autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql_pg, params)
            return
        conn = self._sqlite_connect()
        try:
            conn.execute(sql_sqlite, params)
            conn.commit()
        finally:
            conn.close()

    def record_event(
        self,
        level: str,
        source: str,
        event_type: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        actor: str = "system",
        project_slug: str = "",
    ) -> None:
        payload = json.dumps(details or {}, ensure_ascii=False)
        try:
            self.execute(
                "INSERT INTO aaron_events (level, source, event_type, message, details, actor, project_slug) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s)",
                "INSERT INTO aaron_events (level, source, event_type, message, details, actor, project_slug) VALUES (?,?,?,?,?,?,?)",
                (level, source, event_type, message, payload, actor or "system", project_slug or ""),
            )
        except Exception as exc:
            logger.debug("Failed to record event: %s", exc)

    def get_events(
        self,
        limit: int = 50,
        project_slug: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses_pg: List[str] = []
        clauses_sq: List[str] = []
        params: List[Any] = []
        if project_slug:
            clauses_pg.append("project_slug = %s")
            clauses_sq.append("project_slug = ?")
            params.append(project_slug)
        if actor:
            clauses_pg.append("actor = %s")
            clauses_sq.append("actor = ?")
            params.append(actor)
        where_pg = ("WHERE " + " AND ".join(clauses_pg)) if clauses_pg else ""
        where_sq = ("WHERE " + " AND ".join(clauses_sq)) if clauses_sq else ""
        params.append(limit)
        return self.query_all(
            f"SELECT * FROM aaron_events {where_pg} ORDER BY created_at DESC LIMIT %s",
            f"SELECT * FROM aaron_events {where_sq} ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )

    # ------------------------------------------------------------------
    # MQTT History Persistence
    # ------------------------------------------------------------------
    def insert_mqtt_log(
        self,
        source_group: str,
        topic: str,
        device_id: str,
        event_type: str,
        payload_obj: Any,
        payload_raw: str,
        qos: int = 0,
        retained: bool = False,
    ) -> None:
        self.insert_mqtt_logs_batch([
            (source_group, topic, device_id, event_type, payload_obj, payload_raw, qos, retained)
        ])

    def insert_mqtt_logs_batch(self, items: List[Tuple[Any, ...]]) -> int:
        """Batch-insert MQTT logs in a single transaction to minimize DB I/O overhead (v3.5)."""
        if not items:
            return 0
        if self.backend == "postgresql":
            params = [
                (
                    sg, top, dev, ev,
                    json.dumps(po, ensure_ascii=False) if isinstance(po, (dict, list)) else None,
                    str(pr)[:4000], int(qos), bool(ret),
                )
                for (sg, top, dev, ev, po, pr, qos, ret) in items
            ]
            with self._pg_conn(autocommit=False) as conn:
                with conn.cursor() as cur:
                    psycopg2.extras.execute_batch(
                        cur,
                        """
                        INSERT INTO aaron_mqtt_logs (source_group, topic, device_id, event_type, payload_json, payload_raw, qos, retained)
                        VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s)
                        """,
                        params,
                        page_size=50,
                    )
                conn.commit()
            return len(params)

        params_sq = [
            (
                sg, top, dev, ev,
                json.dumps(po, ensure_ascii=False) if isinstance(po, (dict, list)) else None,
                str(pr)[:4000], int(qos), int(bool(ret)),
            )
            for (sg, top, dev, ev, po, pr, qos, ret) in items
        ]
        conn = self._sqlite_connect()
        try:
            conn.executemany(
                """
                INSERT INTO aaron_mqtt_logs (source_group, topic, device_id, event_type, payload_json, payload_raw, qos, retained)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                params_sq,
            )
            conn.commit()
        finally:
            conn.close()
        return len(params_sq)

    def inspect_db_efficiency(self) -> Dict[str, Any]:
        """Audit control-plane DB connections, dead tuples, event/log table sizes for Efficiency Engine."""
        mqtt_stats = self.mqtt_log_stats()
        ev_rows = self.query_all("SELECT COUNT(*) AS cnt FROM aaron_events", "SELECT COUNT(*) AS cnt FROM aaron_events")
        events_count = int(ev_rows[0]["cnt"]) if ev_rows else 0
        out: Dict[str, Any] = {
            "backend": self.backend,
            "pool_active": self._pg_pool is not None,
            "mqtt_logs_count": int(mqtt_stats.get("total_logs", 0)),
            "events_count": events_count,
            "pg_connections": 0,
            "pg_max_connections": 60,
            "pg_dead_tuples": 0,
            "pg_bloated_tables": [],
        }
        if self.backend == "postgresql":
            try:
                with self._pg_conn(autocommit=True) as conn:
                    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                        cur.execute("SELECT current_setting('max_connections')::int AS max_c, (SELECT count(*) FROM pg_stat_activity) AS cur_c")
                        r = cur.fetchone()
                        if r:
                            out["pg_connections"] = int(r["cur_c"] or 0)
                            out["pg_max_connections"] = int(r["max_c"] or 60)
                        cur.execute("""
                            SELECT relname AS table_name, n_live_tup, n_dead_tup
                            FROM pg_stat_user_tables
                            ORDER BY n_dead_tup DESC LIMIT 10
                        """)
                        tbls = [dict(x) for x in cur.fetchall()]
                        out["pg_dead_tuples"] = sum(int(t.get("n_dead_tup") or 0) for t in tbls)
                        out["pg_bloated_tables"] = [t for t in tbls if int(t.get("n_dead_tup") or 0) >= 200]
            except Exception as exc:
                out["error"] = str(exc)
        return out

    def vacuum_analyze(self, actor: str = "system") -> Dict[str, Any]:
        """Run safe VACUUM ANALYZE (PG) or VACUUM/ANALYZE (SQLite) + compact excess audit events."""
        pruned_events = self.prune_old_events(keep_rows=2000)
        if self.backend == "postgresql":
            with self._pg_conn(autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute("VACUUM ANALYZE")
            self.record_event("action", "efficiency-engine", "db_vacuum", f"PostgreSQL VACUUM ANALYZE selesai (event lama dibersihkan: {pruned_events})", actor=actor)
            return {"ok": True, "backend": "postgresql", "action": "VACUUM ANALYZE", "pruned_events": pruned_events}

        conn = self._sqlite_connect()
        try:
            conn.execute("ANALYZE")
            conn.execute("VACUUM")
        finally:
            conn.close()
        self.record_event("action", "efficiency-engine", "db_vacuum", f"SQLite VACUUM & ANALYZE selesai (event lama dibersihkan: {pruned_events})", actor=actor)
        return {"ok": True, "backend": "sqlite", "action": "VACUUM + ANALYZE", "pruned_events": pruned_events}

    def prune_old_events(self, keep_rows: int = 2000) -> int:
        keep = max(200, int(keep_rows))
        before = self.query_all("SELECT COUNT(*) AS cnt FROM aaron_events", "SELECT COUNT(*) AS cnt FROM aaron_events")
        total = int(before[0]["cnt"]) if before else 0
        if total <= keep:
            return 0
        if self.backend == "postgresql":
            self.execute(
                "DELETE FROM aaron_events WHERE id NOT IN (SELECT id FROM aaron_events ORDER BY id DESC LIMIT %s)",
                "",
                (keep,),
            )
        else:
            self.execute(
                "",
                "DELETE FROM aaron_events WHERE id NOT IN (SELECT id FROM aaron_events ORDER BY id DESC LIMIT ?)",
                (keep,),
            )
        return total - keep

    def query_mqtt_logs(
        self,
        source_group: Optional[str] = None,
        topic_filter: Optional[str] = None,
        device_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses_pg: List[str] = []
        clauses_sq: List[str] = []
        params: List[Any] = []

        if source_group and source_group != "all":
            clauses_pg.append("source_group = %s")
            clauses_sq.append("source_group = ?")
            params.append(source_group)
        if topic_filter:
            clauses_pg.append("topic ILIKE %s")
            clauses_sq.append("topic LIKE ?")
            params.append(f"%{topic_filter}%")
        if device_id:
            clauses_pg.append("device_id ILIKE %s")
            clauses_sq.append("device_id LIKE ?")
            params.append(f"%{device_id}%")

        where_pg = f"WHERE {' AND '.join(clauses_pg)}" if clauses_pg else ""
        where_sq = f"WHERE {' AND '.join(clauses_sq)}" if clauses_sq else ""
        params.append(max(1, min(limit, 500)))

        rows = self.query_all(
            f"SELECT id, source_group, topic, device_id, event_type, payload_json, payload_raw, qos, retained, received_at FROM aaron_mqtt_logs {where_pg} ORDER BY received_at DESC LIMIT %s",
            f"SELECT id, source_group, topic, device_id, event_type, payload_json, payload_raw, qos, retained, received_at FROM aaron_mqtt_logs {where_sq} ORDER BY received_at DESC LIMIT ?",
            tuple(params),
        )
        for row in rows:
            if isinstance(row.get("payload_json"), str):
                try:
                    row["payload_json"] = json.loads(row["payload_json"])
                except Exception:
                    pass
        return rows

    def mqtt_log_stats(self) -> Dict[str, Any]:
        rows = self.query_all(
            "SELECT source_group, COUNT(*) AS total, MAX(received_at) AS last_at FROM aaron_mqtt_logs GROUP BY source_group",
            "SELECT source_group, COUNT(*) AS total, MAX(received_at) AS last_at FROM aaron_mqtt_logs GROUP BY source_group",
        )
        total = sum(int(r.get("total", 0)) for r in rows)
        return {"total_logs": total, "by_group": rows}

    # ------------------------------------------------------------------
    # Multi-Engine Database Introspection & Management (Aaron takes over)
    # ------------------------------------------------------------------
    def inspect_all_engines(self) -> Dict[str, Any]:
        return {
            "control_plane_backend": self.backend,
            "postgresql": self._inspect_postgres(),
            "mysql": self._inspect_mysql(),
            "redis": self._inspect_redis(),
            "sqlite_legacy": self._inspect_legacy_sqlite(),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    def _inspect_postgres(self) -> Dict[str, Any]:
        if psycopg2 is None:
            return {"status": "unavailable", "error": "psycopg2 driver not installed", "databases": []}
        try:
            conn = self._pg_connect(dbname="postgres")
            try:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute("SELECT version() AS ver;")
                    ver = cur.fetchone()["ver"]
                    cur.execute("""
                        SELECT d.datname AS name,
                               pg_database_size(d.datname) AS size_bytes,
                               (SELECT count(*) FROM pg_stat_activity a WHERE a.datname = d.datname) AS connections
                        FROM pg_database d
                        WHERE d.datistemplate = false
                        ORDER BY d.datname;
                    """)
                    dbs = [dict(r) for r in cur.fetchall()]
                return {
                    "status": "online",
                    "host": f"{settings.pg_host}:{settings.pg_port}",
                    "version": ver.split(",")[0],
                    "databases": dbs,
                    "total_size_bytes": sum(int(d.get("size_bytes") or 0) for d in dbs),
                }
            finally:
                conn.close()
        except Exception as exc:
            return {"status": "offline", "host": f"{settings.pg_host}:{settings.pg_port}", "error": str(exc), "databases": []}

    def _inspect_mysql(self) -> Dict[str, Any]:
        if pymysql is None:
            return {"status": "unavailable", "error": "pymysql driver not installed", "databases": []}
        try:
            user = "root" if settings.mysql_root_password else settings.mysql_user
            password = settings.mysql_root_password or settings.mysql_password
            conn = pymysql.connect(
                host=settings.mysql_host,
                port=settings.mysql_port,
                user=user,
                password=password,
                connect_timeout=4,
                cursorclass=pymysql.cursors.DictCursor,
            )
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT VERSION() AS ver;")
                    ver = cur.fetchone()["ver"]
                    cur.execute("""
                        SELECT table_schema AS name,
                               COUNT(*) AS table_count,
                               COALESCE(SUM(data_length + index_length), 0) AS size_bytes
                        FROM information_schema.tables
                        WHERE table_schema NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')
                        GROUP BY table_schema
                        ORDER BY table_schema;
                    """)
                    dbs = [dict(r) for r in cur.fetchall()]
                    if not dbs:
                        cur.execute("SHOW DATABASES;")
                        for row in cur.fetchall():
                            nm = list(row.values())[0]
                            if nm not in ("information_schema", "performance_schema", "mysql", "sys"):
                                dbs.append({"name": nm, "table_count": 0, "size_bytes": 0})
                return {
                    "status": "online",
                    "host": f"{settings.mysql_host}:{settings.mysql_port}",
                    "version": f"MySQL {ver}",
                    "databases": dbs,
                    "total_size_bytes": sum(int(d.get("size_bytes") or 0) for d in dbs),
                }
            finally:
                conn.close()
        except Exception as exc:
            return {"status": "offline", "host": f"{settings.mysql_host}:{settings.mysql_port}", "error": str(exc), "databases": []}

    def _inspect_redis(self) -> Dict[str, Any]:
        if redis_lib is None:
            return {"status": "unavailable", "error": "redis driver not installed"}
        try:
            client = redis_lib.Redis(host=settings.redis_host, port=settings.redis_port, socket_connect_timeout=3)
            info = client.info()
            return {
                "status": "online",
                "host": f"{settings.redis_host}:{settings.redis_port}",
                "version": f"Redis {info.get('redis_version', '?')}",
                "used_memory_bytes": int(info.get("used_memory", 0)),
                "used_memory_human": info.get("used_memory_human", "0B"),
                "connected_clients": int(info.get("connected_clients", 0)),
                "uptime_sec": int(info.get("uptime_in_seconds", 0)),
                "db0_keys": int((info.get("db0") or {}).get("keys", 0)) if isinstance(info.get("db0"), dict) else 0,
            }
        except Exception as exc:
            return {"status": "offline", "host": f"{settings.redis_host}:{settings.redis_port}", "error": str(exc)}

    def _inspect_legacy_sqlite(self) -> Dict[str, Any]:
        path: Path = settings.legacy_psm_db
        if not path.exists():
            return {"status": "not_found", "path": str(path), "tables": []}
        try:
            conn = sqlite3.connect(str(path))
            try:
                tbls = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
                details = []
                for t in tbls:
                    if SAFE_IDENT_RE.match(t):
                        cnt = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                        details.append({"table": t, "rows": int(cnt)})
                return {
                    "status": "online",
                    "path": str(path),
                    "size_bytes": path.stat().st_size,
                    "table_count": len(details),
                    "tables": details,
                }
            finally:
                conn.close()
        except Exception as exc:
            return {"status": "error", "path": str(path), "error": str(exc), "tables": []}

    def list_tables(self, engine: str, db_name: str) -> List[Dict[str, Any]]:
        if engine == "postgresql":
            if not SAFE_IDENT_RE.match(db_name):
                raise ValueError("Invalid database name")
            conn = self._pg_connect(dbname=db_name)
            try:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute("""
                        SELECT tablename AS table_name,
                               pg_total_relation_size(quote_ident(schemaname) || '.' || quote_ident(tablename)) AS size_bytes
                        FROM pg_tables
                        WHERE schemaname = 'public'
                        ORDER BY tablename;
                    """)
                    return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
        if engine == "mysql":
            if not SAFE_IDENT_RE.match(db_name):
                raise ValueError("Invalid database name")
            user = "root" if settings.mysql_root_password else settings.mysql_user
            password = settings.mysql_root_password or settings.mysql_password
            conn = pymysql.connect(host=settings.mysql_host, port=settings.mysql_port, user=user, password=password, database=db_name, connect_timeout=4, cursorclass=pymysql.cursors.DictCursor)
            try:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT table_name, table_rows AS rows, (data_length + index_length) AS size_bytes
                        FROM information_schema.tables
                        WHERE table_schema = %s
                        ORDER BY table_name;
                    """, (db_name,))
                    return [dict(r) for r in cur.fetchall()]
            finally:
                conn.close()
        if engine == "sqlite":
            info = self._inspect_legacy_sqlite()
            return [{"table_name": t["table"], "rows": t["rows"], "size_bytes": 0} for t in info.get("tables", [])]
        raise ValueError(f"Unsupported engine: {engine}")

    def create_database(self, engine: str, db_name: str) -> Dict[str, Any]:
        if not SAFE_IDENT_RE.match(db_name):
            raise ValueError("Nama database hanya boleh huruf, angka, dan underscore (tanpa spasi).")
        if engine == "postgresql":
            conn = self._pg_connect(dbname="postgres", autocommit=True)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,))
                    if cur.fetchone():
                        return {"created": False, "message": f"Database PostgreSQL '{db_name}' sudah ada."}
                    cur.execute(f'CREATE DATABASE "{db_name}" OWNER "{settings.pg_user}"')
            finally:
                conn.close()
            self.record_event("action", "db-manager", "db_created", f"Created PostgreSQL database '{db_name}'")
            return {"created": True, "engine": "postgresql", "database": db_name}
        if engine == "mysql":
            user = "root" if settings.mysql_root_password else settings.mysql_user
            password = settings.mysql_root_password or settings.mysql_password
            conn = pymysql.connect(host=settings.mysql_host, port=settings.mysql_port, user=user, password=password, autocommit=True, connect_timeout=4)
            try:
                with conn.cursor() as cur:
                    cur.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
            finally:
                conn.close()
            self.record_event("action", "db-manager", "db_created", f"Created MySQL database '{db_name}'")
            return {"created": True, "engine": "mysql", "database": db_name}
        raise ValueError(f"Engine tidak mendukung pembuatan database otomatis: {engine}")

    def record_backup(self, backup_type: str, target_name: str, bucket_name: str, object_key: str, size_bytes: int, notes: str = "") -> None:
        self.execute(
            "INSERT INTO aaron_storage_backups (backup_type, target_name, bucket_name, object_key, size_bytes, status, notes) VALUES (%s,%s,%s,%s,%s,'completed',%s)",
            "INSERT INTO aaron_storage_backups (backup_type, target_name, bucket_name, object_key, size_bytes, status, notes) VALUES (?,?,?,?,?,'completed',?)",
            (backup_type, target_name, bucket_name, object_key, size_bytes, notes),
        )

    def list_backups(self, limit: int = 30) -> List[Dict[str, Any]]:
        return self.query_all(
            "SELECT * FROM aaron_storage_backups ORDER BY created_at DESC LIMIT %s",
            "SELECT * FROM aaron_storage_backups ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )

    # ------------------------------------------------------------------
    # Tahap 2: Safe Read-Only SQL Query Runner & psm.db Migration Bridge
    # ------------------------------------------------------------------
    def run_readonly_query(self, engine: str, db_name: str, sql: str, max_rows: int = 200) -> Dict[str, Any]:
        cleaned = (sql or "").strip().rstrip(";")
        if not cleaned:
            raise ValueError("Query SQL tidak boleh kosong.")
        if ";" in cleaned:
            raise ValueError("Multi-statement SQL tidak diperbolehkan.")
        upper = cleaned.upper()
        if not upper.startswith(("SELECT", "SHOW", "EXPLAIN", "WITH", "PRAGMA")):
            raise ValueError("Hanya query read-only (SELECT, SHOW, EXPLAIN, WITH) yang diizinkan.")
        forbidden = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|GRANT|REVOKE|CREATE|COPY|ATTACH|DETACH)\b", re.IGNORECASE)
        if forbidden.search(cleaned):
            raise ValueError("Kata kunci mutasi terdeteksi — query ditolak demi keamanan.")

        cap = max(1, min(max_rows, 200))
        columns: List[str] = []
        rows: List[Dict[str, Any]] = []

        if engine == "postgresql":
            if not SAFE_IDENT_RE.match(db_name):
                raise ValueError("Nama database PostgreSQL tidak valid.")
            conn = self._pg_connect(dbname=db_name)
            try:
                conn.set_session(readonly=True, autocommit=True)
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(cleaned)
                    fetched = cur.fetchmany(cap)
                    columns = [desc[0] for desc in (cur.description or [])]
                    rows = [self._serialize_row(dict(r)) for r in fetched]
            finally:
                conn.close()
        elif engine == "mysql":
            if not SAFE_IDENT_RE.match(db_name):
                raise ValueError("Nama database MySQL tidak valid.")
            user = "root" if settings.mysql_root_password else settings.mysql_user
            password = settings.mysql_root_password or settings.mysql_password
            conn = pymysql.connect(
                host=settings.mysql_host, port=settings.mysql_port,
                user=user, password=password, database=db_name,
                connect_timeout=4, cursorclass=pymysql.cursors.DictCursor,
            )
            try:
                with conn.cursor() as cur:
                    cur.execute(cleaned)
                    fetched = cur.fetchmany(cap)
                    columns = [desc[0] for desc in (cur.description or [])]
                    rows = [self._serialize_row(dict(r)) for r in fetched]
            finally:
                conn.close()
        elif engine == "sqlite":
            path = settings.legacy_psm_db if db_name == "psm.db" else settings.fallback_sqlite_path
            if not path.exists():
                raise ValueError(f"File SQLite tidak ditemukan: {path}")
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                cur = conn.execute(cleaned)
                fetched = cur.fetchmany(cap)
                columns = [desc[0] for desc in (cur.description or [])]
                rows = [self._serialize_row(dict(r)) for r in fetched]
            finally:
                conn.close()
        else:
            raise ValueError(f"Engine tidak didukung: {engine}")

        return {"engine": engine, "database": db_name, "columns": columns, "row_count": len(rows), "rows": rows}

    def migrate_legacy_psm(self) -> Dict[str, Any]:
        """Import legacy projects from psm.db into aaron_services safely (idempotent)."""
        path = settings.legacy_psm_db
        if not path.exists():
            return {"ok": False, "imported_projects": 0, "message": f"File {path} tidak ditemukan."}
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        imported = 0
        skipped = 0
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "projects" in tables:
                for row in conn.execute("SELECT * FROM projects").fetchall():
                    d = dict(row)
                    raw_name = str(d.get("name") or d.get("slug") or "").strip()
                    if not raw_name:
                        continue
                    slug = re.sub(r"[^a-z0-9-]+", "-", raw_name.lower()).strip("-")[:60]
                    if not slug:
                        continue
                    port = d.get("port") or d.get("exposed_port")
                    domain = str(d.get("domain") or d.get("local_domain") or "").strip()
                    desc = str(d.get("description") or f"Migrated from legacy psm.db ({raw_name})").strip()
                    internal = f"http://host.docker.internal:{port}" if port else ""
                    existing = self.query_all(
                        "SELECT slug FROM aaron_services WHERE slug = %s",
                        "SELECT slug FROM aaron_services WHERE slug = ?",
                        (slug,),
                    )
                    if existing:
                        skipped += 1
                        continue
                    self.execute(
                        """
                        INSERT INTO aaron_services (slug, name, category, description, internal_url, local_domain, port, protocol, health_endpoint, managed_by)
                        VALUES (%s,%s,'web-app',%s,%s,%s,%s,'http',%s,'psm-migrated')
                        ON CONFLICT (slug) DO NOTHING
                        """,
                        """
                        INSERT OR IGNORE INTO aaron_services (slug, name, category, description, internal_url, local_domain, port, protocol, health_endpoint, managed_by)
                        VALUES (?,?,'web-app',?,?,?,?,'http',?,'psm-migrated')
                        """,
                        (slug, raw_name, desc, internal, domain, port, internal),
                    )
                    imported += 1
        finally:
            conn.close()
        self.record_event("action", "db-manager", "psm_migrated", f"Migrasi psm.db selesai: {imported} project baru, {skipped} sudah ada.")
        return {"ok": True, "imported_projects": imported, "skipped_existing": skipped}

    # ------------------------------------------------------------------
    # Tahap 3: Auto-Retention & Pruning Log MQTT
    # ------------------------------------------------------------------
    def prune_old_mqtt_logs(self, retention_days: Optional[int] = None) -> Dict[str, Any]:
        days = max(1, int(retention_days or settings.mqtt_retention_days))
        deleted = 0
        if self.backend == "postgresql":
            conn = self._pg_connect(autocommit=True)
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM aaron_mqtt_logs WHERE received_at < NOW() - (%s || ' days')::interval", (str(days),))
                    deleted = cur.rowcount
            finally:
                conn.close()
        else:
            conn = self._sqlite_connect()
            try:
                cur = conn.execute("DELETE FROM aaron_mqtt_logs WHERE received_at < datetime('now', ?)", (f"-{days} days",))
                deleted = cur.rowcount
                conn.commit()
            finally:
                conn.close()
        if deleted > 0:
            self.record_event("info", "db-manager", "mqtt_pruned", f"Auto-pruning menghapus {deleted} log MQTT lebih tua dari {days} hari.")
        return {"ok": True, "retention_days": days, "deleted_rows": deleted}

    # ------------------------------------------------------------------
    # v4.0: Historical Metrics (CPU/RAM/Disk/Power/Temp/MQTT Rate)
    # ------------------------------------------------------------------
    def insert_metric_point(
        self,
        cpu_pct: float = 0.0,
        ram_pct: float = 0.0,
        disk_pct: float = 0.0,
        power_watts: float = 0.0,
        temp_c: float = 0.0,
        mqtt_rate: float = 0.0,
        recorded_at: Optional[str] = None,
    ) -> None:
        ts = recorded_at or datetime.now(timezone.utc).isoformat()
        vals = (
            ts,
            round(float(cpu_pct or 0.0), 2),
            round(float(ram_pct or 0.0), 2),
            round(float(disk_pct or 0.0), 2),
            round(float(power_watts or 0.0), 2),
            round(float(temp_c or 0.0), 2),
            round(float(mqtt_rate or 0.0), 2),
        )
        self.execute(
            """
            INSERT INTO aaron_metric_history (recorded_at, cpu_pct, ram_pct, disk_pct, power_watts, temp_c, mqtt_rate)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            """,
            """
            INSERT INTO aaron_metric_history (recorded_at, cpu_pct, ram_pct, disk_pct, power_watts, temp_c, mqtt_rate)
            VALUES (?,?,?,?,?,?,?)
            """,
            vals,
        )

    def query_metric_history(self, hours: int = 24, limit: int = 288) -> List[Dict[str, Any]]:
        safe_hours = max(1, min(720, int(hours)))
        safe_limit = max(10, min(1000, int(limit)))
        if self.backend == "postgresql":
            rows = self.query_all(
                """
                SELECT id, recorded_at, cpu_pct, ram_pct, disk_pct, power_watts, temp_c, mqtt_rate
                FROM aaron_metric_history
                WHERE recorded_at >= NOW() - (%s || ' hours')::interval
                ORDER BY recorded_at DESC
                LIMIT %s
                """,
                "",
                (str(safe_hours), safe_limit),
            )
        else:
            cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=safe_hours)).isoformat()
            rows = self.query_all(
                "",
                """
                SELECT id, recorded_at, cpu_pct, ram_pct, disk_pct, power_watts, temp_c, mqtt_rate
                FROM aaron_metric_history
                WHERE recorded_at >= ?
                ORDER BY recorded_at DESC
                LIMIT ?
                """,
                (cutoff_iso, safe_limit),
            )
        rows.reverse()
        return rows

    def prune_old_metric_history(self, retention_days: Optional[int] = None) -> Dict[str, Any]:
        days = max(1, int(retention_days or settings.metric_history_retention_days))
        deleted = 0
        if self.backend == "postgresql":
            conn = self._pg_connect(autocommit=True)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM aaron_metric_history WHERE recorded_at < NOW() - (%s || ' days')::interval",
                        (str(days),),
                    )
                    deleted = cur.rowcount
            finally:
                conn.close()
        else:
            cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            conn = self._sqlite_connect()
            try:
                cur = conn.execute("DELETE FROM aaron_metric_history WHERE recorded_at < ?", (cutoff_iso,))
                deleted = cur.rowcount
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "retention_days": days, "deleted_rows": deleted}
