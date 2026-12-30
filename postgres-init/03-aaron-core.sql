-- =============================================================================
-- Aaron Core Control-Plane Database Schema & Seed
-- "Sang Jenius Sistem Penghubung Semua Komponen dan Fitur Homelab"
-- Executed automatically on PostgreSQL init or via setup_aaron_core.sh
-- =============================================================================

\connect aaron_core;

-- 1. Registry seluruh komponen homelab & aplikasi web
CREATE TABLE IF NOT EXISTS aaron_services (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(64) NOT NULL UNIQUE,
    name VARCHAR(120) NOT NULL,
    category VARCHAR(32) NOT NULL DEFAULT 'web-app', -- core-db, storage, iot, observability, ingress, web-app, orchestrator
    description TEXT DEFAULT '',
    internal_url VARCHAR(255) DEFAULT '',
    local_domain VARCHAR(255) DEFAULT '',
    public_domain VARCHAR(255) DEFAULT '',
    port INT DEFAULT NULL,
    protocol VARCHAR(24) DEFAULT 'http',
    health_endpoint VARCHAR(255) DEFAULT '',
    container_name VARCHAR(120) DEFAULT '',
    managed_by VARCHAR(32) DEFAULT 'docker-compose', -- docker-compose, host, coolify, external
    status VARCHAR(24) DEFAULT 'unknown',            -- online, degraded, offline, unknown
    latency_ms REAL DEFAULT NULL,
    is_enabled BOOLEAN DEFAULT TRUE,
    metadata JSONB DEFAULT '{}'::jsonb,
    last_checked_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 2. Riwayat log MQTT terpusat (Eternal IoT, PT Industrial IoT, SysCtrl, Aaron)
CREATE TABLE IF NOT EXISTS aaron_mqtt_logs (
    id BIGSERIAL PRIMARY KEY,
    source_group VARCHAR(32) NOT NULL DEFAULT 'general', -- eternal, pt, sysctrl, aaron, general
    topic VARCHAR(255) NOT NULL,
    device_id VARCHAR(128) DEFAULT '-',
    event_type VARCHAR(64) DEFAULT 'telemetry',
    payload_json JSONB DEFAULT NULL,
    payload_raw TEXT DEFAULT '',
    qos SMALLINT DEFAULT 0,
    retained BOOLEAN DEFAULT FALSE,
    received_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 3. Katalog Database yang diambil alih & dikelola Aaron Core
CREATE TABLE IF NOT EXISTS aaron_db_catalog (
    id SERIAL PRIMARY KEY,
    db_key VARCHAR(64) NOT NULL UNIQUE,
    engine VARCHAR(24) NOT NULL,           -- postgresql, mysql, redis, sqlite
    host VARCHAR(128) NOT NULL,
    port INT DEFAULT 0,
    database_name VARCHAR(128) NOT NULL,
    owner_service VARCHAR(128) DEFAULT 'homelab',
    description TEXT DEFAULT '',
    status VARCHAR(24) DEFAULT 'unknown',
    size_bytes BIGINT DEFAULT 0,
    table_count INT DEFAULT 0,
    last_backup_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
    last_checked_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 4. Indeks Storage & Riwayat Backup terpusat (MinIO S3 + Local Storage)
CREATE TABLE IF NOT EXISTS aaron_storage_backups (
    id SERIAL PRIMARY KEY,
    backup_type VARCHAR(32) NOT NULL,      -- postgres, mysql, sqlite, config, full
    target_name VARCHAR(128) NOT NULL,
    bucket_name VARCHAR(128) DEFAULT 'backups',
    object_key VARCHAR(255) NOT NULL,
    size_bytes BIGINT DEFAULT 0,
    status VARCHAR(24) DEFAULT 'completed',
    notes TEXT DEFAULT '',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 5. Audit & Event Bus Aaron Core
CREATE TABLE IF NOT EXISTS aaron_events (
    id BIGSERIAL PRIMARY KEY,
    level VARCHAR(16) NOT NULL DEFAULT 'info', -- info, warn, error, action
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

-- 5b. Multi-User, RBAC, Project Workspaces & Scoped API Keys (Kolaborasi Tahap 1)
CREATE TABLE IF NOT EXISTS aaron_users (
    id SERIAL PRIMARY KEY,
    username VARCHAR(64) NOT NULL UNIQUE,
    display_name VARCHAR(120) DEFAULT '',
    email VARCHAR(160) DEFAULT '',
    password_hash TEXT NOT NULL,
    role VARCHAR(24) NOT NULL DEFAULT 'developer', -- owner, developer, viewer
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS aaron_projects (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(64) NOT NULL UNIQUE,
    name VARCHAR(120) NOT NULL,
    description TEXT DEFAULT '',
    status VARCHAR(24) NOT NULL DEFAULT 'active', -- active, maintenance, archived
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
    role VARCHAR(24) NOT NULL DEFAULT 'viewer', -- owner, developer, viewer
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

-- 6. Rule Engine ("Aaron Brain v3.0" — MQTT, Metrics & Self-Healing Automation)
CREATE TABLE IF NOT EXISTS aaron_rules (
    id SERIAL PRIMARY KEY,
    name VARCHAR(120) NOT NULL UNIQUE,
    trigger_type VARCHAR(24) NOT NULL DEFAULT 'mqtt', -- mqtt, metric, service
    source_group VARCHAR(32) NOT NULL DEFAULT 'all', -- all, eternal, pt, sysctrl, aaron, host, power
    topic_contains VARCHAR(128) DEFAULT '',
    field_name VARCHAR(64) NOT NULL,                 -- mis. temperature_c, alert_type, cpu_pct, memory_pct, power_watts
    operator VARCHAR(16) NOT NULL DEFAULT '>',       -- >, >=, <, <=, ==, !=, contains
    threshold VARCHAR(128) NOT NULL,
    action_notify BOOLEAN DEFAULT TRUE,
    action_mqtt_topic VARCHAR(255) DEFAULT '',
    action_mqtt_payload TEXT DEFAULT '',
    action_webhook_url TEXT DEFAULT '',
    action_restart_container VARCHAR(128) DEFAULT '',
    quiet_hours VARCHAR(32) DEFAULT '',              -- mis. 23:00-06:00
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

-- Indexes untuk performa query cepat
CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_time ON aaron_mqtt_logs(received_at DESC);
CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_group_time ON aaron_mqtt_logs(source_group, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_topic ON aaron_mqtt_logs(topic);
CREATE INDEX IF NOT EXISTS idx_aaron_mqtt_logs_device ON aaron_mqtt_logs(device_id);
CREATE INDEX IF NOT EXISTS idx_aaron_events_time ON aaron_events(created_at DESC);

-- =============================================================================
-- Seed Initial Homelab Services & Web Apps
-- =============================================================================
INSERT INTO aaron_services (slug, name, category, description, internal_url, local_domain, public_domain, port, protocol, health_endpoint, container_name, managed_by)
VALUES
  ('aaron-core', 'Aaron Core', 'orchestrator', 'Sang Jenius sistem penghubung semua komponen, database, storage & event homelab', 'http://aaron-core:8090', 'aaron.homelab', 'aaron.homelabfa.online', 8090, 'http', 'http://aaron-core:8090/api/health', 'aaron-core', 'docker-compose'),
  ('postgres', 'PostgreSQL 16', 'core-db', 'Database relasional utama (aaron_core, eternal_iot, nextcloud, pap_core, psm, fadb)', 'postgres:5432', '', '', 5432, 'tcp', '', 'postgres', 'docker-compose'),
  ('mysql', 'MySQL 8.4', 'core-db', 'Database relasional aplikasi web (fadb)', 'mysql:3306', '', '', 3306, 'tcp', '', 'mysql', 'docker-compose'),
  ('redis', 'Redis 7', 'core-db', 'In-memory cache, session store & Aaron live event bus', 'redis:6379', '', '', 6379, 'tcp', '', 'redis', 'docker-compose'),
  ('minio', 'MinIO / Silo S3', 'storage', 'Object storage S3 terpusat (aaron-core, backups, images, stock-umkm, homelab-storage)', 'http://minio:9000', 'minio.homelab', 'minio.homelabfa.online', 9000, 'http', 'http://minio:9000/minio/health/live', 'minio', 'docker-compose'),
  ('nextcloud', 'Nextcloud', 'storage', 'Personal cloud drive & kolaborasi file', 'http://nextcloud:80', 'nextcloud.homelab', 'cloud.homelabfa.online', 8085, 'http', 'http://nextcloud:80/status.php', 'nextcloud', 'docker-compose'),
  ('mosquitto', 'Eclipse Mosquitto', 'iot', 'MQTT Broker utama untuk Eternal IoT & PT Industrial Collector', 'mosquitto:1883', '', '', 1883, 'tcp', '', 'mosquitto', 'docker-compose'),
  ('telegraf', 'Telegraf Agent', 'iot', 'MQTT-to-Prometheus telemetry collector', 'http://telegraf:9273', '', '', 9273, 'http', 'http://telegraf:9273/metrics', 'telegraf', 'docker-compose'),
  ('nodered', 'Node-RED & IoT Dashboards', 'iot', 'Flow automation, Eternal IoT & PT Industrial dashboards', 'http://nodered:1880', 'nodered.homelab', 'nodered.homelabfa.online', 1880, 'http', 'http://nodered:1880/api/dash/health', 'nodered', 'docker-compose'),
  ('prometheus', 'Prometheus', 'observability', 'Time-series metrics engine untuk server, container & IoT', 'http://prometheus:9090', 'prometheus.homelab', 'prom.homelabfa.online', 9090, 'http', 'http://prometheus:9090/-/healthy', 'prometheus', 'docker-compose'),
  ('node-exporter', 'Node Exporter', 'observability', 'Linux host CPU, RAM, Disk & Network metrics', 'http://node-exporter:9100', '', '', 9100, 'http', 'http://node-exporter:9100/metrics', 'node-exporter', 'docker-compose'),
  ('rapl-exporter', 'RAPL Power Exporter', 'observability', 'Sensor konsumsi daya listrik CPU (Watt) untuk kalkulasi PLN', 'http://rapl-exporter:9112', '', '', 9112, 'http', 'http://rapl-exporter:9112/metrics', 'rapl-exporter', 'docker-compose'),
  ('cadvisor', 'cAdvisor', 'observability', 'Monitoring resource Docker containers', 'http://cadvisor:8080', 'cadvisor.homelab', 'cadvisor.homelabfa.online', 8081, 'http', 'http://cadvisor:8080/healthz', 'cadvisor', 'docker-compose'),
  ('uptime-kuma', 'Uptime Kuma', 'observability', 'Status page & uptime monitoring', 'http://uptime-kuma:3001', 'kuma.homelab', 'status.homelabfa.online', 3001, 'http', 'http://uptime-kuma:3001', 'uptime-kuma', 'docker-compose'),
  ('homelab-router', 'Nginx Homelab Router', 'ingress', 'Reverse proxy LAN & Tailscale (*.homelab)', 'http://homelab-router:80', 'homelab', 'router.homelabfa.online', 8088, 'http', 'http://homelab-router:80', 'homelab_router', 'docker-compose'),
  ('homelab-dns', 'CoreDNS Local DNS', 'ingress', 'Local DNS resolver untuk domain *.homelab', 'homelab-dns:53', '', '', 53, 'udp', '', 'homelab_dns', 'docker-compose'),
  ('cloudflared', 'Cloudflare Tunnel', 'ingress', 'Zero-Trust public ingress untuk *.homelabfa.online', '', '', 'homelabfa.online', 0, 'tunnel', '', 'cloudflared', 'docker-compose'),
  ('financial-app', 'Financial App', 'web-app', 'Aplikasi manajemen keuangan pribadi', 'http://host.docker.internal:3100', 'financial-app.homelab', 'finance.homelabfa.online', 3100, 'http', 'http://host.docker.internal:3100', '', 'host'),
  ('stock-umkm', 'Stock UMKM', 'web-app', 'Aplikasi inventaris & stok UMKM (terhubung MinIO stock-umkm)', 'http://host.docker.internal:3101', 'stock-umkm.homelab', 'stock.homelabfa.online', 3101, 'http', 'http://host.docker.internal:3101', '', 'host'),
  ('archflow', 'ArchFlow', 'web-app', 'Aplikasi workflow & arsitektur sistem', 'http://host.docker.internal:3103', 'archflow.homelab', 'archflow.homelabfa.online', 3103, 'http', 'http://host.docker.internal:3103', '', 'host'),
  ('iot-device-registry', 'IoT Device Registry', 'web-app', 'Registry perangkat IoT & integrasi Eternal', 'http://host.docker.internal:3104', '', 'iot.homelabfa.online', 3104, 'http', 'http://host.docker.internal:3104', '', 'host'),
  ('tio-dashboard', 'TIO Dashboard', 'web-app', 'Frontend dashboard TIO', 'http://host.docker.internal:3010', '', 'tio.homelabfa.online', 3010, 'http', 'http://host.docker.internal:3010', '', 'host'),
  ('tio-api', 'TIO Backend API', 'web-app', 'Backend API service TIO', 'http://host.docker.internal:8010', '', 'tio-api.homelabfa.online', 8010, 'http', 'http://host.docker.internal:8010', '', 'host'),
  ('dozzle', 'Dozzle Logs', 'observability', 'Real-time Docker container log viewer', 'http://dozzle:8080', 'dozzle.homelab', 'logs.homelabfa.online', 8095, 'http', 'http://dozzle:8080', 'dozzle', 'docker-compose'),
  ('atlaspedia', 'AtlasPedia', 'web-app', 'AtlasPedia Framework Web App', 'http://host.docker.internal:3105', 'atlaspedia.homelab', 'atlaspedia.homelabfa.online', 3105, 'http', 'http://host.docker.internal:3105', 'atlaspedia-web', 'docker'),
  ('adminer', 'Adminer DB GUI', 'core-db', 'Lightweight database management GUI (PostgreSQL & MySQL)', 'http://adminer:8080', 'adminer.homelab', 'adminer.homelabfa.online', 8082, 'http', 'http://adminer:8080', 'adminer', 'docker-compose'),
  ('syncthing', 'Syncthing File Sync', 'storage', 'Continuous peer-to-peer file synchronization', 'http://syncthing:8384', 'syncthing.homelab', 'syncthing.homelabfa.online', 8384, 'http', 'http://syncthing:8384/rest/noauth/health', 'syncthing', 'docker-compose'),
  ('coolify', 'Coolify Platform', 'web-app', 'Self-hosted PaaS deployment platform', 'http://host.docker.internal:8000', '', 'coolify.homelabfa.online', 8000, 'http', 'http://host.docker.internal:8000', '', 'coolify')
ON CONFLICT (slug) DO NOTHING;

-- =============================================================================
-- Seed Initial Database Catalog Managed by Aaron Core
-- =============================================================================
INSERT INTO aaron_db_catalog (db_key, engine, host, port, database_name, owner_service, description)
VALUES
  ('pg_aaron_core', 'postgresql', 'postgres', 5432, 'aaron_core', 'aaron-core', 'Control-plane Aaron Core (services, MQTT logs, storage index, events)'),
  ('pg_eternal_iot', 'postgresql', 'postgres', 5432, 'eternal_iot', 'nodered / eternal-iot', 'Absensi NFC, perangkat ESP32 Eternal & telemetri IoT'),
  ('pg_nextcloud', 'postgresql', 'postgres', 5432, 'nextcloud', 'nextcloud', 'Metadata & file index Nextcloud'),
  ('pg_pap_core', 'postgresql', 'postgres', 5432, 'pap_core', 'pap-core', 'Personal API Platform core database'),
  ('pg_psm', 'postgresql', 'postgres', 5432, 'psm', 'psm', 'Personal Server Manager operations & deployments'),
  ('pg_fadb', 'postgresql', 'postgres', 5432, 'fadb', 'homelab', 'Default PostgreSQL database Homelab'),
  ('mysql_fadb', 'mysql', 'mysql', 3306, 'fadb', 'web-apps', 'Database MySQL 8.4 utama aplikasi web'),
  ('redis_main', 'redis', 'redis', 6379, '0', 'aaron-core / nextcloud', 'In-memory cache & pub/sub event bus'),
  ('sqlite_psm_legacy', 'sqlite', 'local', 0, 'psm.db', 'legacy-psm', 'Legacy SQLite PSM database (read/migration bridge via Aaron Core)')
ON CONFLICT (db_key) DO NOTHING;

GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO fadb;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO fadb;
