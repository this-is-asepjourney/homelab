#!/usr/bin/env bash
# =============================================================================
# Homelab Zero-Downtime Staged Orchestrator (up_homelab.sh)
# Menyalakan seluruh layanan homelab (DB, Storage, IoT/MQTT, Observability,
# Nextcloud, Ingress & DNS) secara bertahap & ter-throttle tanpa menghapus
# volume data.
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")"
export COMPOSE_PARALLEL_LIMIT=1
export DOCKER_BUILDKIT=1
export COMPOSE_DOCKER_CLI_BUILD=1

run_throttled() {
  local use_slice=false
  if [ "${1:-}" = "--slice" ]; then
    use_slice=true
    shift
  fi

  if [ "$use_slice" = true ] \
    && command -v systemd-run >/dev/null 2>&1 \
    && systemctl is-active --quiet homelab-build.slice 2>/dev/null \
    && { [ "$(id -u)" -eq 0 ] || sudo -n true 2>/dev/null; }; then
    local run_prefix=""
    [ "$(id -u)" -ne 0 ] && run_prefix="sudo"
    $run_prefix systemd-run --wait --pipe --slice=homelab-build.slice \
      --setenv="COMPOSE_PARALLEL_LIMIT=1" \
      --setenv="DOCKER_BUILDKIT=1" \
      --setenv="COMPOSE_DOCKER_CLI_BUILD=1" \
      --working-directory="$(pwd)" \
      "$@"
  else
    nice -n 15 ionice -c 2 -n 7 "$@"
  fi
}

echo "=========================================================="
echo " Homelab Staged Orchestrator (Throttled, Anti-Spike)"
echo "=========================================================="

echo "[1/5] Menyalakan Core Databases & Object Storage..."
run_throttled docker compose up -d postgres mysql redis minio minio-init
sleep 3

echo "[2/5] Menyalakan Aaron Core & IoT/MQTT Pipeline (Aaron Core, Mosquitto, Telegraf, Node-RED)..."
run_throttled --slice docker compose build aaron-core
run_throttled docker compose up -d mosquitto aaron-core telegraf nodered
sleep 3

echo "[3/5] Menyalakan Observability & Applications..."
run_throttled docker compose up -d prometheus node-exporter rapl-exporter cadvisor uptime-kuma dozzle nextcloud adminer syncthing
sleep 3

echo "[4/5] Menyalakan Ingress Router & Local DNS..."
run_throttled docker compose up -d homelab-router homelab-dns
sleep 2

echo "[5/5] Memeriksa Cloudflare Tunnel (cloudflared)..."
CF_TOKEN=""
if [ -f .env ]; then
  CF_TOKEN=$(grep -E '^CLOUDFLARE_TUNNEL_TOKEN=' .env | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true)
fi
if [ -n "${CF_TOKEN}" ]; then
  echo "      -> CLOUDFLARE_TUNNEL_TOKEN terdeteksi, menyalakan cloudflared..."
  run_throttled docker compose --profile tunnel up -d cloudflared
else
  echo "      -> CLOUDFLARE_TUNNEL_TOKEN belum diisi di .env (dilewati)."
fi

echo ""
docker compose --profile tunnel ps
echo ""
echo "Semua layanan Homelab aktif."
