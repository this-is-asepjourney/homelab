#!/usr/bin/env python3
"""Generate Ubuntu Server Monitoring & Monthly Cost Budget Grafana dashboard.
Usage: python grafana/gen_ubuntu_monitoring_dashboard.py
"""
import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "prometheus"}
panels = []
_id = [0]


def nid():
    _id[0] += 1
    return _id[0]


def tgt(expr, legend="__auto", instant=False, ref="A"):
    item = {
        "datasource": DS,
        "expr": expr,
        "legendFormat": legend,
        "refId": ref,
    }
    if instant:
        item["instant"] = True
    return [item]


def targets_multi(specs, interval=None):
    out = []
    for idx, spec in enumerate(specs):
        ref = chr(ord("A") + idx)
        item = {
            "datasource": DS,
            "expr": spec["expr"],
            "legendFormat": spec.get("legend", "__auto"),
            "refId": ref,
        }
        if spec.get("instant"):
            item["instant"] = True
        step = spec.get("interval") or interval
        if step:
            item["interval"] = step
        out.append(item)
    return out


def row(title, y):
    panels.append({
        "id": nid(),
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
    })


def steps(*pairs):
    return {
        "mode": "absolute",
        "steps": [{"color": c, "value": v} for c, v in pairs],
    }


def stat(
    title, expr, x, y, w, h=4, unit="none", dec=0, th=None,
    color_mode="value", graph_mode="area", legend="__auto", desc="",
):
    d = {
        "unit": unit,
        "decimals": dec,
        "color": {"mode": "thresholds"},
        "thresholds": th or steps(("blue", None)),
        "noValue": "–",
    }
    panels.append({
        "id": nid(),
        "type": "stat",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": tgt(expr, legend=legend, instant=True),
        "fieldConfig": {"defaults": d, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "auto",
            "textMode": "auto",
            "colorMode": color_mode,
            "graphMode": graph_mode,
            "justifyMode": "auto",
        },
    })


def gauge(title, expr, x, y, w, h, unit, mn, mx, th, dec=1, desc=""):
    panels.append({
        "id": nid(),
        "type": "gauge",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": tgt(expr, instant=True),
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "min": mn,
                "max": mx,
                "decimals": dec,
                "color": {"mode": "thresholds"},
                "thresholds": th,
                "noValue": "–",
            },
            "overrides": [],
        },
        "options": {
            "showThresholdMarkers": True,
            "showThresholdLabels": False,
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    })


def bargauge(title, specs, x, y, w, h, unit="currencyIDR", dec=0, th=None, desc=""):
    panels.append({
        "id": nid(),
        "type": "bargauge",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi(specs),
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "decimals": dec,
                "min": 0,
                "color": {"mode": "palette-classic"},
                "thresholds": th or steps(("green", None)),
                "noValue": "–",
            },
            "overrides": [],
        },
        "options": {
            "displayMode": "gradient",
            "orientation": "horizontal",
            "showUnfilled": True,
            "valueMode": "color",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    })


def ts(title, specs, x, y, w, h, unit="none", mn=None, mx=None, colors=None, desc=""):
    d = {
        "unit": unit,
        "color": {"mode": "palette-classic"},
        "custom": {
            "drawStyle": "line",
            "lineInterpolation": "smooth",
            "lineWidth": 2,
            "fillOpacity": 16,
            "gradientMode": "opacity",
            "showPoints": "never",
            "spanNulls": True,
        },
    }
    if mn is not None:
        d["min"] = mn
    if mx is not None:
        d["max"] = mx
    ov = [
        {
            "matcher": {"id": "byName", "options": n},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": c}}],
        }
        for n, c in (colors or {}).items()
    ]
    panels.append({
        "id": nid(),
        "type": "timeseries",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi(specs, interval="10m"),
        "fieldConfig": {"defaults": d, "overrides": ov},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    })


# ------------------------------------------------------------------ PromQL formulas
CPU_IDLE_NOW = 'avg(rate(node_cpu_seconds_total{mode="idle"}[5m]))'
CPU_IDLE_24H = 'avg(rate(node_cpu_seconds_total{mode="idle"}[24h]))'
CPU_IDLE_7D = 'avg(rate(node_cpu_seconds_total{mode="idle"}[7d]))'
CPU_IDLE_30D = 'avg(rate(node_cpu_seconds_total{mode="idle"}[30d]))'

CPU_W_NOW = (
    '((sum(rapl_power_watts{domain="package-0"}) > 0) '
    f'or (vector(6) + ($cpu_tdp_watt - 6) * (1 - {CPU_IDLE_NOW})))'
)
CPU_W_24H = (
    '((sum(rate(rapl_energy_joules_total{domain="package-0"}[24h])) > 0) '
    f'or (vector(6) + ($cpu_tdp_watt - 6) * (1 - {CPU_IDLE_24H})))'
)

INV_EFF = "1 / clamp_min(vector($psu_efficiency), 0.1)"
WALL_W_NOW = f"({CPU_W_NOW} + vector($base_system_watt)) * ({INV_EFF})"
WALL_W_24H = f"({CPU_W_24H} + vector($base_system_watt)) * ({INV_EFF})"

# 30 hari = 720 jam -> 720 / 1000 = 0.72 kWh per Watt
KWH_MONTH_EXPR = f"({WALL_W_24H}) * 0.72"
COST_ELEC_MONTH_EXPR = f"({KWH_MONTH_EXPR}) * $tarif_kwh"
COST_CPU_MONTH_EXPR = f"({CPU_W_24H}) * 0.72 * $tarif_kwh"
COST_BASE_MONTH_EXPR = "vector($base_system_watt) * 0.72 * $tarif_kwh"
COST_PSU_LOSS_MONTH_EXPR = f"(({CPU_W_24H}) + vector($base_system_watt)) * (({INV_EFF}) - 1) * 0.72 * $tarif_kwh"

FIXED_COST_EXPR = "vector($biaya_internet + $biaya_domain_lain)"
TOTAL_BUDGET_USED_EXPR = f"({COST_ELEC_MONTH_EXPR}) + ({FIXED_COST_EXPR})"
BUDGET_PCT_EXPR = f"(({TOTAL_BUDGET_USED_EXPR}) / clamp_min(vector($anggaran_bulanan), 1)) * 100"
BUDGET_REMAIN_EXPR = f"vector($anggaran_bulanan) - ({TOTAL_BUDGET_USED_EXPR})"


def realized_kwh_expr(window: str, hours: float, idle_expr: str) -> str:
    factor = round(hours / 1000.0, 6)
    cpu_kwh = (
        f'((sum(increase(rapl_energy_joules_total{{domain="package-0"}}[{window}])) / 3600000 > 0) '
        f'or ((vector(6) + ($cpu_tdp_watt - 6) * (1 - {idle_expr})) * {factor}))'
    )
    return f"(({cpu_kwh}) + vector($base_system_watt * {factor})) * ({INV_EFF})"


KWH_24H_EXPR = realized_kwh_expr("24h", 24, CPU_IDLE_24H)
KWH_7D_EXPR = realized_kwh_expr("7d", 168, CPU_IDLE_7D)
KWH_30D_EXPR = realized_kwh_expr("30d", 720, CPU_IDLE_30D)

CONTAINER_COST_EXPR = (
    'topk(12, '
    '(sum by (name) (rate(container_cpu_usage_seconds_total{name!=""}[1h])) '
    '/ scalar(clamp_min(sum(rate(container_cpu_usage_seconds_total{name!=""}[1h])) or vector(0.0001), 0.0001))) '
    f'* scalar(({CPU_W_24H}) * ({INV_EFF}) * 0.72 * $tarif_kwh))'
)

# ------------------------------------------------------------------ Row 1: Ringkasan Anggaran
row("Ringkasan Anggaran & Pengeluaran Bulanan Server", 0)
stat(
    "Total Biaya Bulanan (Proyeksi)",
    TOTAL_BUDGET_USED_EXPR,
    0, 1, 5, 5, unit="currencyIDR", dec=0, color_mode="background",
    th=steps(("green", None), ("yellow", 100000), ("red", 200000)),
    desc="Listrik Total (CPU + Sistem Dasar + Rugi PSU) 30 hari + Biaya Internet + Domain/Cloud/Lainnya.",
)
gauge(
    "Pemakaian Anggaran (%)",
    BUDGET_PCT_EXPR,
    5, 1, 4, 5, "percent", 0, 120,
    steps(("green", None), ("yellow", 75), ("red", 95)), dec=1,
    desc="Persentase proyeksi pengeluaran bulanan terhadap target $anggaran_bulanan.",
)
stat(
    "Sisa Anggaran Bulanan",
    BUDGET_REMAIN_EXPR,
    9, 1, 5, 5, unit="currencyIDR", dec=0, color_mode="background",
    th=steps(("red", None), ("yellow", 0), ("green", 25000)),
    desc="Positif berarti masih hemat di bawah target anggaran; negatif berarti melebihi anggaran.",
)
stat(
    "Proyeksi Listrik 30 Hari",
    COST_ELEC_MONTH_EXPR,
    14, 1, 5, 5, unit="currencyIDR", dec=0,
    th=steps(("orange", None)),
    desc="Estimasi tagihan listrik PLN murni untuk seluruh perangkat server selama 720 jam/bulan.",
)
stat(
    "Estimasi Biaya Tahunan (12 Bln)",
    f"({TOTAL_BUDGET_USED_EXPR}) * 12",
    19, 1, 5, 5, unit="currencyIDR", dec=0,
    th=steps(("purple", None)),
    desc="Akumulasi proyeksi anggaran server selama 12 bulan dengan pola beban saat ini.",
)

# ------------------------------------------------------------------ Row 2: Rincian Biaya & Daya
row("Rincian Komponen Biaya & Daya Listrik Real-Time", 6)
stat(
    "Total Daya Tembok (Wall)", WALL_W_NOW, 0, 7, 4, 4, unit="watt", dec=1,
    th=steps(("green", None), ("yellow", 35), ("red", 65)),
    desc="Total konsumsi daya aktual di stopkontak: (CPU + Sistem Dasar) / Efisiensi PSU.",
)
stat(
    "Daya CPU Package", CPU_W_NOW, 4, 7, 4, 4, unit="watt", dec=1,
    th=steps(("cyan", None), ("orange", 25), ("red", 45)),
    desc="Daya CPU dari RAPL (atau estimasi beban CPU jika RAPL tidak tersedia).",
)
stat(
    "Biaya Listrik / Jam", f"({WALL_W_NOW} / 1000) * $tarif_kwh", 8, 7, 4, 4, unit="currencyIDR", dec=2,
    th=steps(("blue", None)),
)
stat(
    "Biaya Listrik / Hari", f"(({WALL_W_24H}) * 0.024) * $tarif_kwh", 12, 7, 4, 4, unit="currencyIDR", dec=0,
    th=steps(("blue", None)),
)
stat(
    "Konsumsi Energi / Bulan", KWH_MONTH_EXPR, 16, 7, 4, 4, unit="kWh", dec=2,
    th=steps(("yellow", None)),
    desc="Total kWh per bulan (30 hari / 720 jam) berdasarkan rata-rata daya 24 jam terakhir.",
)
stat(
    "Biaya Tetap (Internet + Lain)", FIXED_COST_EXPR, 20, 7, 4, 4, unit="currencyIDR", dec=0,
    th=steps(("purple", None)),
    desc="Jumlah alokasi biaya tetap bulanan ($biaya_internet + $biaya_domain_lain).",
)

bargauge(
    "Rincian Komponen Biaya Bulanan (Rp/Bulan)",
    [
        {"expr": COST_CPU_MONTH_EXPR, "legend": "1. Listrik CPU Package", "instant": True},
        {"expr": COST_BASE_MONTH_EXPR, "legend": "2. Listrik Sistem Dasar (RAM/SSD/Fan)", "instant": True},
        {"expr": COST_PSU_LOSS_MONTH_EXPR, "legend": "3. Rugi Efisiensi PSU/Adaptor", "instant": True},
        {"expr": "vector($biaya_internet)", "legend": "4. Alokasi Internet / ISP", "instant": True},
        {"expr": "vector($biaya_domain_lain)", "legend": "5. Domain / Cloud / Perawatan", "instant": True},
    ],
    0, 11, 12, 8,
    unit="currencyIDR", dec=0,
    desc="Pecahan komponen pembentuk Total Biaya Bulanan agar terlihat pos biaya terbesar.",
)
ts(
    "Tren Daya Listrik: Wall Power vs CPU Package (Watt)",
    [
        {"expr": WALL_W_NOW, "legend": "Total Wall Power (Stopkontak)"},
        {"expr": CPU_W_NOW, "legend": "CPU Package"},
        {"expr": "vector($base_system_watt)", "legend": "Sistem Dasar (Non-CPU)"},
    ],
    12, 11, 12, 8,
    unit="watt", mn=0,
    colors={"Total Wall Power (Stopkontak)": "orange", "CPU Package": "blue", "Sistem Dasar (Non-CPU)": "green"},
)

# ------------------------------------------------------------------ Row 3: Realisasi Energi & Biaya
row("Realisasi Energi & Biaya Listrik (24 Jam / 7 Hari / 30 Hari)", 19)
stat("Energi 24 Jam (Wall)", KWH_24H_EXPR, 0, 20, 4, 4, unit="kWh", dec=2, th=steps(("green", None)))
stat("Biaya Listrik 24 Jam", f"({KWH_24H_EXPR}) * $tarif_kwh", 4, 20, 4, 4, unit="currencyIDR", dec=0, th=steps(("green", None)))
stat("Energi 7 Hari (Wall)", KWH_7D_EXPR, 8, 20, 4, 4, unit="kWh", dec=2, th=steps(("blue", None)))
stat("Biaya Listrik 7 Hari", f"({KWH_7D_EXPR}) * $tarif_kwh", 12, 20, 4, 4, unit="currencyIDR", dec=0, th=steps(("blue", None)))
stat("Energi 30 Hari (Wall)", KWH_30D_EXPR, 16, 20, 4, 4, unit="kWh", dec=2, th=steps(("purple", None)))
stat("Biaya Listrik 30 Hari", f"({KWH_30D_EXPR}) * $tarif_kwh", 20, 20, 4, 4, unit="currencyIDR", dec=0, th=steps(("purple", None)))

# ------------------------------------------------------------------ Row 4: Atribusi per Container Docker
row("Atribusi Biaya Listrik & Pemakaian RAM per Container Docker", 24)
bargauge(
    "Estimasi Biaya Listrik CPU per Container (Rp/Bulan)",
    [{"expr": CONTAINER_COST_EXPR, "legend": "{{name}}", "instant": True}],
    0, 25, 12, 9,
    unit="currencyIDR", dec=0,
    desc="Proporsi biaya listrik CPU bulanan berdasarkan rasio penggunaan CPU masing-masing container Docker.",
)
ts(
    "Docker Container Memory (MiB)",
    [{"expr": 'container_memory_working_set_bytes{name!="", image!=""} / 1024 / 1024', "legend": "{{name}}"}],
    12, 25, 12, 9,
    unit="mebibytes", mn=0,
)

# ------------------------------------------------------------------ Row 5: Kesehatan Hardware & Jaringan
row("Kesehatan Hardware & Jaringan Server Ubuntu", 34)
ts(
    "CPU Usage (%)",
    [{"expr": '100 - (avg by(instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)', "legend": "{{instance}}"}],
    0, 35, 12, 8, unit="percent", mn=0, mx=100,
)
ts(
    "RAM Usage (%)",
    [{"expr": "(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100", "legend": "RAM Usage"}],
    12, 35, 12, 8, unit="percent", mn=0, mx=100,
)
ts(
    "Disk Usage (%)",
    [{"expr": '100 * (1 - node_filesystem_avail_bytes{fstype!~"tmpfs|overlay|squashfs"} / node_filesystem_size_bytes{fstype!~"tmpfs|overlay|squashfs"})', "legend": "{{mountpoint}}"}],
    0, 43, 12, 8, unit="percent", mn=0, mx=100,
)
ts(
    "CPU Temperature (°C)",
    [{"expr": "node_hwmon_temp_celsius", "legend": "{{chip}} {{sensor}}"}],
    12, 43, 12, 8, unit="celsius",
)
ts(
    "Network Download (Mbps)",
    [{"expr": 'sum(rate(node_network_receive_bytes_total{device!~"lo|docker.*|veth.*|br-.*"}[5m])) * 8 / 1000000', "legend": "Download"}],
    0, 51, 12, 8, unit="Mbps", mn=0,
)
ts(
    "Network Upload (Mbps)",
    [{"expr": 'sum(rate(node_network_transmit_bytes_total{device!~"lo|docker.*|veth.*|br-.*"}[5m])) * 8 / 1000000', "legend": "Upload"}],
    12, 51, 12, 8, unit="Mbps", mn=0,
)


def custom_var(name, label, default_val, options_csv):
    opts = []
    for item in options_csv.split(","):
        opts.append({
            "selected": item == default_val,
            "text": item,
            "value": item,
        })
    return {
        "name": name,
        "label": label,
        "type": "custom",
        "query": options_csv,
        "current": {"selected": True, "text": default_val, "value": default_val},
        "options": opts,
        "hide": 0,
        "includeAll": False,
        "multi": False,
    }


def textbox_var(name, label, default_val):
    return {
        "name": name,
        "label": label,
        "type": "textbox",
        "query": default_val,
        "current": {"selected": True, "text": default_val, "value": default_val},
        "options": [{"selected": True, "text": default_val, "value": default_val}],
        "hide": 0,
    }


dash = {
    "id": None,
    "uid": "ubuntu-server-monitoring",
    "title": "Ubuntu Server Monitoring & Anggaran Biaya",
    "description": "Monitoring hardware Ubuntu server, daya RAPL, proyeksi listrik PLN, atribusi container, dan anggaran biaya bulanan.",
    "tags": ["ubuntu", "server", "homelab", "budget", "cost"],
    "timezone": "Asia/Jakarta",
    "schemaVersion": 39,
    "version": 4,
    "editable": True,
    "graphTooltip": 1,
    "refresh": "10m",
    "time": {"from": "now-24h", "to": "now"},
    "timepicker": {"refresh_intervals": ["1m", "5m", "10m", "15m", "30m", "1h"]},
    "templating": {
        "list": [
            custom_var("tarif_kwh", "Tarif PLN (Rp/kWh)", "1699.53", "1699.53,1444.70,1352,996.74"),
            textbox_var("base_system_watt", "Daya Sistem Dasar (W)", "12"),
            custom_var("psu_efficiency", "Efisiensi PSU", "0.85", "0.80,0.85,0.90,0.92,1.0"),
            textbox_var("cpu_tdp_watt", "TDP CPU Fallback (W)", "35"),
            textbox_var("biaya_internet", "Biaya Internet/Bulan (Rp)", "0"),
            textbox_var("biaya_domain_lain", "Biaya Domain/Lain (Rp)", "0"),
            textbox_var("anggaran_bulanan", "Target Anggaran/Bulan (Rp)", "150000"),
        ],
    },
    "annotations": {"list": []},
    "panels": panels,
}

out = Path(__file__).parent / "provisioning" / "dashboards" / "json" / "ubuntu-server-monitoring.json"
out.write_text(json.dumps(dash, indent=2, ensure_ascii=False), encoding="utf-8")
print("written", out, len(panels), "panels")
