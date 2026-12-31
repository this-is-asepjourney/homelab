#!/usr/bin/env bash
# =============================================================================
# Homelab Anti-Disconnect Safe Deploy Wrapper (scripts/safe-deploy.sh)
# Menjalankan build & deploy Docker Compose secara berurutan, hemat RAM,
# di dalam systemd cgroup slice (homelab-build.slice), serta tahan putus SSH!
#
# Penggunaan:
#   ./scripts/safe-deploy.sh ~/homelab aaron-core
#   ./scripts/safe-deploy.sh ~/homelab                   # semua service
#   ./scripts/safe-deploy.sh --no-build ~/homelab minio
#   ./scripts/safe-deploy.sh --no-relief ~/homelab app
#   ./scripts/safe-deploy.sh --attach                    # sambung ke log deploy terakhir
#   ./scripts/safe-deploy.sh --status                    # cek deploy yang sedang jalan
# =============================================================================
set -euo pipefail

SCRIPT_PATH="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
LOCK_FILE="/tmp/homelab-safe-deploy.lock"
LATEST_LOG_META="/tmp/homelab-deploy-latest.logpath"
OPTIONAL_CONTAINERS=("cadvisor" "dozzle" "uptime-kuma" "nextcloud")
PROTECTED_CONTAINERS=("postgres" "mysql" "redis" "minio" "mosquitto" "aaron-core" "homelab_router" "homelab_dns" "cloudflared")
RELIEF_THRESHOLD_MB=850

MODE="run"
NO_BUILD=false
NO_RELIEF=false
FOREGROUND=false
PROJECT_DIR=""
SERVICES=()

usage() {
  sed -n '2,14p' "$SCRIPT_PATH" | sed 's/^# \{0,1\}//'
  exit 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    --no-build) NO_BUILD=true; shift ;;
    --no-relief) NO_RELIEF=true; shift ;;
    --foreground) FOREGROUND=true; shift ;;
    --attach) MODE="attach"; shift ;;
    --status) MODE="status"; shift ;;
    -h|--help) usage ;;
    --) shift; while [ $# -gt 0 ]; do SERVICES+=("$1"); shift; done ;;
    -*)
      echo "[ERROR] Flag tidak dikenal: $1" >&2
      usage
      ;;
    *)
      if [ -z "$PROJECT_DIR" ]; then
        PROJECT_DIR="$1"
      else
        SERVICES+=("$1")
      fi
      shift
      ;;
  esac
done

if [ "$MODE" = "status" ]; then
  echo "=== Status Safe Deploy Homelab ==="
  if command -v systemctl >/dev/null 2>&1; then
    systemctl list-units --type=service --all "homelab-deploy-*" --no-pager 2>/dev/null || true
  fi
  if [ -f "$LATEST_LOG_META" ]; then
    LOG_PATH="$(cat "$LATEST_LOG_META" 2>/dev/null || true)"
    echo "Log terakhir: ${LOG_PATH:-'(kosong)'}"
    if [ -n "$LOG_PATH" ] && [ -f "$LOG_PATH" ]; then
      echo "--- 20 baris terakhir ---"
      tail -n 20 "$LOG_PATH"
    fi
  else
    echo "Belum ada riwayat safe-deploy di /tmp."
  fi
  exit 0
fi

if [ "$MODE" = "attach" ]; then
  if [ ! -f "$LATEST_LOG_META" ]; then
    echo "[ERROR] Tidak ditemukan log deploy terakhir ($LATEST_LOG_META)." >&2
    exit 1
  fi
  LOG_PATH="$(cat "$LATEST_LOG_META")"
  if [ ! -f "$LOG_PATH" ]; then
    echo "[ERROR] File log tidak ditemukan: $LOG_PATH" >&2
    exit 1
  fi
  echo "Menyambung ke log: $LOG_PATH (Ctrl+C hanya keluar dari tampilan log, deploy tetap jalan)"
  exec tail -n 50 -f "$LOG_PATH"
fi

if [ -z "$PROJECT_DIR" ]; then
  PROJECT_DIR="$(pwd)"
fi

if [ ! -d "$PROJECT_DIR" ]; then
  echo "[ERROR] Direktori project tidak ditemukan: $PROJECT_DIR" >&2
  exit 1
fi
PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd)"
PROJECT_SLUG="$(basename "$PROJECT_DIR" | tr -c 'a-zA-Z0-9_-' '-' | sed 's/^-*//;s/-*$//')"
[ -z "$PROJECT_SLUG" ] && PROJECT_SLUG="project"

# Mode Detached (default): tahan SIGHUP / SSH lost connection!
if [ "$FOREGROUND" = false ]; then
  TS="$(date +%Y%m%d_%H%M%S)"
  LOG_FILE="/tmp/homelab-deploy-${PROJECT_SLUG}.log"
  UNIT_NAME="homelab-deploy-${PROJECT_SLUG}-${TS}"
  echo "$LOG_FILE" > "$LATEST_LOG_META"
  : > "$LOG_FILE"

  CHILD_ARGS=("--foreground")
  [ "$NO_BUILD" = true ] && CHILD_ARGS+=("--no-build")
  [ "$NO_RELIEF" = true ] && CHILD_ARGS+=("--no-relief")
  CHILD_ARGS+=("$PROJECT_DIR")
  if [ ${#SERVICES[@]} -gt 0 ]; then
    CHILD_ARGS+=("${SERVICES[@]}")
  fi

  LAUNCHED=false
  if command -v systemd-run >/dev/null 2>&1 && { [ "$(id -u)" -eq 0 ] || sudo -n true 2>/dev/null; }; then
    RUN_PREFIX=""
    [ "$(id -u)" -ne 0 ] && RUN_PREFIX="sudo"
    SLICE_ARGS=()
    if systemctl list-unit-files homelab-build.slice >/dev/null 2>&1; then
      SLICE_ARGS=("--slice=homelab-build.slice")
    fi
    if $RUN_PREFIX systemd-run \
      --unit="$UNIT_NAME" \
      "${SLICE_ARGS[@]}" \
      --property=RemainAfterExit=no \
      --property=StandardOutput="append:${LOG_FILE}" \
      --property=StandardError="append:${LOG_FILE}" \
      /usr/bin/env bash "$SCRIPT_PATH" "${CHILD_ARGS[@]}" >/dev/null 2>&1; then
      echo "=========================================================="
      echo " Safe Deploy berjalan di background (systemd unit)"
      echo " Unit : ${UNIT_NAME}"
      echo " Slice: ${SLICE_ARGS[*]:-default}"
      echo " Log  : ${LOG_FILE}"
      echo "=========================================================="
      LAUNCHED=true
    fi
  fi

  if [ "$LAUNCHED" = false ]; then
    setsid nohup bash "$SCRIPT_PATH" "${CHILD_ARGS[@]}" >>"$LOG_FILE" 2>&1 </dev/null &
    BG_PID=$!
    echo "=========================================================="
    echo " Safe Deploy berjalan di background (setsid nohup)"
    echo " PID  : ${BG_PID}"
    echo " Log  : ${LOG_FILE}"
    echo "=========================================================="
  fi

  echo "INFO: Jika SSH terputus atau Anda tekan Ctrl+C, deploy TETAP BERJALAN."
  echo "      Untuk menyambung ulang: ./scripts/safe-deploy.sh --attach"
  echo "----------------------------------------------------------"
  sleep 1
  tail -n 20 -f "$LOG_FILE"
  exit 0
fi

# =============================================================================
# Mode Worker (--foreground): Lock + Pre-Flight + RAM Relief + Build/Up + Cleanup
# =============================================================================
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "[ERROR] Ada proses safe-deploy lain yang masih berjalan (lock: $LOCK_FILE)." >&2
  echo "        Tunggu selesai atau cek: ./scripts/safe-deploy.sh --status" >&2
  exit 1
fi

PAUSED_BY_US=()

is_protected() {
  local target="$1"
  for p in "${PROTECTED_CONTAINERS[@]}"; do
    if [ "$target" = "$p" ]; then
      return 0
    fi
  done
  return 1
}

is_requested_service() {
  local target="$1"
  for s in "${SERVICES[@]}"; do
    if [ "$target" = "$s" ]; then
      return 0
    fi
  done
  return 1
}

cleanup() {
  local exit_code=$?
  if [ ${#PAUSED_BY_US[@]} -gt 0 ]; then
    echo "[Relief] Mengaktifkan kembali container opsional yang di-pause..."
    for c in "${PAUSED_BY_US[@]}"; do
      docker unpause "$c" >/dev/null 2>&1 || true
      echo "         -> unpaused: $c"
    done
  fi
  if [ $exit_code -eq 0 ]; then
    echo "[DONE] Safe Deploy '${PROJECT_SLUG}' SELESAI dengan sukses pada $(date '+%Y-%m-%d %H:%M:%S')."
  else
    echo "[FAIL] Safe Deploy '${PROJECT_SLUG}' gagal (exit=$exit_code) pada $(date '+%Y-%m-%d %H:%M:%S')."
  fi
}
trap cleanup EXIT INT TERM

get_mem_available_mb() {
  if [ -r /proc/meminfo ]; then
    awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo
  else
    echo "2048"
  fi
}

echo "=========================================================="
echo " Safe Deploy Start: ${PROJECT_SLUG}"
echo " Dir      : ${PROJECT_DIR}"
echo " Services : ${SERVICES[*]:-(all)}"
echo " Time     : $(date '+%Y-%m-%d %H:%M:%S')"
echo "=========================================================="

# Pre-Flight Health Check (CPU clock, RAM, zram)
if [ -r /proc/cpuinfo ]; then
  AVG_MHZ=$(awk -F: '/cpu MHz/ {sum+=$2; n++} END {if (n>0) printf "%.0f", sum/n; else print "0"}' /proc/cpuinfo)
  echo "[Pre-Flight] CPU Avg: ${AVG_MHZ} MHz"
  if [ "${AVG_MHZ:-0}" -gt 0 ] && [ "${AVG_MHZ:-0}" -le 950 ]; then
    echo "[WARNING] CPU terkunci di ~${AVG_MHZ} MHz! Build bisa 4-5x lebih lambat. Cek: ./scripts/check-cpu-health.sh"
  fi
fi
ZRAM_STATE="$(swapon --show=NAME 2>/dev/null | grep -q zram && echo 'AKTIF' || echo 'NONAKTIF')"
echo "[Pre-Flight] zram: ${ZRAM_STATE}"

cd "$PROJECT_DIR"
export COMPOSE_PARALLEL_LIMIT=1
export DOCKER_BUILDKIT=1
export COMPOSE_DOCKER_CLI_BUILD=1
export BUILDKIT_PROGRESS=plain
export BUILDKIT_STEP_LOG_MAX_SIZE=10485760
export MAKEFLAGS="-j1"
export NODE_OPTIONS="${NODE_OPTIONS:---max-old-space-size=512}"

MEM_AVAIL_MB="$(get_mem_available_mb)"
echo "[Mem] MemAvailable saat ini: ${MEM_AVAIL_MB} MB (ambang relief: ${RELIEF_THRESHOLD_MB} MB)"

if [ "$NO_RELIEF" = false ] && [ "$NO_BUILD" = false ] && [ "$MEM_AVAIL_MB" -lt "$RELIEF_THRESHOLD_MB" ]; then
  echo "[Relief] RAM lega rendah (< ${RELIEF_THRESHOLD_MB} MB). Me-pause sementara container opsional..."
  for c in "${OPTIONAL_CONTAINERS[@]}"; do
    if is_protected "$c" || is_requested_service "$c"; then
      continue
    fi
    STATE="$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo 'absent')"
    if [ "$STATE" = "running" ]; then
      if docker pause "$c" >/dev/null 2>&1; then
        PAUSED_BY_US+=("$c")
        echo "         -> paused sementara: $c"
      fi
    fi
  done
  sleep 2
  echo "[Mem] MemAvailable setelah relief: $(get_mem_available_mb) MB"
fi

# Gunakan nice + ionice agar SSH, Tailscale, DB, dan Router tetap responsif
THROTTLE_CMD=()
if command -v nice >/dev/null 2>&1; then
  THROTTLE_CMD+=("nice" "-n" "15")
fi
if command -v ionice >/dev/null 2>&1; then
  THROTTLE_CMD+=("ionice" "-c" "2" "-n" "7")
fi

# 1. Tahap Build (sequential per service, tanpa paralelisme tinggi)
if [ "$NO_BUILD" = false ]; then
  SUPPORTS_BUILD_MEM=false
  if docker compose build --help 2>&1 | grep -q -- '--memory'; then
    SUPPORTS_BUILD_MEM=true
  fi

  BUILD_TARGETS=()
  if [ ${#SERVICES[@]} -gt 0 ]; then
    BUILD_TARGETS=("${SERVICES[@]}")
  else
    while IFS= read -r svc; do
      [ -n "$svc" ] && BUILD_TARGETS+=("$svc")
    done < <(docker compose config --services 2>/dev/null || true)
  fi

  if [ ${#BUILD_TARGETS[@]} -gt 0 ]; then
    for svc in "${BUILD_TARGETS[@]}"; do
      echo "[Build] Memproses service: ${svc} (NODE_OPTIONS=${NODE_OPTIONS}) ..."
      if [ "$SUPPORTS_BUILD_MEM" = true ]; then
        if ! "${THROTTLE_CMD[@]}" docker compose build --memory 768m "$svc"; then
          echo "[Build] Fallback build tanpa flag --memory untuk ${svc}..."
          "${THROTTLE_CMD[@]}" docker compose build "$svc"
        fi
      else
        "${THROTTLE_CMD[@]}" docker compose build "$svc"
      fi
    done
  else
    echo "[Build] Tidak ada service terdeteksi untuk di-build, lanjut ke up."
  fi
fi

# 2. Tahap Up (aman: TIDAK PERNAH memakai -v atau down -v)
echo "[Up] Menjalankan docker compose up -d --remove-orphans ${SERVICES[*]:-} ..."
if [ ${#SERVICES[@]} -gt 0 ]; then
  "${THROTTLE_CMD[@]}" docker compose up -d --remove-orphans "${SERVICES[@]}"
else
  "${THROTTLE_CMD[@]}" docker compose up -d --remove-orphans
fi

# 3. Bersihkan dangling images hasil build agar disk tidak penuh
echo "[Cleanup] Membersihkan dangling images..."
docker image prune -f >/dev/null 2>&1 || true

echo ""
echo "=== Status Container ==="
docker compose ps
echo ""
echo "=== Status Memori Host ==="
free -h || true
