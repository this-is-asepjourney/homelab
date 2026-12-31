#!/usr/bin/env bash
# =============================================================================
# Homelab CPU 800 MHz Diagnostic & Safe Unlocker (scripts/check-cpu-health.sh)
# Mengecek apakah Mini PC (mis. Dell OptiPlex 7050 i3-7100) terkunci di 800 MHz.
#
# Penggunaan:
#   ./scripts/check-cpu-health.sh           # diagnosa aman (read-only)
#   ./scripts/check-cpu-health.sh --unlock  # coba buka kunci software MSR + tes beban
# =============================================================================
set -euo pipefail

UNLOCK=false
if [ "${1:-}" = "--unlock" ]; then
  UNLOCK=true
elif [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

get_avg_mhz() {
  awk -F: '/cpu MHz/ {sum+=$2; n++} END {if (n>0) printf "%.0f", sum/n; else print "0"}' /proc/cpuinfo
}

echo "=========================================================="
echo " Homelab CPU & Power Health Check"
echo "=========================================================="
if [ -r /sys/class/dmi/id/sys_vendor ]; then
  echo "Hardware      : $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null) $(cat /sys/class/dmi/id/product_name 2>/dev/null)"
fi
echo "CPU Model     : $(awk -F: '/model name/ {gsub(/^ +/,"",$2); print $2; exit}' /proc/cpuinfo)"

AVG_MHZ="$(get_avg_mhz)"
MAX_KHZ="$(cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq 2>/dev/null || echo '0')"
SCALING_MAX="$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq 2>/dev/null || echo '0')"
GOVERNOR="$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo 'N/A')"
DRIVER="$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver 2>/dev/null || echo 'N/A')"
MEM_AVAIL_MB="$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo '0')"
ZRAM_STATE="$(swapon --show=NAME 2>/dev/null | grep -q zram && echo 'AKTIF' || echo 'NONAKTIF')"

echo "CPU Live Avg  : ${AVG_MHZ} MHz"
echo "CPU Info Max  : $(( MAX_KHZ / 1000 )) MHz | Scaling Max: $(( SCALING_MAX / 1000 )) MHz"
echo "Driver / Gov  : ${DRIVER} / ${GOVERNOR}"
echo "MemAvailable  : ${MEM_AVAIL_MB} MB | zram: ${ZRAM_STATE}"

if command -v rdmsr >/dev/null 2>&1 && { [ "$(id -u)" -eq 0 ] || sudo -n true 2>/dev/null; }; then
  SUDO_R=""
  [ "$(id -u)" -ne 0 ] && SUDO_R="sudo"
  $SUDO_R modprobe msr >/dev/null 2>&1 || true
  echo "MSR Registers : 0x1FC=$($SUDO_R rdmsr 0x1fc 2>/dev/null || echo '-') | 0x774=$($SUDO_R rdmsr 0x774 2>/dev/null || echo '-') | 0x64F=$($SUDO_R rdmsr 0x64f 2>/dev/null || echo '-')"
fi

if command -v dmesg >/dev/null 2>&1 && { [ "$(id -u)" -eq 0 ] || sudo -n true 2>/dev/null; }; then
  SUDO_D=""
  [ "$(id -u)" -ne 0 ] && SUDO_D="sudo"
  PWR_WARN="$($SUDO_D dmesg 2>/dev/null | grep -iE 'prochot|throttl|power adapter|ac adapter|under-?volt' | tail -n 5 || true)"
  if [ -n "$PWR_WARN" ]; then
    echo "--- Peringatan dmesg daya/thermal ---"
    echo "$PWR_WARN"
  fi
fi

if [ "$UNLOCK" = true ]; then
  echo ""
  echo "[Unlock] Mencoba unlock software BD-PROCHOT / HWP / Governor..."
  SUDO_U=""
  [ "$(id -u)" -ne 0 ] && SUDO_U="sudo"
  $SUDO_U modprobe msr >/dev/null 2>&1 || true
  if command -v rdmsr >/dev/null 2>&1 && command -v wrmsr >/dev/null 2>&1; then
    VAL_1FC="$($SUDO_U rdmsr 0x1fc 2>/dev/null || echo '')"
    if [ -n "$VAL_1FC" ]; then
      NEW_1FC="$(python3 -c "print(hex(int('$VAL_1FC', 16) & ~1))" 2>/dev/null || echo '')"
      if [ -n "$NEW_1FC" ]; then
        $SUDO_U wrmsr -a 0x1FC "$NEW_1FC" >/dev/null 2>&1 || true
        echo "  -> 0x1FC diubah dari 0x${VAL_1FC} -> ${NEW_1FC} (BD-PROCHOT bit 0 cleared)"
      fi
    fi
    $SUDO_U wrmsr -a 0x774 0x80002708 >/dev/null 2>&1 || true
  fi
  for cpu in /sys/devices/system/cpu/cpu[0-9]*; do
    if [ -w "$cpu/cpufreq/scaling_max_freq" ] || [ -n "$SUDO_U" ]; then
      [ -f "$cpu/cpufreq/scaling_max_freq" ] && echo 3900000 | $SUDO_U tee "$cpu/cpufreq/scaling_max_freq" >/dev/null 2>&1 || true
      [ -f "$cpu/cpufreq/scaling_governor" ] && { echo schedutil | $SUDO_U tee "$cpu/cpufreq/scaling_governor" >/dev/null 2>&1 || echo performance | $SUDO_U tee "$cpu/cpufreq/scaling_governor" >/dev/null 2>&1 || true; }
    fi
  done
  echo "[Test] Memberi beban CPU singkat 0.5s untuk mengecek kenaikan MHz..."
  python3 -c "sum(i*i for i in range(6000000))" >/dev/null 2>&1 &
  LOAD_PID=$!
  sleep 0.4
  LOAD_MHZ="$(get_avg_mhz)"
  wait "$LOAD_PID" 2>/dev/null || true
  echo "  -> CPU Avg saat beban: ${LOAD_MHZ} MHz"
  AVG_MHZ="$LOAD_MHZ"
fi

echo ""
if [ "$MAX_KHZ" -ge 2500000 ] && [ "$AVG_MHZ" -le 950 ]; then
  echo "VERDICT: [CRITICAL] CPU terkunci di ~${AVG_MHZ} MHz (kehilangan ~80% performa!)."
  echo "Checklist Perbaikan Dell OptiPlex 7050:"
  echo "  1. Pastikan adaptor AC/PSU ORIGINAL Dell (65W+ untuk Micro, pin tengah tidak rusak)."
  echo "  2. Cek BIOS -> System Configuration / Performance: aktifkan SpeedStep & C-States."
  echo "  3. Cek peringatan daya 'AC power adapter wattage cannot be determined' saat boot."
  echo "  4. Bersihkan kipas/heatsink & cek pasta thermal."
  echo "  5. Coba jalankan: sudo ./scripts/check-cpu-health.sh --unlock"
elif [ "$AVG_MHZ" -le 950 ] && [ "$MAX_KHZ" -le 900000 ]; then
  echo "VERDICT: [CRITICAL] Kernel/BIOS membatasi cpuinfo_max_freq ke $(( MAX_KHZ / 1000 )) MHz!"
  echo "Penyebab paling umum pada Dell OptiPlex 7050: adaptor AC/PSU non-ori/lemah, sensor"
  echo "pin tengah charger rusak, atau limit power firmware BIOS."
else
  echo "VERDICT: [OK] Clock CPU normal (${AVG_MHZ} MHz)."
fi
echo "=========================================================="
