#!/usr/bin/env python3
"""Generate PT Industrial IoT Realtime Monitoring Grafana dashboard.

Aligned with real ESP32 MQTT payloads (/SysCtrl, /Event/Cnt, /Event/Handling,
/Event/Mchn_time, /Event/Teaching, /HeatPress/NonSewing/Data) + collector KPIs.

Usage: python grafana/gen_pt_collector_dashboard.py
"""
import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "prometheus"}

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
        if spec.get("format"):
            item["format"] = spec["format"]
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
    legend: str = "__auto",
    text_mode: str = "auto",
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
        "targets": targets_multi([{"expr": expr, "instant": True, "legend": legend}]),
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "auto",
            "textMode": text_mode,
            "colorMode": color_mode,
            "graphMode": graph_mode,
            "justifyMode": "center",
        },
    })


def bargauge(title: str, specs, x: int, y: int, w: int, h: int, unit: str = "none", dec: int = 0, desc: str = "") -> None:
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
        "targets": targets_multi(specs, interval="5s"),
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

# ------------------------------------------------------------------ Row 1: Ringkasan Fleet Mesin PT
row("Ringkasan Fleet Mesin PT (Realtime)", 0)
stat(
    "Total Mesin Terdeteksi",
    "count(max by (machine_id) (pt_machine_online)) or vector(0)",
    0, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("blue", None), ("green", 1)),
    desc="Jumlah total mesin di PT yang mengirim data MQTT.",
)
stat(
    "Mesin Online",
    "sum(max by (machine_id) (pt_machine_online)) or vector(0)",
    4, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("red", None), ("green", 1)),
    color_mode="background",
    desc="Mesin dengan /SysCtrl ON atau aktif mengirim data terbaru.",
)
stat(
    "Mesin Offline",
    "count((max by (machine_id) (pt_machine_online)) == 0) or vector(0)",
    8, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("green", None), ("yellow", 1), ("red", 3)),
    desc="Mesin yang terputus (LWT OFF atau timeout).",
)
stat(
    "Output Hari Ini (CUR_CYCLE)",
    'sum(max by (machine_id) (pt_machine_cur_cycle{machine_id=~"$machine"})) or vector(0)',
    12, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("blue", None), ("green", 1)),
    graph_mode="area",
    desc="Total siklus press harian (CUR_CYCLE) dari /Event/Cnt.",
)
stat(
    "Total Akumulasi (SUM_CYCLE)",
    'sum(max by (machine_id) (pt_machine_sum_cycle{machine_id=~"$machine"})) or vector(0)',
    16, 1, 4, 4,
    unit="none", dec=0,
    th=steps(("purple", None)),
    desc="Akumulasi total siklus (SUM_CYCLE) dari seluruh mesin terpilih.",
)
stat(
    "Rata-rata Suhu Aktual (PV)",
    'avg(max by (machine_id) (pt_machine_temp_pv{machine_id=~"$machine"}) > 0) or vector(0)',
    20, 1, 4, 4,
    unit="celsius", dec=1,
    th=steps(("blue", None), ("green", 40), ("red", 180)),
    desc="Rata-rata suhu aktual (PV) MAX6675 dari /HeatPress/NonSewing/Data.",
)

# ------------------------------------------------------------------ Row 2: Status Live & Tabel Ringkasan Semua Mesin
row("Status Live & Tabel Lengkap Semua Mesin PT (Auto-Discovery)", 5)
stat(
    "Status Live Semua Mesin PT (Auto)",
    'max by (machine_id) (pt_machine_online{machine_id=~"$machine"})',
    0, 6, 24, 4,
    th=steps(("red", None), ("green", 1)),
    color_mode="background",
    mappings=MACHINE_MAP,
    legend="{{machine_id}}",
    text_mode="value_and_name",
    desc="Kartu status realtime untuk setiap mesin yang terdeteksi (korelasi otomatis via MAC).",
)

TABLE_GROUP = "(machine_id, model, ip, mac, firmware)"
panels.append({
    "id": nid(),
    "type": "table",
    "title": "Info & Telemetri Lengkap Semua Mesin PT",
    "description": "Gabungan otomatis /SysCtrl (Model, IP, MAC, FW), /Event/Cnt, /HeatPress/NonSewing/Data (PV/SV), /Event/Mchn_time, dan /Event/Handling.",
    "datasource": DS,
    "gridPos": {"h": 8, "w": 24, "x": 0, "y": 10},
    "targets": targets_multi([
        {"expr": f'max by {TABLE_GROUP} (pt_machine_online{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_cur_cycle{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_sum_cycle{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_temp_pv{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_temp_sv{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_pow_time_sec{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_act_time_sec{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {TABLE_GROUP} (pt_machine_handling_time_sec{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'min by {TABLE_GROUP} (pt_machine_last_seen_age_sec{{machine_id=~"$machine"}})', "legend": "", "instant": True, "format": "table"},
    ]),
    "transformations": [
        {"id": "merge", "options": {}},
        {
            "id": "organize",
            "options": {
                "excludeByName": {"Time": True},
                "indexByName": {
                    "machine_id": 0,
                    "Value #A": 1,
                    "model": 2,
                    "ip": 3,
                    "mac": 4,
                    "firmware": 5,
                    "Value #B": 6,
                    "Value #C": 7,
                    "Value #D": 8,
                    "Value #E": 9,
                    "Value #F": 10,
                    "Value #G": 11,
                    "Value #H": 12,
                    "Value #I": 13,
                },
                "renameByName": {
                    "machine_id": "Mesin",
                    "Value #A": "Status",
                    "model": "Model",
                    "ip": "IP",
                    "mac": "MAC",
                    "firmware": "Firmware",
                    "Value #B": "Output Hari Ini",
                    "Value #C": "Total Output",
                    "Value #D": "Suhu PV (°C)",
                    "Value #E": "Target SV (°C)",
                    "Value #F": "Power Time",
                    "Value #G": "Active Time",
                    "Value #H": "Handling (s)",
                    "Value #I": "Update (dtk)",
                },
            },
        },
    ],
    "fieldConfig": {
        "defaults": {
            "custom": {"align": "auto", "cellOptions": {"type": "auto"}, "inspect": False},
            "mappings": [],
            "thresholds": steps(("blue", None)),
        },
        "overrides": [
            {
                "matcher": {"id": "byName", "options": "Status"},
                "properties": [
                    {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "basic"}},
                    {"id": "mappings", "value": MACHINE_MAP},
                ],
            },
            {
                "matcher": {"id": "byName", "options": "Output Hari Ini"},
                "properties": [{"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Total Output"},
                "properties": [{"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Suhu PV (°C)"},
                "properties": [{"id": "unit", "value": "celsius"}, {"id": "decimals", "value": 1}],
            },
            {
                "matcher": {"id": "byName", "options": "Target SV (°C)"},
                "properties": [{"id": "unit", "value": "celsius"}, {"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Power Time"},
                "properties": [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Active Time"},
                "properties": [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Handling (s)"},
                "properties": [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Update (dtk)"},
                "properties": [
                    {"id": "unit", "value": "s"},
                    {"id": "decimals", "value": 0},
                    {
                        "id": "mappings",
                        "value": [{"type": "value", "options": {"-1": {"text": "Belum ada data", "index": 0}}}],
                    },
                ],
            },
        ],
    },
    "options": {
        "showHeader": True,
        "cellHeight": "sm",
        "footer": {"show": False, "reducer": ["sum"], "fields": ""},
        "sortBy": [{"displayName": "Status", "desc": True}],
    },
})

# ------------------------------------------------------------------ Row 3: Monitoring Suhu Heat Press (PV vs SV)
row("Monitoring Suhu Heat Press (/HeatPress/NonSewing/Data — PV vs SV)", 18)
ts(
    "Tren Suhu Aktual (PV) vs Target (SV) (°C)",
    [
        {"expr": 'max by (machine_id) (pt_machine_temp_pv{machine_id=~"$machine"})', "legend": "{{machine_id}} PV (Aktual)"},
        {"expr": 'max by (machine_id) (pt_machine_temp_sv{machine_id=~"$machine"})', "legend": "{{machine_id}} SV (Target)"},
    ],
    0, 19, 15, 8,
    unit="celsius", mn=0,
    desc="Grafik realtime suhu thermocouple MAX6675 (PV) terhadap target suhu (SV).",
)
bargauge(
    "Suhu Aktual (PV °C) per Mesin",
    [{"expr": 'max by (machine_id) (pt_machine_temp_pv{machine_id=~"$machine"})', "legend": "{{machine_id}}", "instant": True}],
    15, 19, 9, 8,
    unit="celsius", dec=1,
)

# ------------------------------------------------------------------ Row 4: Monitoring Produksi & Counting (/Event/Cnt)
row("Monitoring Produksi & Counting (/Event/Cnt — CUR_CYCLE / SUM_CYCLE)", 27)
bargauge(
    "Output Harian (CUR_CYCLE) per Mesin",
    [{"expr": 'max by (machine_id) (pt_machine_cur_cycle{machine_id=~"$machine"})', "legend": "{{machine_id}}", "instant": True}],
    0, 28, 9, 8,
)
ts(
    "Tren Output Harian (CUR_CYCLE) & Kecepatan Press (press/menit)",
    [
        {"expr": 'max by (machine_id) (pt_machine_cur_cycle{machine_id=~"$machine"})', "legend": "{{machine_id}} CUR_CYCLE"},
        {"expr": 'sum by (machine_id) (rate(pt_machine_sum_cycle{machine_id=~"$machine"}[2m])) * 60', "legend": "{{machine_id}} press/menit"},
    ],
    9, 28, 15, 8,
    mn=0,
)

# ------------------------------------------------------------------ Row 5: Runtime, Utilisasi & Teaching
row("Runtime Mesin, Utilisasi & Parameter Teaching (/Event/Mchn_time & /Event/Teaching)", 36)
bargauge(
    "Runtime Mesin (Power / Motor / Active Time)",
    [
        {"expr": 'max by (machine_id) (pt_machine_pow_time_sec{machine_id=~"$machine"})', "legend": "{{machine_id}} POW_TIME", "instant": True},
        {"expr": 'max by (machine_id) (pt_machine_moto_time_sec{machine_id=~"$machine"})', "legend": "{{machine_id}} MOTO_TIME", "instant": True},
        {"expr": 'max by (machine_id) (pt_machine_act_time_sec{machine_id=~"$machine"})', "legend": "{{machine_id}} ACT_TIME", "instant": True},
    ],
    0, 37, 12, 8,
    unit="s",
)
panels.append({
    "id": nid(),
    "type": "table",
    "title": "Utilisasi, Handling & Parameter Teaching (STI / TRI / DLY)",
    "description": "Data /Event/Mchn_time, /Event/Handling, dan /Event/Teaching per mesin.",
    "datasource": DS,
    "gridPos": {"h": 8, "w": 12, "x": 12, "y": 37},
    "targets": targets_multi([
        {"expr": 'max by (machine_id, process_id) (pt_machine_utilization_pct{machine_id=~"$machine"})', "legend": "", "instant": True, "format": "table"},
        {"expr": 'max by (machine_id, process_id) (pt_machine_handling_time_sec{machine_id=~"$machine"})', "legend": "", "instant": True, "format": "table"},
        {"expr": 'max by (machine_id, process_id) (pt_machine_teach_sti{machine_id=~"$machine"})', "legend": "", "instant": True, "format": "table"},
        {"expr": 'max by (machine_id, process_id) (pt_machine_teach_tri{machine_id=~"$machine"})', "legend": "", "instant": True, "format": "table"},
        {"expr": 'max by (machine_id, process_id) (pt_machine_teach_dly{machine_id=~"$machine"})', "legend": "", "instant": True, "format": "table"},
        {"expr": 'max by (machine_id, process_id) (pt_machine_sum_sti{machine_id=~"$machine"})', "legend": "", "instant": True, "format": "table"},
    ]),
    "transformations": [
        {"id": "merge", "options": {}},
        {
            "id": "organize",
            "options": {
                "excludeByName": {"Time": True},
                "renameByName": {
                    "machine_id": "Mesin",
                    "process_id": "Process ID",
                    "Value #A": "Utilisasi (%)",
                    "Value #B": "Handling (s)",
                    "Value #C": "STI (Stitch)",
                    "Value #D": "TRI (Trigger)",
                    "Value #E": "DLY (Delay)",
                    "Value #F": "SUM_STI",
                },
            },
        },
    ],
    "fieldConfig": {
        "defaults": {
            "custom": {"align": "auto", "cellOptions": {"type": "auto"}, "inspect": False},
            "thresholds": steps(("blue", None)),
        },
        "overrides": [
            {"matcher": {"id": "byName", "options": "Utilisasi (%)"}, "properties": [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 1}]},
            {"matcher": {"id": "byName", "options": "Handling (s)"}, "properties": [{"id": "unit", "value": "s"}, {"id": "decimals", "value": 0}]},
        ],
    },
    "options": {"showHeader": True, "cellHeight": "sm"},
})

# ------------------------------------------------------------------ Row 6: Kesehatan Jembatan pt-mqtt-collector
row("Kesehatan Jembatan pt-mqtt-collector (PT 10.109.25.97 → Rumah)", 45)
stat(
    "Source Broker PT (10.109.25.97)",
    "max(pt_collector_source_connected) or vector(0)",
    0, 46, 4, 4,
    th=steps(("red", None), ("green", 1)),
    color_mode="background",
    mappings=CONN_MAP,
)
stat(
    "Destination Broker Home",
    "max(pt_collector_dest_connected) or vector(0)",
    4, 46, 4, 4,
    th=steps(("red", None), ("green", 1)),
    color_mode="background",
    mappings=CONN_MAP,
)
stat(
    "Source Messages (Realtime)",
    "sum(rate(pt_collector_source_messages_total[2m]) * 60) or vector(0)",
    8, 46, 4, 4,
    unit="none", dec=1,
    th=steps(("blue", None), ("green", 1)),
    graph_mode="area",
)
stat(
    "Messages Forwarded (Counter)",
    "max(pt_collector_forwarded_messages_total) or vector(0)",
    12, 46, 4, 4,
    unit="none", dec=0,
    th=steps(("green", None)),
    graph_mode="area",
)
stat(
    "Pending Buffer (Queue)",
    "max(pt_collector_pending_buffer_count) or vector(0)",
    16, 46, 4, 4,
    unit="none", dec=0,
    th=steps(("green", None), ("yellow", 1), ("red", 100)),
    color_mode="background",
)
stat(
    "Collector Uptime",
    "max(pt_collector_uptime_seconds) or vector(0)",
    20, 46, 4, 4,
    unit="s", dec=0,
    th=steps(("purple", None)),
)
ts(
    "Source vs Forwarded Throughput (msg/menit)",
    [
        {"expr": "sum(rate(pt_collector_source_messages_total[2m])) * 60", "legend": "Source Messages / menit"},
        {"expr": "sum(rate(pt_collector_forwarded_messages_total[2m])) * 60", "legend": "Forwarded / menit"},
    ],
    0, 50, 12, 7,
    mn=0,
    colors={"Source Messages / menit": "blue", "Forwarded / menit": "green"},
)
ts(
    "Pending Buffer Queue & Flush Activity",
    [
        {"expr": "max(pt_collector_pending_buffer_count)", "legend": "Pending Queue (SQLite)"},
        {"expr": "sum(rate(pt_collector_buffer_enqueued_total[2m])) * 60", "legend": "Enqueued / menit"},
        {"expr": "sum(rate(pt_collector_buffer_flushed_total[2m])) * 60", "legend": "Flushed / menit"},
    ],
    12, 50, 12, 7,
    mn=0,
    colors={"Pending Queue (SQLite)": "orange", "Enqueued / menit": "red", "Flushed / menit": "green"},
)

dash = {
    "id": None,
    "uid": "pt-mqtt-collector",
    "title": "PT Industrial IoT — Monitoring Mesin Produksi (Realtime)",
    "description": "Monitoring realtime mesin produksi PT (/SysCtrl, /Event/Cnt, /HeatPress/NonSewing/Data, /Event/Mchn_time, /Event/Handling, /Event/Teaching).",
    "tags": ["pt", "mqtt", "collector", "machines", "heatpress", "industrial-iot"],
    "timezone": "Asia/Jakarta",
    "schemaVersion": 39,
    "version": 4,
    "editable": True,
    "graphTooltip": 1,
    "refresh": "5s",
    "time": {"from": "now-6h", "to": "now"},
    "timepicker": {"refresh_intervals": ["5s", "10s", "15s", "30s", "1m", "5m"]},
    "templating": {
        "list": [
            {
                "name": "machine",
                "label": "Mesin Produksi",
                "type": "query",
                "datasource": DS,
                "definition": "label_values(pt_machine_online, machine_id)",
                "query": {"query": "label_values(pt_machine_online, machine_id)", "refId": "StandardVariableQuery"},
                "refresh": 2,
                "sort": 1,
                "includeAll": True,
                "allValue": ".*",
                "multi": True,
                "hide": 0,
            }
        ]
    },
    "annotations": {"list": []},
    "panels": panels,
}

out = Path(__file__).parent / "provisioning" / "dashboards" / "json" / "pt-mqtt-collector.json"
out.write_text(json.dumps(dash, indent=2, ensure_ascii=False), encoding="utf-8")
print("written", out, len(panels), "panels")
