#!/usr/bin/env bash
# =============================================================================
# Homelab RAM Stack Profile Switcher (scripts/stack-profile.sh)
# Mengatur layanan mana yang aktif sesuai kondisi RAM Mini PC (3.2 GiB).
# TIDAK PERNAH menghapus volume data (-v / down -v dilarang).
#
# Penggunaan:
#   ./scripts/stack-profile.sh status   # tampilkan RAM, CPU MHz & top container
#   ./scripts/stack-profile.sh core     # mode hemat ekstrem (~700-1000 MB RAM lega)
#   ./scripts/stack-profile.sh iot      # mode harian optimal i3-7100 (~500-700 MB lega)
#   ./scripts/stack-profile.sh full     # nyalakan seluruh layanan homelab
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HOMELAB_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROFILE="${1:-status}"

CORE_SERVICES=("postgres" "redis" "minio" "mosquitto" "aaron-core" "homelab-router" "homelab-dns")
IOT_EXTRA=("mysql" "nodered" "telegraf" "prometheus" "node-exporter" "rapl-exporter")
OPTIONAL_HEAVY=("nextcloud" "cadvisor" "uptime-kuma" "dozzle")

cd "$HOMELAB_DIR"
export COMPOSE_PARALLEL_LIMIT=1

print_status() {
  echo "=========================================================="
  echo " Homelab Stack Profile Status"
  echo "=========================================================="
  if [ -r /proc/cpuinfo ]; then
    AVG_MHZ=$(awk -F: '/cpu MHz/ {sum+=$2; n++} END {if (n>0) printf "%.0f", sum/n; else print "N/A"}' /proc/cpuinfo)
    echo "CPU Clock Avg : ${AVG_MHZ} MHz"
  fi
  echo ""
  free -h || true
  echo ""
  swapon --show || true
  echo ""
  RUNNING=$(docker ps -q 2>/dev/null | wc -l | tr -d ' ')
  TOTAL=$(docker ps -aq 2>/dev/null | wc -l | tr -d ' ')
  echo "Containers    : ${RUNNING} running / ${TOTAL} total"
  echo "--- Top 8 Container berdasarkan RAM ---"
  docker stats --no-stream --format "table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.CPUPerc}}" 2>/dev/null \
    | head -n 9 || true
  echo "=========================================================="
}

stop_services() {
  local targets=("$@")
  for svc in "${targets[@]}"; do
    docker compose stop "$svc" >/dev/null 2>&1 || true
    echo "  -> stopped: $svc"
  done
}

start_services() {
  local targets=("$@")
  nice -n 15 ionice -c 2 -n 7 docker compose up -d "${targets[@]}"
}

case "$PROFILE" in
  status)
    print_status
    ;;
  core)
    echo "[Profile: CORE] Membebaskan RAM maksimal untuk deploy/build berat..."
    stop_services "${OPTIONAL_HEAVY[@]}" "${IOT_EXTRA[@]}"
    start_services "${CORE_SERVICES[@]}"
    echo ""
    print_status
    ;;
  iot)
    echo "[Profile: IOT] Mode harian optimal untuk i3-7100 (3.2 GiB RAM)..."
    stop_services "${OPTIONAL_HEAVY[@]}"
    start_services "${CORE_SERVICES[@]}" "${IOT_EXTRA[@]}"
    echo ""
    print_status
    ;;
  full)
    echo "[Profile: FULL] Menyalakan seluruh stack homelab secara bertahap..."
    start_services "${CORE_SERVICES[@]}"
    sleep 2
    start_services "${IOT_EXTRA[@]}"
    sleep 2
    start_services "${OPTIONAL_HEAVY[@]}"
    echo ""
    print_status
    ;;
  -h|--help)
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *)
    echo "[ERROR] Profile tidak dikenal: '$PROFILE'. Gunakan: status | core | iot | full" >&2
    exit 1
    ;;
esac
