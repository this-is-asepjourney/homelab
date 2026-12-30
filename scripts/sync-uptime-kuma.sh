#!/usr/bin/env bash
# =============================================================================
# Sync Semua Monitor Homelab ke Uptime Kuma secara Otomatis & Idempoten
# Membaca daftar public hostname dari cloudflared/routes.json + daftar layanan
# internal Docker/DB/IoT/Observability, lalu membuat monitor yang belum ada
# (aman dijalankan berulang kali, tidak membuat duplikat).
#
# Penggunaan:
#   ./scripts/sync-uptime-kuma.sh --dry-run
#   KUMA_USER=admin KUMA_PASS='password_anda' ./scripts/sync-uptime-kuma.sh
# =============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

DRY_RUN="false"
if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN="true"
fi

get_env() {
  local key="$1"
  if [ -f "${ROOT_DIR}/.env" ]; then
    grep -E "^${key}=" "${ROOT_DIR}/.env" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true
  fi
}

KUMA_URL="${KUMA_URL:-$(get_env KUMA_URL)}"
KUMA_URL="${KUMA_URL:-http://uptime-kuma:3001}"
KUMA_USER="${KUMA_USER:-$(get_env KUMA_USER)}"
KUMA_PASS="${KUMA_PASS:-$(get_env KUMA_PASS)}"
DOMAIN="${CLOUDFLARE_DOMAIN:-$(get_env CLOUDFLARE_DOMAIN)}"
DOMAIN="${DOMAIN:-homelabfa.online}"

if [ "${DRY_RUN}" = "false" ] && { [ -z "${KUMA_USER}" ] || [ -z "${KUMA_PASS}" ]; }; then
  echo "ERROR: Isi KUMA_USER dan KUMA_PASS (via env atau di .env)."
  echo "Contoh: KUMA_USER=admin KUMA_PASS='rahasia' ./scripts/sync-uptime-kuma.sh"
  exit 1
fi

PY_SCRIPT=$(cat <<'PY'
import json
import os
import sys
from pathlib import Path

routes_path = Path("/work/cloudflared/routes.json")
dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
kuma_url = os.environ.get("KUMA_URL", "http://uptime-kuma:3001").rstrip("/")
kuma_user = os.environ.get("KUMA_USER", "")
kuma_pass = os.environ.get("KUMA_PASS", "")
domain = os.environ.get("DOMAIN", "homelabfa.online")

INTERNAL_MONITORS = [
    # Core Databases & Broker
    {"name": "[DB] PostgreSQL 16", "type": "port", "hostname": "postgres", "port": 5432, "interval": 60},
    {"name": "[DB] MySQL 8.4", "type": "port", "hostname": "mysql", "port": 3306, "interval": 60},
    {"name": "[DB] Redis 7", "type": "port", "hostname": "redis", "port": 6379, "interval": 60},
    {"name": "[IoT] Mosquitto MQTT", "type": "port", "hostname": "mosquitto", "port": 1883, "interval": 60},
    # Internal HTTP Health Checks
    {"name": "[Core] Aaron Core Health", "type": "http", "url": "http://aaron-core:8090/api/health", "interval": 60},
    {"name": "[Storage] MinIO Live", "type": "http", "url": "http://minio:9000/minio/health/live", "interval": 60},
    {"name": "[App] Nextcloud Status", "type": "http", "url": "http://nextcloud:80/status.php", "interval": 60},
    {"name": "[IoT] Node-RED Health", "type": "http", "url": "http://nodered:1880/api/dash/health", "interval": 60},
    {"name": "[IoT] Telegraf Metrics", "type": "http", "url": "http://telegraf:9273/metrics", "interval": 120},
    {"name": "[Obs] Prometheus Healthy", "type": "http", "url": "http://prometheus:9090/-/healthy", "interval": 60},
    {"name": "[Obs] Node Exporter", "type": "http", "url": "http://node-exporter:9100/metrics", "interval": 120},
    {"name": "[Obs] cAdvisor Health", "type": "http", "url": "http://cadvisor:8080/healthz", "interval": 60},
    {"name": "[Obs] Dozzle Logs", "type": "http", "url": "http://dozzle:8080", "interval": 60},
    {"name": "[Ingress] Nginx Router", "type": "http", "url": "http://homelab-router:80", "interval": 60},
    {"name": "[DB] Adminer GUI", "type": "http", "url": "http://adminer:8080", "interval": 60},
    {"name": "[Storage] Syncthing GUI", "type": "http", "url": "http://syncthing:8384/rest/noauth/health", "interval": 60},
]

public_monitors = []
if routes_path.exists():
    data = json.loads(routes_path.read_text(encoding="utf-8"))
    for item in data.get("ingress", []):
        host = str(item.get("hostname") or "").strip().lower()
        if not host:
            continue
        # Skip root apex duplicate of status subdomain
        if host == domain:
            continue
        note = str(item.get("note") or "")
        # Subdomain yang dilindungi Cloudflare Access OTP biasanya membalas 302 ke login
        accepted = ["200-299", "301", "302"] if any(k in note.lower() for k in ("otp", "wajib", "access")) else ["200-299"]
        public_monitors.append({
            "name": f"[Public] {host}",
            "type": "http",
            "url": f"https://{host}",
            "interval": 60,
            "accepted_statuscodes": accepted,
        })

all_monitors = INTERNAL_MONITORS + public_monitors

print("==========================================================")
print(f" Uptime Kuma Auto-Sync ({domain})")
print("==========================================================")
print(f"Mode      : {'DRY-RUN (preview saja)' if dry_run else 'APPLY (live update)'}")
print(f"Kuma URL  : {kuma_url}")
print(f"Internal  : {len(INTERNAL_MONITORS)} monitor")
print(f"Public    : {len(public_monitors)} monitor (dari cloudflared/routes.json)")
print("----------------------------------------------------------")
for m in all_monitors:
    target = m.get("url") or f"{m.get('hostname')}:{m.get('port')}"
    print(f"  {m['name']:<38} -> {target}")
print("==========================================================")

if dry_run:
    print("[DRY-RUN] Tidak ada perubahan dikirim ke Uptime Kuma.")
    sys.exit(0)

from uptime_kuma_api import MonitorType, UptimeKumaApi

with UptimeKumaApi(kuma_url) as api:
    api.login(kuma_user, kuma_pass)
    existing = {m["name"].strip().lower() for m in api.get_monitors()}
    created = skipped = 0
    for m in all_monitors:
        if m["name"].strip().lower() in existing:
            skipped += 1
            continue
        if m["type"] == "port":
            api.add_monitor(
                type=MonitorType.PORT,
                name=m["name"],
                hostname=m["hostname"],
                port=m["port"],
                interval=m.get("interval", 60),
                retryInterval=30,
                maxretries=2,
            )
        else:
            api.add_monitor(
                type=MonitorType.HTTP,
                name=m["name"],
                url=m["url"],
                interval=m.get("interval", 60),
                retryInterval=30,
                maxretries=2,
                accepted_statuscodes=m.get("accepted_statuscodes", ["200-299"]),
                ignoreTls=False,
            )
        created += 1
        print(f"  + Added: {m['name']}")

print(f"Selesai! created={created}, already_exists={skipped}, total_target={len(all_monitors)}")
PY
)

if [ "${DRY_RUN}" = "true" ]; then
  docker run --rm -i \
    -v "${ROOT_DIR}:/work:ro" \
    -e DRY_RUN="${DRY_RUN}" \
    -e KUMA_URL="${KUMA_URL}" \
    -e DOMAIN="${DOMAIN}" \
    python:3.12-alpine python -c "${PY_SCRIPT}"
else
  docker run --rm -i --network homelab \
    -v "${ROOT_DIR}:/work:ro" \
    -e DRY_RUN="${DRY_RUN}" \
    -e KUMA_URL="${KUMA_URL}" \
    -e KUMA_USER="${KUMA_USER}" \
    -e KUMA_PASS="${KUMA_PASS}" \
    -e DOMAIN="${DOMAIN}" \
    python:3.12-alpine sh -c "pip install --quiet --no-cache-dir uptime-kuma-api && python -c \"\$1\"" -- "${PY_SCRIPT}"
fi
