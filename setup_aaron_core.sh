#!/usr/bin/env bash
# =============================================================================
# setup_aaron_core.sh — Deploy & Inisialisasi Aaron Core di Server Homelab
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")"

echo "=== [1/4] Memastikan Database aaron_core & Schema Terbuat di PostgreSQL ==="
docker compose up -d postgres redis minio minio-init mosquitto
docker compose exec -T postgres psql -U "${POSTGRES_USER:-fadb}" -d postgres -c "CREATE DATABASE aaron_core OWNER ${POSTGRES_USER:-fadb};" 2>/dev/null || true
docker compose exec -T postgres psql -U "${POSTGRES_USER:-fadb}" -d postgres -c "GRANT ALL PRIVILEGES ON DATABASE aaron_core TO ${POSTGRES_USER:-fadb};" 2>/dev/null || true
docker compose exec -T postgres psql -U "${POSTGRES_USER:-fadb}" -d aaron_core -f /docker-entrypoint-initdb.d/03-aaron-core.sql

echo "=== [2/4] Build & Jalankan Aaron Core ==="
docker compose up -d --build aaron-core

echo "=== [3/4] Restart Node-RED, Prometheus & Nginx Router agar Terhubung ke Aaron Core ==="
docker compose up -d nodered prometheus homelab-router homelab-dns
docker compose restart nodered prometheus homelab-router homelab-dns

echo "=== [4/4] Verifikasi Status Kontainer ==="
docker compose ps aaron-core nodered postgres mysql redis minio mosquitto prometheus homelab-router

echo ""
echo "✅ Aaron Core berhasil dijalankan!"
echo "• Aaron Core Dashboard : http://aaron.homelab (atau http://${SERVER_LAN_IP:-192.168.25.105}:${AARON_PORT:-8090})"
echo "• Node-RED MQTT Logs   : http://nodered.homelab/dashboard/mqtt"
echo "• Prometheus Metrics   : http://prometheus.homelab/targets"
