#!/usr/bin/env bash
# =============================================================================
# Homelab Host Hardening Script (Ubuntu Server) — Idempotent & Safe
# Mengatur UFW (LAN + Tailscale only), Fail2ban (sshd), unattended-upgrades,
# dan memverifikasi kesiapan SSH Key tanpa mengunci akses Anda.
#
# Penggunaan:
#   ./scripts/harden-homelab-host.sh --dry-run   # preview tanpa ubah sistem
#   ./scripts/harden-homelab-host.sh             # terapkan hardening
# =============================================================================
set -euo pipefail

DRY_RUN=false
if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=true
fi

LAN_SUBNET="${LAN_SUBNET:-192.168.25.0/24}"
TS_SUBNET="${TS_SUBNET:-100.64.0.0/10}"

run_cmd() {
  if [ "${DRY_RUN}" = "true" ]; then
    echo "  [DRY-RUN] $*"
  else
    "$@"
  fi
}

if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
else
  SUDO=""
fi

echo "=========================================================="
echo " Homelab Ubuntu Host Hardening (LAN + Tailscale Only)"
echo "=========================================================="
echo "Mode      : $([ "${DRY_RUN}" = "true" ] && echo 'DRY-RUN (preview)' || echo 'APPLY (live)')"
echo "LAN CIDR  : ${LAN_SUBNET}"
echo "TS  CIDR  : ${TS_SUBNET}"
echo "----------------------------------------------------------"

echo "[1/4] Memasang paket keamanan (ufw, fail2ban, unattended-upgrades)..."
run_cmd ${SUDO} apt-get update -qq
run_cmd ${SUDO} apt-get install -y -qq ufw fail2ban unattended-upgrades

echo "[2/4] Mengonfigurasi Firewall UFW (tidak ada port dibuka ke WAN publik)..."
run_cmd ${SUDO} ufw default deny incoming
run_cmd ${SUDO} ufw default allow outgoing
# Izinkan SSH hanya dari LAN dan Tailscale
run_cmd ${SUDO} ufw allow from "${LAN_SUBNET}" to any port 22 proto tcp comment "SSH LAN"
run_cmd ${SUDO} ufw allow from "${TS_SUBNET}" to any port 22 proto tcp comment "SSH Tailscale"
# Izinkan trafik internal homelab dari LAN & Tailscale (akses publik hanya lewat Cloudflare Tunnel outbound!)
run_cmd ${SUDO} ufw allow from "${LAN_SUBNET}" comment "Homelab LAN subnet"
run_cmd ${SUDO} ufw allow from "${TS_SUBNET}" comment "Homelab Tailscale subnet"
# Izinkan Docker bridge menjangkau host.docker.internal (untuk tunnel & proxy lokal)
run_cmd ${SUDO} ufw allow from 172.16.0.0/12 comment "Docker bridge to host"
if [ "${DRY_RUN}" = "true" ]; then
  echo "  [DRY-RUN] sudo ufw --force enable"
else
  ${SUDO} ufw --force enable
  ${SUDO} ufw status numbered
fi

echo "[3/4] Mengaktifkan Fail2ban (sshd jail) & Unattended-Upgrades..."
run_cmd ${SUDO} systemctl enable --now fail2ban
run_cmd ${SUDO} systemctl enable --now unattended-upgrades

echo "[4/4] Memeriksa kesiapan SSH Key..."
AUTH_KEYS="${HOME}/.ssh/authorized_keys"
if [ -f "${AUTH_KEYS}" ] && [ -s "${AUTH_KEYS}" ]; then
  echo "  OK: ${AUTH_KEYS} ditemukan dan berisi key."
  echo "  Langkah manual opsional (setelah yakin SSH key login berhasil):"
  echo "    sudo tee /etc/ssh/sshd_config.d/99-homelab-hardening.conf <<<$'PasswordAuthentication no\nPermitRootLogin no'"
  echo "    sudo sshd -t && sudo systemctl reload ssh"
else
  echo "  PERINGATAN: ${AUTH_KEYS} belum ada/kosong!"
  echo "  JANGAN matikan PasswordAuthentication sebelum menambahkan SSH public key Anda."
fi

echo "=========================================================="
echo "Selesai! Router rumah tetap TANPA port forwarding (Cloudflare Tunnel outbound saja)."
