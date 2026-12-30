#!/usr/bin/env bash
# =============================================================================
# Homelab Zero-Downtime Staged Orchestrator (up_homelab.sh)
# Menyalakan seluruh layanan homelab (DB, Storage, IoT/MQTT, Observability,
# Nextcloud, Ingress & DNS) secara bertahap tanpa menghapus volume data.
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")"
export COMPOSE_PARALLEL_LIMIT=2

echo "=========================================================="
echo " Homelab Staged Orchestrator (Standalone Stack)"
echo "=========================================================="

echo "[1/5] Menyalakan Core Databases & Object Storage..."
docker compose up -d postgres mysql redis minio minio-init

echo "[2/5] Menyalakan Aaron Core & IoT/MQTT Pipeline (Aaron Core, Mosquitto, Telegraf, Node-RED)..."
docker compose up -d --build mosquitto aaron-core telegraf nodered

echo "[3/5] Menyalakan Observability & Applications..."
docker compose up -d prometheus node-exporter rapl-exporter cadvisor uptime-kuma dozzle nextcloud adminer syncthing

echo "[4/5] Menyalakan Ingress Router & Local DNS..."
docker compose up -d homelab-router homelab-dns

echo "[5/5] Memeriksa Cloudflare Tunnel (cloudflared)..."
CF_TOKEN=""
if [ -f .env ]; then
  CF_TOKEN=$(grep -E '^CLOUDFLARE_TUNNEL_TOKEN=' .env | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true)
fi
if [ -n "${CF_TOKEN}" ]; then
  echo "      -> CLOUDFLARE_TUNNEL_TOKEN terdeteksi, menyalakan cloudflared..."
  docker compose --profile tunnel up -d cloudflared
else
  echo "      -> CLOUDFLARE_TUNNEL_TOKEN belum diisi di .env (dilewati)."
fi

echo ""
docker compose --profile tunnel ps
echo ""
echo "✅ Semua layanan Homelab aktif."
