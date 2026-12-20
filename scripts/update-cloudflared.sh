#!/usr/bin/env bash
# =============================================================================
# Cloudflare Tunnel (cloudflared) Safe Updater — Homelab
# Menarik image cloudflare/cloudflared:latest terbaru dan me-recreate container
# HANYA jika image digest berubah (meminimalkan downtime tunnel).
#
# Penggunaan:
#   ./scripts/update-cloudflared.sh          # Pull & update jika ada versi baru
#   ./scripts/update-cloudflared.sh --check  # Cek saja tanpa restart container
# =============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

SERVICE_NAME="cloudflared"
CONTAINER_NAME="cloudflared"
IMAGE="cloudflare/cloudflared:latest"
CHECK_ONLY=false

if [ "${1:-}" = "--check" ]; then
  CHECK_ONLY=true
fi

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

# 1. Pastikan file .env & CLOUDFLARE_TUNNEL_TOKEN tersedia
if [ ! -f "${ROOT_DIR}/.env" ]; then
  log "ERROR: File .env tidak ditemukan di ${ROOT_DIR}/.env"
  exit 1
fi

TOKEN_VAL=$(grep -E '^CLOUDFLARE_TUNNEL_TOKEN=' "${ROOT_DIR}/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true)
if [ -z "${TOKEN_VAL}" ]; then
  log "ERROR: CLOUDFLARE_TUNNEL_TOKEN belum diisi di ${ROOT_DIR}/.env"
  exit 1
fi

# 2. Catat image ID & versi saat ini
OLD_IMAGE_ID="$(docker image inspect -f '{{.Id}}' "${IMAGE}" 2>/dev/null || echo 'none')"
OLD_RUNNING_ID="$(docker container inspect -f '{{.Image}}' "${CONTAINER_NAME}" 2>/dev/null || echo 'none')"
OLD_VERSION="$(docker exec "${CONTAINER_NAME}" cloudflared --version 2>/dev/null | head -n 1 || echo 'tidak berjalan')"

log "Image lokal saat ini : ${OLD_IMAGE_ID}"
log "Versi cloudflared    : ${OLD_VERSION}"

# 3. Tarik image terbaru
log "Menarik image terbaru (${IMAGE})..."
docker compose --profile tunnel pull "${SERVICE_NAME}"

NEW_IMAGE_ID="$(docker image inspect -f '{{.Id}}' "${IMAGE}" 2>/dev/null || echo 'none')"
log "Image terbaru        : ${NEW_IMAGE_ID}"

# 4. Bandingkan image ID — skip jika sudah terbaru
if [ "${OLD_RUNNING_ID}" = "${NEW_IMAGE_ID}" ] && [ "${NEW_IMAGE_ID}" != "none" ]; then
  log "OK: Container ${CONTAINER_NAME} sudah menjalankan image terbaru. Tidak perlu restart."
  exit 0
fi

if [ "${CHECK_ONLY}" = true ]; then
  log "UPDATE TERSEDIA: image baru siap diterapkan (${OLD_RUNNING_ID} -> ${NEW_IMAGE_ID})."
  log "Jalankan ulang tanpa --check untuk menerapkan update."
  exit 0
fi

# 5. Recreate hanya container cloudflared tanpa mengganggu layanan homelab lain
log "Memperbarui container ${CONTAINER_NAME}..."
docker compose --profile tunnel up -d --no-deps --force-recreate "${SERVICE_NAME}"

sleep 5
NEW_VERSION="$(docker exec "${CONTAINER_NAME}" cloudflared --version 2>/dev/null | head -n 1 || echo 'unknown')"
STATUS="$(docker container inspect -f '{{.State.Status}}' "${CONTAINER_NAME}" 2>/dev/null || echo 'unknown')"

log "Status container     : ${STATUS}"
log "Versi terbaru        : ${NEW_VERSION}"

if [ "${STATUS}" != "running" ]; then
  log "WARNING: Container ${CONTAINER_NAME} tidak berstatus running! Cek log:"
  docker logs --tail 30 "${CONTAINER_NAME}" || true
  exit 1
fi

# 6. Bersihkan image dangling lama (tanpa menyentuh volume)
if [ "${OLD_IMAGE_ID}" != "none" ] && [ "${OLD_IMAGE_ID}" != "${NEW_IMAGE_ID}" ]; then
  docker image rm "${OLD_IMAGE_ID}" >/dev/null 2>&1 || true
fi

log "Selesai! Log koneksi terbaru:"
docker logs --tail 10 "${CONTAINER_NAME}" 2>&1 || true
