#!/usr/bin/env bash
# =============================================================================
# Sync Declarative Cloudflare Tunnel Routes & DNS CNAME from cloudflared/routes.json
# Otomatis mengekstrak ACCOUNT_ID & TUNNEL_ID dari CLOUDFLARE_TUNNEL_TOKEN,
# memperbarui Ingress Config tunnel, dan membuat/memperbarui DNS CNAME proxied.
#
# Prasyarat di .env:
#   CLOUDFLARE_TUNNEL_TOKEN=eyJh...  (sudah ada!)
#   CLOUDFLARE_API_TOKEN=...         (izin: Account->Cloudflare Tunnel:Edit, Zone->DNS:Edit)
#
# Penggunaan:
#   ./scripts/sync-cloudflare-routes.sh --dry-run   # Preview tanpa ubah Cloudflare
#   ./scripts/sync-cloudflare-routes.sh             # Terapkan ke Cloudflare
# =============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

ENV_FILE="${ROOT_DIR}/.env"
ROUTES_FILE="${ROOT_DIR}/cloudflared/routes.json"
DRY_RUN=false

if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=true
fi

if [ ! -f "${ROUTES_FILE}" ]; then
  echo "ERROR: File ${ROUTES_FILE} tidak ditemukan."
  exit 1
fi

get_env() {
  local key="$1"
  if [ -f "${ENV_FILE}" ]; then
    grep -E "^${key}=" "${ENV_FILE}" | tail -n 1 | cut -d '=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' || true
  fi
}

export CF_ROUTES_FILE="${ROUTES_FILE}"
export CF_DRY_RUN="${DRY_RUN}"
export CF_TUNNEL_TOKEN="$(get_env CLOUDFLARE_TUNNEL_TOKEN)"
export CF_API_TOKEN="$(get_env CLOUDFLARE_API_TOKEN)"
export CF_DOMAIN_OVERRIDE="$(get_env CLOUDFLARE_DOMAIN)"

python3 - <<'PY'
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.cloudflare.com/client/v4"
routes_file = os.environ["CF_ROUTES_FILE"]
dry_run = os.environ.get("CF_DRY_RUN", "false").lower() == "true"
tunnel_token = os.environ.get("CF_TUNNEL_TOKEN", "").strip()
api_token = os.environ.get("CF_API_TOKEN", "").strip()
domain_override = os.environ.get("CF_DOMAIN_OVERRIDE", "").strip()

with open(routes_file, "r", encoding="utf-8") as f:
    cfg = json.load(f)

domain = domain_override or cfg.get("domain", "").strip()
entries = cfg.get("ingress", [])
if not domain or not entries:
    sys.exit("ERROR: 'domain' atau 'ingress' kosong di routes.json")

# Bangun payload ingress (+ catch-all wajib di akhir)
ingress_payload = []
hostnames = []
for item in entries:
    host = str(item["hostname"]).strip()
    svc = str(item["service"]).strip()
    rule = {"hostname": host, "service": svc}
    if item.get("originRequest"):
        rule["originRequest"] = item["originRequest"]
    ingress_payload.append(rule)
    hostnames.append(host)

ingress_payload.append({"service": "http_status:404"})

# Ekstrak account_id ("a") & tunnel_id ("t") dari CLOUDFLARE_TUNNEL_TOKEN
account_id = ""
tunnel_id = ""
if tunnel_token:
    try:
        padded = tunnel_token + "=" * (-len(tunnel_token) % 4)
        decoded = json.loads(base64.b64decode(padded).decode("utf-8"))
        account_id = decoded.get("a", "")
        tunnel_id = decoded.get("t", "")
    except Exception as exc:
        sys.exit(f"ERROR: Gagal decode CLOUDFLARE_TUNNEL_TOKEN: {exc}")

print("==========================================================")
print(f" Cloudflare Tunnel Route Sync ({domain})")
print("==========================================================")
print(f"Mode      : {'DRY-RUN (preview saja)' if dry_run else 'APPLY (live update)'}")
print(f"Tunnel ID : {tunnel_id or '(belum ada token)'}")
print(f"Account ID: {account_id or '(belum ada token)'}")
print(f"Total Host: {len(hostnames)} hostname + catch-all 404")
print("----------------------------------------------------------")
for r in ingress_payload[:-1]:
    print(f"  {r['hostname']:<26} -> {r['service']}")
print("==========================================================")

if dry_run:
    print("[DRY-RUN] Tidak ada perubahan dikirim ke Cloudflare API.")
    sys.exit(0)

if not api_token:
    sys.exit("ERROR: CLOUDFLARE_API_TOKEN belum diisi di .env\n"
             "Buat token di Cloudflare Dashboard -> My Profile -> API Tokens:\n"
             "  - Account -> Cloudflare Tunnel -> Edit\n"
             "  - Zone -> DNS -> Edit")
if not account_id or not tunnel_id:
    sys.exit("ERROR: CLOUDFLARE_TUNNEL_TOKEN belum diisi / tidak valid di .env")

def cf_req(method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        API_BASE + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        sys.exit(f"ERROR Cloudflare API {method} {path} -> HTTP {e.code}: {raw}")
    if not payload.get("success"):
        sys.exit(f"ERROR Cloudflare API {method} {path}: {payload.get('errors')}")
    return payload.get("result")

# 1. Resolve Zone ID untuk domain
zones = cf_req("GET", f"/zones?name={urllib.parse.quote(domain)}")
if not zones:
    sys.exit(f"ERROR: Zone '{domain}' tidak ditemukan di akun Cloudflare / API Token tidak punya akses ke zone ini.")
zone_id = zones[0]["id"]
print(f"[1/3] Zone ID '{domain}' ditemukan: {zone_id}")

# 2. Update Tunnel Ingress Configuration
cf_req(
    "PUT",
    f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations",
    {"config": {"ingress": ingress_payload}},
)
print(f"[2/3] Ingress configuration tunnel diperbarui ({len(hostnames)} hostnames).")

# 3. Upsert proxied CNAME DNS records -> <tunnel_id>.cfargotunnel.com
target_cname = f"{tunnel_id}.cfargotunnel.com"
created = updated = skipped = deleted_conflicts = 0
for host in hostnames:
    recs = cf_req("GET", f"/zones/{zone_id}/dns_records?name={urllib.parse.quote(host)}")
    match_cname = next((r for r in recs if r.get("type") == "CNAME"), None)
    conflicts = [r for r in recs if r.get("type") in ("A", "AAAA")]
    for old_rec in conflicts:
        cf_req("DELETE", f"/zones/{zone_id}/dns_records/{old_rec['id']}")
        deleted_conflicts += 1
        print(f"      -> Hapus konflik {old_rec['type']} lama untuk {host}")
    if match_cname:
        if match_cname.get("content") == target_cname and match_cname.get("proxied") is True:
            skipped += 1
            continue
        cf_req(
            "PUT",
            f"/zones/{zone_id}/dns_records/{match_cname['id']}",
            {"type": "CNAME", "name": host, "content": target_cname, "proxied": True, "ttl": 1},
        )
        updated += 1
    else:
        cf_req(
            "POST",
            f"/zones/{zone_id}/dns_records",
            {"type": "CNAME", "name": host, "content": target_cname, "proxied": True, "ttl": 1},
        )
        created += 1

print(f"[3/3] DNS CNAME sync selesai -> created: {created}, updated: {updated}, unchanged: {skipped}, removed_conflicts: {deleted_conflicts}")
print("OK! Semua hostname siap diakses lewat https://<hostname>")
PY
