#!/usr/bin/env bash
# =============================================================================
# Homelab Cloudflare Tunnel Setup Helper (Zero Trust Free Tier)
# Mengotomatiskan setup lokal tunnel di server fa:
#   1. Memastikan CLOUDFLARE_TUNNEL_TOKEN & CLOUDFLARE_DOMAIN tersimpan di .env
#   2. Menyalakan / me-recreate container cloudflared di network homelab
#   3. Menampilkan mapping Public Hostnames siap salin ke Cloudflare Dashboard
#   4. (Opsional) Konfigurasi Nextcloud occ untuk domain publik
#   5. (Opsional) Memasang systemd timer mingguan untuk update-cloudflared.sh
#
# Penggunaan:
#   ./scripts/setup-cloudflare-tunnel.sh
#   ./scripts/setup-cloudflare-tunnel.sh --install-updater
# =============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

ENV_FILE="${ROOT_DIR}/.env"
INSTALL_UPDATER=false
if [ "${1:-}" = "--install-updater" ]; then
  INSTALL_UPDATER=true
fi

get_env() {
  local key="$1"
  if [ -f "${ENV_FILE}" ]; then
    grep -E "^${key}=" "${ENV_FILE}" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true
  fi
}

set_env() {
  local key="$1"
  local val="$2"
  touch "${ENV_FILE}"
  if grep -qE "^${key}=" "${ENV_FILE}"; then
    sed -i "s|^${key}=.*|${key}=${val}|" "${ENV_FILE}"
  else
    printf '\n%s=%s\n' "${key}" "${val}" >> "${ENV_FILE}"
  fi
}

echo "=========================================================="
echo " Homelab Cloudflare Tunnel Setup (Zero Trust Free Tier)"
echo "=========================================================="

# 1. Baca atau minta CLOUDFLARE_TUNNEL_TOKEN
TOKEN="$(get_env CLOUDFLARE_TUNNEL_TOKEN)"
if [ -z "${TOKEN}" ]; then
  read -r -p "Paste CLOUDFLARE_TUNNEL_TOKEN (eyJh...): " TOKEN
  TOKEN="$(echo "${TOKEN}" | tr -d '[:space:]')"
  if [ -z "${TOKEN}" ]; then
    echo "ERROR: Token tidak boleh kosong."
    exit 1
  fi
  set_env "CLOUDFLARE_TUNNEL_TOKEN" "${TOKEN}"
  echo "[OK] CLOUDFLARE_TUNNEL_TOKEN disimpan ke ${ENV_FILE}"
else
  echo "[OK] CLOUDFLARE_TUNNEL_TOKEN sudah ada di ${ENV_FILE}"
fi

# 2. Baca atau minta CLOUDFLARE_DOMAIN (default: homelabfa.online)
DOMAIN="$(get_env CLOUDFLARE_DOMAIN)"
if [ -z "${DOMAIN}" ]; then
  DOMAIN="homelabfa.online"
  set_env "CLOUDFLARE_DOMAIN" "${DOMAIN}"
  echo "[OK] CLOUDFLARE_DOMAIN diset ke ${DOMAIN}"
fi

# 3. Jika domain diisi, set default NEXTCLOUD_PUBLIC_DOMAIN bila belum ada
if [ -n "${DOMAIN}" ] && [ -z "$(get_env NEXTCLOUD_PUBLIC_DOMAIN)" ]; then
  set_env "NEXTCLOUD_PUBLIC_DOMAIN" "cloud.${DOMAIN}"
fi

# 4. Jalankan cloudflared melalui Compose (network: homelab)
echo ""
echo "[1/3] Menarik image terbaru & menyalakan cloudflared..."
docker compose --profile tunnel pull cloudflared
docker compose --profile tunnel up -d --force-recreate cloudflared

sleep 4
echo ""
echo "[2/3] Status & log koneksi terakhir:"
docker compose --profile tunnel ps cloudflared
docker logs --tail 10 cloudflared 2>&1 || true

# 5. Konfigurasi Nextcloud occ jika domain tersedia & container nextcloud running
NC_DOMAIN="$(get_env NEXTCLOUD_PUBLIC_DOMAIN)"
if [ -n "${NC_DOMAIN}" ] && docker ps --format '{{.Names}}' | grep -qx 'nextcloud'; then
  echo ""
  echo "[3/3] Sinkronisasi domain publik Nextcloud (${NC_DOMAIN})..."
  docker exec -u www-data nextcloud php occ config:system:set trusted_domains 10 --value="${NC_DOMAIN}" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:system:set overwriteprotocol --value="https" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:system:set overwritehost --value="${NC_DOMAIN}" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:system:set trusted_proxies 0 --value="172.16.0.0/12" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:system:set trusted_proxies 1 --value="192.168.0.0/16" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:system:set forwarded_for_headers 0 --value="HTTP_X_FORWARDED_FOR" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:system:set forwarded_for_headers 1 --value="HTTP_CF_CONNECTING_IP" >/dev/null 2>&1 || true
  docker exec -u www-data nextcloud php occ config:app:set files max_chunk_size --value 52428800 >/dev/null 2>&1 || true
  echo "[OK] Nextcloud config diperbarui (HTTPS, trusted_domains, chunk 50MB untuk limit 100MB Cloudflare Free)."
fi

# 6. Auto-sync hostname jika CLOUDFLARE_API_TOKEN tersedia, jika tidak tampilkan tabel manual
if [ -n "$(get_env CLOUDFLARE_API_TOKEN)" ] && [ -x "${ROOT_DIR}/scripts/sync-cloudflare-routes.sh" ]; then
  echo ""
  echo "CLOUDFLARE_API_TOKEN terdeteksi -> menjalankan sync hostname otomatis..."
  "${ROOT_DIR}/scripts/sync-cloudflare-routes.sh"
fi

D="${DOMAIN:-homelabfa.online}"
echo ""
echo "=========================================================="
echo " Public Hostnames (Cloudflare One > Networks > Tunnels)"
echo "=========================================================="
printf "  %-22s -> HTTP  %s\n" "cloud.${D}"    "nextcloud:80              (Publik + 2FA Nextcloud)"
printf "  %-22s -> HTTP  %s\n" "status.${D}"   "uptime-kuma:3001          (Status Page / Access OTP)"
printf "  %-22s -> HTTP  %s\n" "nodered.${D}"  "nodered:1880              (WAJIB Access OTP)"
printf "  %-22s -> HTTP  %s\n" "minio.${D}"    "minio:9001                (WAJIB Access OTP)"
printf "  %-22s -> HTTP  %s\n" "s3.${D}"       "minio:9000                (Public bucket saja)"
printf "  %-22s -> HTTP  %s\n" "prom.${D}"     "prometheus:9090           (WAJIB Access OTP)"
printf "  %-22s -> HTTP  %s\n" "cadvisor.${D}" "cadvisor:8080             (WAJIB Access OTP)"
printf "  %-22s -> HTTP  %s\n" "finance.${D}"  "host.docker.internal:3100 (financial-app)"
printf "  %-22s -> HTTP  %s\n" "stock.${D}"    "host.docker.internal:3101 (stock-umkm)"
printf "  %-22s -> HTTP  %s\n" "archflow.${D}" "host.docker.internal:3103 (archflow)"
printf "  %-22s -> HTTP  %s\n" "iot.${D}"      "host.docker.internal:3104 (iot-device-registry)"
printf "  %-22s -> HTTP  %s\n" "logs.${D}"     "host.docker.internal:8095 (dozzle - WAJIB Access OTP)"
printf "  %-22s -> HTTP  %s\n" "coolify.${D}"  "host.docker.internal:8000 (coolify - WAJIB Access OTP)"
echo "=========================================================="
echo " SSL/TLS Mode di Cloudflare Dashboard: Full atau Full (strict)"
echo ""

# 7. Pasang systemd timer mingguan untuk auto-update cloudflared (opsional)
if [ "${INSTALL_UPDATER}" = true ]; then
  echo "Memasang systemd timer mingguan untuk scripts/update-cloudflared.sh..."
  chmod +x "${ROOT_DIR}/scripts/update-cloudflared.sh"
  sudo tee /etc/systemd/system/cloudflared-updater.service >/dev/null <<EOF
[Unit]
Description=Update cloudflared Docker container if a newer image is available
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=${ROOT_DIR}
ExecStart=${ROOT_DIR}/scripts/update-cloudflared.sh
EOF
  sudo tee /etc/systemd/system/cloudflared-updater.timer >/dev/null <<'EOF'
[Unit]
Description=Weekly check and update for cloudflared container

[Timer]
OnCalendar=Sun *-*-* 04:00:00
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now cloudflared-updater.timer
  echo "[OK] Timer cloudflared-updater.timer aktif (Minggu 04:00 WIB)."
fi
