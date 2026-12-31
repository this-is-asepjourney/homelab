#!/usr/bin/env bash
# =============================================================================
# Homelab Host 3-Tier QoS, cgroups v2 Build Slice, Persistent zram,
# SSH/Tailscale OOM Immunity & Docker Daemon Optimizer (v2 — Ubuntu)
#
# Dirancang khusus untuk Mini PC RAM terbatas (mis. Dell OptiPlex 7050 i3-7100,
# 3.2 GiB RAM) agar deploy Docker tidak pernah memutus koneksi SSH/Tailscale.
# Aman dijalankan berulang kali (idempotent) — TIDAK menghapus volume data!
#
# Flag opsional:
#   --with-earlyoom    pasang & aktifkan earlyoom (bunuh build liar sebelum SSH hang)
#   --restart-docker   restart dockerd setelah daemon.json berubah (opsional)
# =============================================================================
set -euo pipefail

WITH_EARLYOOM=false
RESTART_DOCKER=false
for arg in "$@"; do
  case "$arg" in
    --with-earlyoom) WITH_EARLYOOM=true ;;
    --restart-docker) RESTART_DOCKER=true ;;
    -h|--help)
      echo "Penggunaan: ./optimize_homelab_host.sh [--with-earlyoom] [--restart-docker]"
      exit 0
      ;;
  esac
done

echo "=========================================================="
echo " Homelab Host Fortification & Build Isolation (v2)"
echo "=========================================================="

if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
else
  SUDO=""
fi

# 1. Hitung profil CPU & RAM fisik server secara otomatis
CORES=$(nproc 2>/dev/null || echo 2)
TOTAL_RAM_MB=$(free -m | awk '/^Mem:/ {print $2}')
TOTAL_RAM_MB=${TOTAL_RAM_MB:-3200}

# Sisakan >=60% kapasitas thread CPU untuk SSH, Tailscale, DB, Router, dan API aktif!
# Contoh: i3-7100 (4 thread) -> 4 * 38 = 152% (~1.5 thread maks untuk build, ~2.5 thread bebas)
BUILD_CPU_QUOTA=$(( CORES * 38 ))
[ "$BUILD_CPU_QUOTA" -lt 80 ] && BUILD_CPU_QUOTA=80
[ "$BUILD_CPU_QUOTA" -gt 200 ] && BUILD_CPU_QUOTA=200

# Jatah RAM jalur build (MemoryHigh = rem halus ke zram, MemoryMax = batas keras)
# Contoh 3200 MB -> MemoryHigh=768M, MemoryMax=1120M
BUILD_MEM_HIGH=$(( TOTAL_RAM_MB * 24 / 100 ))
[ "$BUILD_MEM_HIGH" -lt 640 ] && BUILD_MEM_HIGH=640
[ "$BUILD_MEM_HIGH" -gt 1536 ] && BUILD_MEM_HIGH=1536

BUILD_MEM_MAX=$(( TOTAL_RAM_MB * 35 / 100 ))
[ "$BUILD_MEM_MAX" -lt 960 ] && BUILD_MEM_MAX=960
[ "$BUILD_MEM_MAX" -gt 2560 ] && BUILD_MEM_MAX=2560

ZRAM_MB=$(( TOTAL_RAM_MB * 50 / 100 ))
[ "$ZRAM_MB" -lt 1536 ] && ZRAM_MB=1536
[ "$ZRAM_MB" -gt 2560 ] && ZRAM_MB=2560

echo "[Info] Terdeteksi ${CORES} thread CPU & ${TOTAL_RAM_MB} MB RAM."
echo "       Jatah Jalur Build (homelab-build.slice):"
echo "       -> CPUQuota=${BUILD_CPU_QUOTA}% | CPUWeight=15 | IOWeight=10"
echo "       -> MemoryHigh=${BUILD_MEM_HIGH}M | MemoryMax=${BUILD_MEM_MAX}M | MemorySwapMax=1536M"
echo "       -> Persistent zram: ${ZRAM_MB}M (priority 100)"

# 2. Systemd Cgroup v2 Slice khusus Build (homelab-build.slice)
SLICE_FILE="/etc/systemd/system/homelab-build.slice"
echo "[1/7] Mengonfigurasi Cgroup v2 Slice isolasi build ($SLICE_FILE)..."
$SUDO tee "$SLICE_FILE" >/dev/null <<EOF
[Unit]
Description=Homelab Isolated Low-Priority Docker Build Slice
Before=slices.target

[Slice]
CPUAccounting=yes
CPUWeight=15
CPUQuota=${BUILD_CPU_QUOTA}%
IOAccounting=yes
IOWeight=10
MemoryAccounting=yes
MemoryHigh=${BUILD_MEM_HIGH}M
MemoryMax=${BUILD_MEM_MAX}M
MemorySwapMax=1536M
EOF
$SUDO systemctl daemon-reload >/dev/null 2>&1 || true
$SUDO systemctl start homelab-build.slice >/dev/null 2>&1 || true
echo "      -> homelab-build.slice aktif di kernel cgroups v2."

# 3. Persistent Linux zram via systemd unit (tahan reboot!)
echo "[2/7] Memasang Persistent zram (homelab-zram.service)..."
ZRAM_SCRIPT="/usr/local/sbin/homelab-zram-setup.sh"
$SUDO tee "$ZRAM_SCRIPT" >/dev/null <<EOF
#!/usr/bin/env bash
set -euo pipefail
ZRAM_SIZE_MB=${ZRAM_MB}

if swapon --show=NAME 2>/dev/null | grep -q "zram"; then
  echo "zram sudah aktif."
  exit 0
fi

modprobe zram
ZRAM_DEV=""
if [ -b /dev/zram0 ]; then
  ZRAM_DEV="/dev/zram0"
elif [ -e /sys/class/zram-control/hot_add ]; then
  ZDEV_ID=\$(cat /sys/class/zram-control/hot_add)
  ZRAM_DEV="/dev/zram\${ZDEV_ID}"
fi

if [ -z "\$ZRAM_DEV" ] || [ ! -b "\$ZRAM_DEV" ]; then
  echo "Tidak dapat membuat perangkat zram." >&2
  exit 1
fi

ZNAME=\$(basename "\$ZRAM_DEV")
if grep -qw zstd "/sys/block/\${ZNAME}/comp_algorithm" 2>/dev/null; then
  echo zstd > "/sys/block/\${ZNAME}/comp_algorithm" || true
elif grep -qw lz4 "/sys/block/\${ZNAME}/comp_algorithm" 2>/dev/null; then
  echo lz4 > "/sys/block/\${ZNAME}/comp_algorithm" || true
fi

echo "\${ZRAM_SIZE_MB}M" > "/sys/block/\${ZNAME}/disksize"
mkswap "\$ZRAM_DEV" >/dev/null
swapon -p 100 "\$ZRAM_DEV"
echo "zram \${ZRAM_SIZE_MB}M aktif di \$ZRAM_DEV (priority 100)."
EOF
$SUDO chmod 755 "$ZRAM_SCRIPT"

$SUDO tee /etc/systemd/system/homelab-zram.service >/dev/null <<EOF
[Unit]
Description=Homelab Persistent Compressed RAM Swap (zram)
DefaultDependencies=no
After=local-fs.target
Before=swap.target docker.service

[Service]
Type=oneshot
ExecStart=${ZRAM_SCRIPT}
RemainAfterExit=yes

[Install]
WantedBy=swap.target multi-user.target
EOF

$SUDO systemctl daemon-reload >/dev/null 2>&1 || true
$SUDO systemctl enable homelab-zram.service >/dev/null 2>&1 || true
if $SUDO systemctl start homelab-zram.service >/dev/null 2>&1; then
  echo "      -> homelab-zram.service aktif & otomatis jalan saat boot."
else
  echo "      -> Peringatan: modul zram tidak tersedia di kernel ini, lanjut ke disk swap."
fi

# 4. Pastikan Disk Swap cadangan tersedia
TOTAL_SWAP_MB=$(free -m | awk '/^Swap:/ {print $2}')
if [ "${TOTAL_SWAP_MB:-0}" -lt 3500 ] && [ ! -f /swapfile_homelab ]; then
  echo "      -> Membuat swap cadangan /swapfile_homelab (2 GB, pri=10)..."
  $SUDO fallocate -l 2G /swapfile_homelab || $SUDO dd if=/dev/zero of=/swapfile_homelab bs=1M count=2048 status=none
  $SUDO chmod 600 /swapfile_homelab
  $SUDO mkswap /swapfile_homelab >/dev/null
  $SUDO swapon -p 10 /swapfile_homelab
  if ! grep -q "/swapfile_homelab" /etc/fstab; then
    echo "/swapfile_homelab none swap sw,pri=10 0 0" | $SUDO tee -a /etc/fstab >/dev/null
  fi
fi

# 5. Kernel VM / Swap / Dirty-Page Tuning
ZRAM_ACTIVE=false
swapon --show=NAME 2>/dev/null | grep -q "zram" && ZRAM_ACTIVE=true
SWAPPINESS=10
if [ "$ZRAM_ACTIVE" = true ]; then
  SWAPPINESS=60
fi

SYSCTL_FILE="/etc/sysctl.d/99-homelab-performance.conf"
echo "[3/7] Mengatur kernel sysctl ($SYSCTL_FILE, swappiness=${SWAPPINESS})..."
$SUDO tee "$SYSCTL_FILE" >/dev/null <<EOF
vm.swappiness = ${SWAPPINESS}
vm.page-cluster = 0
vm.vfs_cache_pressure = 80
vm.dirty_background_ratio = 3
vm.dirty_ratio = 8
vm.watermark_scale_factor = 125
EOF
$SUDO sysctl --system >/dev/null 2>&1 || true

# 6. SSH & Tailscale Anti-Disconnect & OOM Immunity
echo "[4/7] Melindungi SSH & Tailscale dari OOM dan kelaparan CPU/I/O..."
apply_service_immunity() {
  local unit="$1"
  if systemctl list-unit-files "$unit" >/dev/null 2>&1 && systemctl list-unit-files "$unit" | grep -q "^${unit}"; then
    $SUDO mkdir -p "/etc/systemd/system/${unit}.d"
    $SUDO tee "/etc/systemd/system/${unit}.d/99-homelab-immunity.conf" >/dev/null <<'EOF'
[Service]
OOMScoreAdjust=-900
CPUWeight=1000
IOWeight=1000
MemoryMin=48M
EOF
    echo "      -> immunity drop-in dipasang untuk ${unit}"
  fi
}

apply_service_immunity "ssh.service"
apply_service_immunity "sshd.service"
apply_service_immunity "tailscaled.service"

if [ -d /etc/ssh/sshd_config.d ]; then
  $SUDO tee /etc/ssh/sshd_config.d/98-homelab-keepalive.conf >/dev/null <<'EOF'
ClientAliveInterval 20
ClientAliveCountMax 15
TCPKeepAlive yes
EOF
  if $SUDO sshd -t 2>/dev/null; then
    $SUDO systemctl reload ssh 2>/dev/null || $SUDO systemctl reload sshd 2>/dev/null || true
    echo "      -> SSH keepalive (20s x 15 = 5m toleransi) aktif."
  else
    echo "      -> PERINGATAN: sshd -t gagal; memeriksa /etc/ssh/sshd_config.d/98-homelab-keepalive.conf" >&2
  fi
fi
$SUDO systemctl daemon-reload >/dev/null 2>&1 || true

# 7. Safe Merge /etc/docker/daemon.json
echo "[5/7] Mengamankan konfigurasi /etc/docker/daemon.json (live-restore & GC)..."
DAEMON_CHANGED=false
if command -v python3 >/dev/null 2>&1; then
  DAEMON_RES="$($SUDO python3 - <<'PY'
import json
import shutil
from pathlib import Path

path = Path("/etc/docker/daemon.json")
path.parent.mkdir(parents=True, exist_ok=True)
data = {}
if path.exists():
    raw = path.read_text(encoding="utf-8").strip()
    if raw:
        data = json.loads(raw)

before = json.dumps(data, sort_keys=True)
data.setdefault("live-restore", True)
data["max-concurrent-downloads"] = 2
data["max-concurrent-uploads"] = 2
data.setdefault("log-driver", "json-file")
log_opts = dict(data.get("log-opts") or {})
log_opts.setdefault("max-size", "10m")
log_opts.setdefault("max-file", "3")
data["log-opts"] = log_opts
builder = dict(data.get("builder") or {})
gc = dict(builder.get("gc") or {})
gc["enabled"] = True
gc["defaultKeepStorage"] = "2GB"
builder["gc"] = gc
data["builder"] = builder

after = json.dumps(data, sort_keys=True)
if before != after:
    if path.exists():
        shutil.copy2(path, path.with_suffix(".json.bak"))
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print("CHANGED")
else:
    print("UNCHANGED")
PY
)"
  if [ "$DAEMON_RES" = "CHANGED" ]; then
    DAEMON_CHANGED=true
    echo "      -> /etc/docker/daemon.json diperbarui (backup di daemon.json.bak)."
  else
    echo "      -> /etc/docker/daemon.json sudah optimal."
  fi
fi

if [ "$DAEMON_CHANGED" = true ]; then
  if [ "$RESTART_DOCKER" = true ]; then
    echo "      -> Me-restart docker.service (--restart-docker)..."
    $SUDO systemctl restart docker
  else
    echo "      -> INFO: Jalankan 'sudo systemctl reload docker' (atau restart saat jadwal maintenance)"
    echo "         agar live-restore & batas concurrent download/upload aktif penuh."
  fi
fi

# 8. BuildKit, .env, Prune & earlyoom
echo "[6/7] Mengonfigurasi BuildKit, .env, dan membersihkan cache lama..."
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"
touch "$ENV_FILE"
grep -q "^COMPOSE_PARALLEL_LIMIT=" "$ENV_FILE" 2>/dev/null || echo "COMPOSE_PARALLEL_LIMIT=1" >> "$ENV_FILE"
grep -q "^DOCKER_BUILDKIT=" "$ENV_FILE" 2>/dev/null || echo "DOCKER_BUILDKIT=1" >> "$ENV_FILE"
grep -q "^COMPOSE_DOCKER_CLI_BUILD=" "$ENV_FILE" 2>/dev/null || echo "COMPOSE_DOCKER_CLI_BUILD=1" >> "$ENV_FILE"

$SUDO mkdir -p /etc/buildkit
$SUDO tee /etc/buildkit/buildkitd.toml >/dev/null <<'EOF'
[worker.oci]
  max-parallelism = 2
EOF

if command -v docker >/dev/null 2>&1; then
  docker image prune -f >/dev/null 2>&1 || true
  docker builder prune --keep-storage=2GB -f >/dev/null 2>&1 || true
fi

if command -v earlyoom >/dev/null 2>&1; then
  echo "      -> earlyoom sudah terpasang."
elif [ "$WITH_EARLYOOM" = true ]; then
  echo "      -> Memasang & mengaktifkan earlyoom (--with-earlyoom)..."
  $SUDO apt-get update -qq && $SUDO apt-get install -y -qq earlyoom
  $SUDO systemctl enable --now earlyoom
else
  echo "      -> TIP: Pasang earlyoom agar build liar dimatikan sebelum SSH membeku:"
  echo "              sudo apt-get update && sudo apt-get install -y earlyoom && sudo systemctl enable --now earlyoom"
fi

echo "[7/7] Ringkasan kondisi akhir:"
systemctl status homelab-build.slice --no-pager -l 2>/dev/null | head -n 10 || true
echo ""
swapon --show || true
free -h || true
echo "=========================================================="
echo " Selesai! Untuk deploy project tahan putus SSH, gunakan:"
echo "   ./scripts/safe-deploy.sh ~/homelab [nama-service]"
echo "=========================================================="
