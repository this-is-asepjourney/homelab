#!/usr/bin/env python3
"""Generate PT MQTT Collector & Machine Monitoring Grafana dashboard.

Usage: python grafana/gen_pt_collector_dashboard.py
"""
import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "prometheus"}
MACHINES = ["SSE-03A", "LHZ-033", "AN-3015DP", "LHZ-034S", "WB013"]

panels = []
_id = [0]


def nid() -> int:
    _id[0] += 1
    return _id[0]


def steps(*pairs):
    return {
        "mode": "absolute",
        "steps": [{"color": c, "value": v} for c, v in pairs],
    }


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


def row(title: str, y: int) -> None:
    panels.append({
        "id": nid(),
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y},
    })


def stat(
    title: str,
    expr: str,
    x: int,
    y: int,
    w: int,
    h: int = 4,
    unit: str = "none",
    dec: int = 0,
    th=None,
    color_mode: str = "value",
    graph_mode: str = "none",
    mappings=None,
    desc: str = "",
) -> None:
    defaults = {
        "unit": unit,
        "decimals": dec,
        "color": {"mode": "thresholds"},
        "thresholds": th or steps(("blue", None)),
        "noValue": "–",
    }
    if mappings:
        defaults["mappings"] = mappings
    panels.append({
        "id": nid(),
        "type": "stat",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi([{"expr": expr, "instant": True}]),
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "auto",
            "textMode": "auto",
            "colorMode": color_mode,
            "graphMode": graph_mode,
            "justifyMode": "center",
        },
    })


def bargauge(title: str, specs, x: int, y: int, w: int, h: int, unit: str = "none", desc: str = "") -> None:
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
                "decimals": 0,
                "min": 0,
                "color": {"mode": "palette-classic"},
                "thresholds": steps(("green", None)),
                "noValue": "0",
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


def ts(title: str, specs, x: int, y: int, w: int, h: int, unit: str = "none", mn=None, colors=None, desc: str = "") -> None:
    defaults = {
        "unit": unit,
        "color": {"mode": "palette-classic"},
        "custom": {
            "drawStyle": "line",
            "lineInterpolation": "smooth",
            "lineWidth": 2,
            "fillOpacity": 15,
            "gradientMode": "opacity",
            "showPoints": "never",
            "spanNulls": True,
        },
    }
    if mn is not None:
        defaults["min"] = mn
    overrides = [
        {
            "matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}],
        }
        for name, color in (colors or {}).items()
    ]
    panels.append({
        "id": nid(),
        "type": "timeseries",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi(specs, interval="15s"),
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    })


CONN_MAP = [
    {
        "type": "value",
        "options": {
            "0": {"text": "DISCONNECTED", "color": "red", "index": 0},
            "1": {"text": "CONNECTED", "color": "green", "index": 1},
        },
    }
]

MACHINE_MAP = [
    {
        "type": "value",
        "options": {
            "0": {"text": "OFFLINE", "color": "red", "index": 0},
            "1": {"text": "ONLINE", "color": "green", "index": 1},
        },
    }
]

# ------------------------------------------------------------------ Row 1: Collector KPI Overview
row("PT MQTT Collector Overview", 0)
stat(
    "Source Broker PT (10.109.25.97)",
    "max(pt_collector_source_connected) or vector(0)",
    0, 1, 4, 4,
    th=steps(("red", None), ("green", 1)),
    color_mode="background",
    mappings=CONN_MAP,
    desc="Status koneksi collector ke broker MQTT lokal PT (10.109.25.97:1883).",
)
stat(
    "Destination Broker Home",
    "max(pt_collector_dest_connected) or vector(0)",
    4, 1, 4, 4,
    th=steps(("red", None), ("green", 1)),
    color_mode="background",
    mappings=CONN_MAP,
    desc="Status koneksi collector via Tailscale ke Mosquitto homelab rumah.",
)
stat(
    "Source Messages (Realtime)",
    "sum(rate(pt_collector_source_messages_total[5m]) * 60) or vector(0)",
    8, 1, 4, 4,
    unit="none", dec=1,
    th=steps(("blue", None), ("green", 1)),
    graph_mode="area",
    desc="Kecepatan pesan masuk dari broker PT (pesan/menit).",
)
stat(
    "Messages Forwarded (Counter)",
    "max(pt_collector_forwarded_messages_total) or vector(0)",
    12, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("green", None)),
    graph_mode="area",
    desc="Total kumulatif pesan PT yang berhasil terkirim (QoS 1) ke broker rumah.",
)
stat(
    "Pending Buffer (Queue)",
    "max(pt_collector_pending_buffer_count) or vector(0)",
    16, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("green", None), ("yellow", 1), ("red", 100)),
    color_mode="background",
    desc="Jumlah pesan yang sedang antre di SQLite (collector.db) saat link Tailscale/rumah putus.",
)
stat(
    "Collector Uptime",
    "max(pt_collector_uptime_seconds) or vector(0)",
    20, 1, 4, 4,
    unit="s", dec=0,
    th=steps(("purple", None)),
    desc="Lama container pt-mqtt-collector berjalan sejak start terakhir.",
)

# ------------------------------------------------------------------ Row 2: Throughput & Buffer Queue
row("Throughput & SQLite Persistent Buffer", 5)
ts(
    "Source vs Forwarded Throughput (msg/menit)",
    [
        {"expr": "sum(rate(pt_collector_source_messages_total[5m])) * 60", "legend": "Source Messages / menit"},
        {"expr": "sum(rate(pt_collector_forwarded_messages_total[5m])) * 60", "legend": "Forwarded / menit"},
    ],
    0, 6, 12, 7,
    mn=0,
    colors={"Source Messages / menit": "blue", "Forwarded / menit": "green"},
)
ts(
    "Pending Buffer Queue & Flush Activity",
    [
        {"expr": "max(pt_collector_pending_buffer_count)", "legend": "Pending Queue (SQLite)"},
        {"expr": "sum(rate(pt_collector_buffer_enqueued_total[5m])) * 60", "legend": "Enqueued / menit"},
        {"expr": "sum(rate(pt_collector_buffer_flushed_total[5m])) * 60", "legend": "Flushed / menit"},
    ],
    12, 6, 12, 7,
    mn=0,
    colors={"Pending Queue (SQLite)": "orange", "Enqueued / menit": "red", "Flushed / menit": "green"},
)

# ------------------------------------------------------------------ Row 3: Machine Monitoring (5 Mesin Produksi)
row("Machine Monitoring (5 Mesin Produksi PT)", 13)
for idx, machine in enumerate(MACHINES):
    stat(
        machine,
        f'max(pt_machine_online{{machine_id="{machine}"}}) or vector(0)',
        idx * 4, 14, 4, 4,
        th=steps(("red", None), ("green", 1)),
        color_mode="background",
        mappings=MACHINE_MAP,
        desc=f"Status konektivitas telemetri mesin produksi {machine}.",
    )

stat(
    "Mesin Online (x / 5)",
    'sum(pt_machine_online{machine_id=~"SSE-03A|LHZ-033|AN-3015DP|LHZ-034S|WB013"}) or vector(0)',
    20, 14, 4, 4,
    unit="none", dec=0,
    th=steps(("red", None), ("yellow", 1), ("green", 5)),
    desc="Jumlah mesin utama dari 5 target yang aktif mengirim data.",
)

# ------------------------------------------------------------------ Row 4: Per-Machine Activity & Telemetry
row("Aktivitas & Telemetri Detail per Mesin", 18)
bargauge(
    "Total Messages per Machine",
    [{"expr": 'max by (machine_id) (pt_machine_messages_total{machine_id=~"$machine"})', "legend": "{{machine_id}}", "instant": True}],
    0, 19, 8, 8,
    desc="Total pesan yang diterima collector dari masing-masing mesin.",
)
ts(
    "Message Rate per Machine (msg/menit)",
    [{"expr": 'sum by (machine_id) (rate(pt_machine_messages_total{machine_id=~"$machine"}[5m])) * 60', "legend": "{{machine_id}}"}],
    8, 19, 8, 8,
    mn=0,
)
ts(
    "Telemetri Mesin (Count / Temp / Cycle / Handling)",
    [
        {"expr": 'max by (machine_id) (pt_machine_count{machine_id=~"$machine"})', "legend": "{{machine_id}} Count"},
        {"expr": 'max by (machine_id) (pt_machine_temperature{machine_id=~"$machine"})', "legend": "{{machine_id}} Temp"},
        {"expr": 'max by (machine_id) (pt_machine_cycle_time{machine_id=~"$machine"})', "legend": "{{machine_id}} Cycle Time"},
        {"expr": 'max by (machine_id) (pt_machine_handling_time{machine_id=~"$machine"})', "legend": "{{machine_id}} Handling"},
    ],
    16, 19, 8, 8,
    desc="Field numerik (count/temperature/cycle_time/handling_time) yang terekstrak dari payload JSON mesin.",
)

# ------------------------------------------------------------------ Row 5: Raw PT Telemetry
row("Raw PT Telemetry (Otomatis dari Payload Broker PT)", 27)
ts(
    "Raw PT Telemetry (Otomatis dari Payload Broker PT)",
    [{"expr": '{__name__=~"pt_telemetry_.*"}', "legend": "{{__name__}} {{MCID}}{{machine_id}}{{device}}"}],
    0, 28, 24, 8,
    desc="Menampilkan otomatis seluruh field numerik dari payload asli PT yang diteruskan ke company/pt/#.",
)

machine_options = [{"selected": True, "text": "All", "value": "$__all"}] + [
    {"selected": False, "text": m, "value": m} for m in MACHINES
]

dash = {
    "id": None,
    "uid": "pt-mqtt-collector",
    "title": "PT MQTT Collector & Machine Monitoring",
    "description": "Monitoring jembatan MQTT PT (10.109.25.97) -> Tailscale -> Homelab Mosquitto, antrean SQLite, dan 5 mesin produksi.",
    "tags": ["pt", "mqtt", "collector", "machines", "industrial-iot"],
    "timezone": "Asia/Jakarta",
    "schemaVersion": 39,
    "version": 2,
    "editable": True,
    "graphTooltip": 1,
    "refresh": "15s",
    "time": {"from": "now-6h", "to": "now"},
    "timepicker": {"refresh_intervals": ["10s", "15s", "30s", "1m", "5m", "10m"]},
    "templating": {
        "list": [
            {
                "name": "machine",
                "label": "Mesin Produksi",
                "type": "custom",
                "query": ",".join(MACHINES),
                "current": {"selected": True, "text": "All", "value": "$__all"},
                "options": machine_options,
                "hide": 0,
                "includeAll": True,
                "allValue": ".*",
                "multi": True,
            }
        ]
    },
    "annotations": {"list": []},
    "panels": panels,
}

out = Path(__file__).parent / "provisioning" / "dashboards" / "json" / "pt-mqtt-collector.json"
out.write_text(json.dumps(dash, indent=2, ensure_ascii=False), encoding="utf-8")
print("written", out, len(panels), "panels")
