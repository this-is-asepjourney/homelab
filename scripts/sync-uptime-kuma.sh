#!/usr/bin/env bash
# =============================================================================
# Sync Monitor Uptime Kuma Otomatis dari Docker (Nama Container + IP Lokal Saja)
# - Tidak lagi memakai domain publik (cloudflared/routes.json)
# - Nama monitor persis mengikuti nama container Docker (aaron-core, nextcloud, dll.)
# - Target memakai SERVER_LAN_IP + HostPort (termasuk container yang sedang stopped)
#
# Penggunaan:
#   ./scripts/sync-uptime-kuma.sh --dry-run
#   ./scripts/sync-uptime-kuma.sh --dry-run --include-internal
#   KUMA_USER=admin KUMA_PASS='password_anda' ./scripts/sync-uptime-kuma.sh
#   KUMA_USER=admin KUMA_PASS='password_anda' ./scripts/sync-uptime-kuma.sh --prune
#   ./scripts/sync-uptime-kuma.sh --dry-run --inspect-file ./sample.json
# =============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

get_env() {
  local key="$1"
  if [ -f "${ROOT_DIR}/.env" ]; then
    grep -E "^${key}=" "${ROOT_DIR}/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true
  fi
}

DRY_RUN="false"
INSPECT_FILE=""
PASS_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN="true"
      PASS_ARGS+=("$1")
      shift
      ;;
    --prune|--keep-legacy|--include-internal)
      PASS_ARGS+=("$1")
      shift
      ;;
    --inspect-file)
      INSPECT_FILE="${2:-}"
      shift 2
      ;;
    -h|--help)
      sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "ERROR: Argumen tidak dikenal: $1" >&2
      exit 1
      ;;
  esac
done

SERVER_LAN_IP="${SERVER_LAN_IP:-$(get_env SERVER_LAN_IP)}"
SERVER_LAN_IP="${SERVER_LAN_IP:-192.168.25.105}"
KUMA_URL="${KUMA_URL:-$(get_env KUMA_URL)}"
KUMA_URL="${KUMA_URL:-http://uptime-kuma:3001}"
KUMA_USER="${KUMA_USER:-$(get_env KUMA_USER)}"
KUMA_PASS="${KUMA_PASS:-$(get_env KUMA_PASS)}"

if [ "${DRY_RUN}" = "false" ] && { [ -z "${KUMA_USER}" ] || [ -z "${KUMA_PASS}" ]; }; then
  echo "ERROR: Isi KUMA_USER dan KUMA_PASS (via env atau di .env)." >&2
  echo "Contoh: KUMA_USER=admin KUMA_PASS='rahasia' ./scripts/sync-uptime-kuma.sh" >&2
  exit 1
fi

TMP_INSPECT=""
cleanup() {
  if [ -n "${TMP_INSPECT}" ] && [ -f "${TMP_INSPECT}" ]; then
    rm -f "${TMP_INSPECT}"
  fi
}
trap cleanup EXIT

if [ -z "${INSPECT_FILE}" ]; then
  TMP_INSPECT="$(mktemp /tmp/kuma-docker-inspect.XXXXXX.json)"
  CONTAINERS="$(docker ps -a -q)"
  if [ -n "${CONTAINERS}" ]; then
    # shellcheck disable=SC2086
    docker inspect ${CONTAINERS} > "${TMP_INSPECT}"
  else
    echo "[]" > "${TMP_INSPECT}"
  fi
  INSPECT_FILE="${TMP_INSPECT}"
fi

ABS_INSPECT="$(cd "$(dirname "${INSPECT_FILE}")" && pwd)/$(basename "${INSPECT_FILE}")"

if [ "${DRY_RUN}" = "true" ]; then
  if command -v python3 >/dev/null 2>&1; then
    SERVER_LAN_IP="${SERVER_LAN_IP}" KUMA_URL="${KUMA_URL}" \
      python3 "${ROOT_DIR}/scripts/uptime_kuma_sync.py" \
      --inspect-file "${ABS_INSPECT}" \
      "${PASS_ARGS[@]}"
  else
    docker run --rm -i \
      -v "${ROOT_DIR}/scripts:/scripts:ro" \
      -v "${ABS_INSPECT}:/inspect.json:ro" \
      -e SERVER_LAN_IP="${SERVER_LAN_IP}" \
      -e KUMA_URL="${KUMA_URL}" \
      python:3.12-alpine python /scripts/uptime_kuma_sync.py \
      --inspect-file /inspect.json \
      "${PASS_ARGS[@]}"
  fi
else
  docker run --rm -i --network homelab \
    -v "${ROOT_DIR}/scripts:/scripts:ro" \
    -v "${ABS_INSPECT}:/inspect.json:ro" \
    -e SERVER_LAN_IP="${SERVER_LAN_IP}" \
    -e KUMA_URL="${KUMA_URL}" \
    -e KUMA_USER="${KUMA_USER}" \
    -e KUMA_PASS="${KUMA_PASS}" \
    python:3.12-alpine sh -c "pip install --quiet --no-cache-dir uptime-kuma-api && python /scripts/uptime_kuma_sync.py --inspect-file /inspect.json \"\$@\"" -- "${PASS_ARGS[@]}"
fi
