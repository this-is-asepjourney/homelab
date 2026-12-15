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

echo "[1/4] Menyalakan Core Databases & Object Storage..."
docker compose up -d postgres mysql redis minio minio-init

echo "[2/4] Menyalakan IoT & Messaging Pipeline (Mosquitto, Telegraf, Node-RED)..."
docker compose up -d mosquitto telegraf nodered

echo "[3/4] Menyalakan Observability & Applications..."
docker compose up -d prometheus node-exporter rapl-exporter cadvisor uptime-kuma nextcloud

echo "[4/4] Menyalakan Ingress Router & Local DNS..."
docker compose up -d homelab-router homelab-dns

echo ""
docker compose ps
echo ""
echo "✅ Semua layanan Homelab aktif (tanpa PAP & PSM)."
