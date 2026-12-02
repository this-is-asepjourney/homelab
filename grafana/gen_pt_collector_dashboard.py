#!/usr/bin/env python3
"""Generate modern, executive PT Industrial IoT Grafana dashboard (version 6).

Includes radial gauges, donut pie charts, dual-axis production bar+line chart,
dashed SV vs gradient PV temperature chart, temperature deviation chart, Gantt
state timeline, MAC-unique machine table, conflict alerts, and collapsible
collector diagnostics.

Usage: python grafana/gen_pt_collector_dashboard.py
"""
import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "prometheus"}

VALID_MACHINE = (
    'machine_id!~"^-$|^(Data|Teaching|SysCtrl|Event|Cnt|Handling|Mchn_time|HeatPress)$|'
    '^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$",mac!="-"'
)
BASE_SELECTOR = f'machine_id=~"$machine",{VALID_MACHINE}'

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


def stat_panel(
    title: str,
    expr: str,
    x: int,
    y: int,
    w: int,
    h: int = 4,
    unit: str = "none",
    dec: int = 0,
    th=None,
    graph_mode: str = "none",
    mappings=None,
    desc: str = "",
) -> dict:
    defaults = {
        "unit": unit,
        "decimals": dec,
        "color": {"mode": "thresholds"},
        "thresholds": th or steps(("blue", None)),
        "noValue": "–",
    }
    if mappings:
        defaults["mappings"] = mappings
    return {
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
            "textMode": "value",
            "colorMode": "value",
            "graphMode": graph_mode,
            "justifyMode": "center",
        },
    }


def gauge_panel(
    title: str,
    expr: str,
    x: int,
    y: int,
    w: int,
    h: int,
    unit: str,
    mn: float,
    mx: float,
    th,
    dec: int = 1,
    legend: str = "{{machine_id}}",
    desc: str = "",
) -> dict:
    return {
        "id": nid(),
        "type": "gauge",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi([{"expr": expr, "instant": True, "legend": legend}]),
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
    }


def donut_panel(
    title: str,
    specs,
    x: int,
    y: int,
    w: int,
    h: int,
    unit: str = "none",
    dec: int = 0,
    colors=None,
    desc: str = "",
) -> dict:
    overrides = [
        {
            "matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}],
        }
        for name, color in (colors or {}).items()
    ]
    return {
        "id": nid(),
        "type": "piechart",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi(specs),
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "decimals": dec,
                "color": {"mode": "palette-classic"},
                "noValue": "0",
            },
            "overrides": overrides,
        },
        "options": {
            "pieType": "donut",
            "displayLabels": ["percent"],
            "legend": {
                "displayMode": "table",
                "placement": "right",
                "showLegend": True,
                "values": ["value", "percent"],
            },
            "tooltip": {"mode": "single", "sort": "desc"},
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        },
    }


def state_timeline_panel(
    title: str,
    expr: str,
    x: int,
    y: int,
    w: int,
    h: int,
    mappings,
    th,
    legend: str = "{{machine_id}}",
    desc: str = "",
) -> dict:
    return {
        "id": nid(),
        "type": "state-timeline",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi([{"expr": expr, "legend": legend}], interval="15s"),
        "fieldConfig": {
            "defaults": {
                "color": {"mode": "thresholds"},
                "thresholds": th,
                "mappings": mappings,
                "custom": {
                    "fillOpacity": 80,
                    "lineWidth": 0,
                    "spanNulls": True,
                },
            },
            "overrides": [],
        },
        "options": {
            "showValue": "auto",
            "mergeValues": True,
            "alignValue": "center",
            "rowHeight": 0.85,
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "single", "sort": "none"},
        },
    }


def ts_panel(
    title: str,
    specs,
    x: int,
    y: int,
    w: int,
    h: int,
    unit: str = "none",
    mn=None,
    colors=None,
    extra_overrides=None,
    draw_style: str = "line",
    fill_opacity: int = 16,
    gradient_mode: str = "scheme",
    desc: str = "",
) -> dict:
    defaults = {
        "unit": unit,
        "color": {"mode": "palette-classic"},
        "custom": {
            "drawStyle": draw_style,
            "lineInterpolation": "smooth",
            "lineWidth": 2,
            "fillOpacity": fill_opacity,
            "gradientMode": gradient_mode,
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
    if extra_overrides:
        overrides.extend(extra_overrides)
    return {
        "id": nid(),
        "type": "timeseries",
        "title": title,
        "description": desc,
        "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "targets": targets_multi(specs, interval="10s"),
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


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

ALERT_LEVEL_MAP = [
    {
        "type": "value",
        "options": {
            "0": {"text": "OK", "color": "green", "index": 0},
            "1": {"text": "WARNING", "color": "orange", "index": 1},
            "2": {"text": "CRITICAL", "color": "red", "index": 2},
        },
    }
]

SEVERITY_MAP = [
    {
        "type": "value",
        "options": {
            "1": {"text": "WARNING", "color": "orange", "index": 0},
            "2": {"text": "CRITICAL", "color": "red", "index": 1},
        },
    }
]

# ------------------------------------------------------------------ Row 1: Ringkasan Produksi & Status Fleet PT (y=0..4)
row("Ringkasan Produksi & Status Fleet PT", 0)
panels.append(stat_panel(
    "Total Mesin",
    f"count(max by (mac) (pt_machine_online{{{VALID_MACHINE}}})) or vector(0)",
    0, 1, 4, 4,
    th=steps(("blue", None), ("green", 1)),
    desc="Jumlah mesin fisik unik (berdasarkan MAC) di SQLite registry.",
))
panels.append(stat_panel(
    "Online",
    f"sum(max by (mac) (pt_machine_online{{{VALID_MACHINE}}})) or vector(0)",
    4, 1, 4, 4,
    th=steps(("red", None), ("green", 1)),
    desc="Mesin aktif mengirim data atau /SysCtrl ON.",
))
panels.append(stat_panel(
    "Offline",
    f"count((max by (mac) (pt_machine_online{{{VALID_MACHINE}}})) == 0) or vector(0)",
    8, 1, 4, 4,
    th=steps(("green", None), ("orange", 1), ("red", 3)),
    desc="Mesin offline (LWT OFF atau timeout).",
))
panels.append(stat_panel(
    "Output Hari Ini",
    f'sum(max by (mac) (pt_machine_cur_cycle{{{BASE_SELECTOR}}})) or vector(0)',
    12, 1, 4, 4,
    th=steps(("blue", None), ("green", 1)),
    graph_mode="area",
    desc="Total siklus press harian (CUR_CYCLE) dari /Event/Cnt.",
))
panels.append(stat_panel(
    "Total Output",
    f'sum(max by (mac) (pt_machine_sum_cycle{{{BASE_SELECTOR}}})) or vector(0)',
    16, 1, 4, 4,
    th=steps(("purple", None)),
    desc="Akumulasi total siklus (SUM_CYCLE).",
))
panels.append(stat_panel(
    "Alert Konflik",
    "max(pt_collector_active_alerts_count) or vector(0)",
    20, 1, 4, 4,
    th=steps(("green", None), ("orange", 1), ("red", 2)),
    desc="Alert jika ada MAC / IOT_MODEL / MCID duplikat atau konflik.",
))

# ------------------------------------------------------------------ Row 2: Visualisasi Live (y=5..12)
row("Visualisasi Live: Suhu, Utilisasi & Distribusi Output", 5)
panels.append(gauge_panel(
    "Suhu Aktual (PV °C)",
    f'max by (machine_id) (pt_machine_temp_pv{{{BASE_SELECTOR}}})',
    0, 6, 6, 7,
    unit="celsius", mn=0, mx=250, dec=1,
    th=steps(("blue", None), ("green", 40), ("orange", 175), ("red", 210)),
    desc="Gauge radial suhu aktual thermocouple MAX6675 per mesin.",
))
panels.append(gauge_panel(
    "Utilisasi Mesin (%)",
    f'max by (machine_id) (pt_machine_utilization_pct{{{BASE_SELECTOR}}})',
    6, 6, 6, 7,
    unit="percent", mn=0, mx=100, dec=1,
    th=steps(("red", None), ("orange", 30), ("green", 60)),
    desc="Rasio ACT_TIME / POW_TIME (%) dari /Event/Mchn_time.",
))
panels.append(donut_panel(
    "Share Output per Mesin (CUR_CYCLE)",
    [{"expr": f'max by (machine_id) (pt_machine_cur_cycle{{{BASE_SELECTOR}}})', "legend": "{{machine_id}}", "instant": True}],
    12, 6, 6, 7,
    desc="Proporsi kontribusi output harian antar mesin produksi.",
))
panels.append(donut_panel(
    "Komposisi Runtime (Active vs Standby)",
    [
        {"expr": f'sum(max by (mac) (pt_machine_act_time_sec{{{BASE_SELECTOR}}}))', "legend": "Active Press", "instant": True},
        {
            "expr": f'sum(clamp_min(max by (mac) (pt_machine_pow_time_sec{{{BASE_SELECTOR}}}) - max by (mac) (pt_machine_act_time_sec{{{BASE_SELECTOR}}}), 0))',
            "legend": "Standby / Idle",
            "instant": True,
        },
    ],
    18, 6, 6, 7,
    unit="s",
    colors={"Active Press": "green", "Standby / Idle": "blue"},
    desc="Perbandingan waktu aktif press terhadap waktu standby mesin menyala.",
))

# ------------------------------------------------------------------ Row 3: Tren Realtime (y=13..27)
row("Tren Realtime: Suhu Heat Press, Produksi & Timeline Status", 13)
panels.append(ts_panel(
    "Suhu Heat Press: Aktual (PV) vs Target (SV)",
    [
        {"expr": f'max by (machine_id) (pt_machine_temp_pv{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} PV"},
        {"expr": f'max by (machine_id) (pt_machine_temp_sv{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} SV"},
    ],
    0, 14, 12, 8,
    unit="celsius", mn=0,
    fill_opacity=22,
    gradient_mode="scheme",
    extra_overrides=[
        {
            "matcher": {"id": "byRegexp", "options": ".*SV.*"},
            "properties": [
                {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}},
                {"id": "custom.fillOpacity", "value": 0},
                {"id": "color", "value": {"mode": "fixed", "fixedColor": "orange"}},
            ],
        }
    ],
    desc="Garis solid bergradien = suhu aktual (PV); garis putus-putus = target (SV).",
))
panels.append(ts_panel(
    "Produksi (CUR_CYCLE) & Kecepatan (press/menit)",
    [
        {"expr": f'max by (machine_id) (pt_machine_cur_cycle{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} CUR_CYCLE"},
        {"expr": f'sum by (machine_id) (rate(pt_machine_sum_cycle{{{BASE_SELECTOR}}}[2m])) * 60', "legend": "{{machine_id}} press/menit"},
    ],
    12, 14, 12, 8,
    mn=0,
    fill_opacity=18,
    gradient_mode="opacity",
    extra_overrides=[
        {
            "matcher": {"id": "byRegexp", "options": ".*press/menit.*"},
            "properties": [
                {"id": "custom.drawStyle", "value": "bars"},
                {"id": "custom.fillOpacity", "value": 45},
                {"id": "custom.axisPlacement", "value": "right"},
                {"id": "custom.axisLabel", "value": "press/menit"},
            ],
        }
    ],
    desc="Kurva kiri = akumulasi CUR_CYCLE; batang kanan = laju press per menit.",
))
panels.append(state_timeline_panel(
    "Timeline Status Mesin (ONLINE / OFFLINE)",
    f'max by (machine_id) (pt_machine_online{{{BASE_SELECTOR}}})',
    0, 22, 14, 6,
    mappings=MACHINE_MAP,
    th=steps(("red", None), ("green", 1)),
    desc="Riwayat nyala/mati (ONLINE vs OFFLINE) setiap mesin dalam rentang waktu terpilih.",
))
panels.append(ts_panel(
    "Deviasi Suhu (PV - SV °C)",
    [{"expr": f'max by (machine_id) (pt_machine_temp_diff{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} ΔT"}],
    14, 22, 10, 6,
    unit="celsius",
    draw_style="bars",
    fill_opacity=55,
    gradient_mode="none",
    desc="Selisih suhu aktual terhadap target (PV - SV). Ideal mendekati 0°C.",
))

# ------------------------------------------------------------------ Row 4: Daftar Mesin & Alert Konflik (y=28..40)
row("Daftar Mesin Produksi PT & Alert Konflik (Unik per MAC)", 28)
GRP_MAIN = "(mac, machine_id, model, ip)"
panels.append({
    "id": nid(),
    "type": "table",
    "title": "Status & Telemetri Mesin Produksi (Tersimpan Permanen per MAC)",
    "description": "Satu baris per MAC unik. Tidak ada duplikat atau baris sampah.",
    "datasource": DS,
    "gridPos": {"h": 7, "w": 24, "x": 0, "y": 29},
    "targets": targets_multi([
        {"expr": f'max by {GRP_MAIN} (pt_machine_online{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_MAIN} (pt_machine_cur_cycle{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_MAIN} (pt_machine_sum_cycle{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_MAIN} (pt_machine_temp_pv{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_MAIN} (pt_machine_temp_sv{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_MAIN} (pt_machine_alert_level{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
    ]),
    "transformations": [
        {"id": "merge", "options": {}},
        {
            "id": "organize",
            "options": {
                "excludeByName": {"Time": True, "mac": True},
                "indexByName": {
                    "machine_id": 0,
                    "Value #A": 1,
                    "model": 2,
                    "ip": 3,
                    "Value #B": 4,
                    "Value #C": 5,
                    "Value #D": 6,
                    "Value #E": 7,
                    "Value #F": 8,
                },
                "renameByName": {
                    "machine_id": "Mesin",
                    "Value #A": "Status",
                    "model": "Model",
                    "ip": "IP Address",
                    "Value #B": "Output Hari Ini",
                    "Value #C": "Total Output",
                    "Value #D": "Suhu PV",
                    "Value #E": "Target SV",
                    "Value #F": "Alert",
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
                    {"id": "custom.cellOptions", "value": {"type": "color-text"}},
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
                "matcher": {"id": "byName", "options": "Suhu PV"},
                "properties": [{"id": "unit", "value": "celsius"}, {"id": "decimals", "value": 1}],
            },
            {
                "matcher": {"id": "byName", "options": "Target SV"},
                "properties": [{"id": "unit", "value": "celsius"}, {"id": "decimals", "value": 0}],
            },
            {
                "matcher": {"id": "byName", "options": "Alert"},
                "properties": [
                    {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                    {"id": "mappings", "value": ALERT_LEVEL_MAP},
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

panels.append({
    "id": nid(),
    "type": "table",
    "title": "Daftar Alert Konflik & Duplikasi Perangkat",
    "description": "Otomatis terisi bila ada MAC + IOT_MODEL sama di 2 IP berbeda, 1 MAC berubah model, atau 2 MAC memakai IOT_MODEL/MCID sama.",
    "datasource": DS,
    "gridPos": {"h": 5, "w": 24, "x": 0, "y": 36},
    "targets": targets_multi([
        {
            "expr": "max by (alert_type, mac, iot_model, machine_id, detail) (pt_alert_severity)",
            "legend": "",
            "instant": True,
            "format": "table",
        },
        {
            "expr": "max by (alert_type, mac, iot_model, machine_id, detail) (pt_alert_occurrences)",
            "legend": "",
            "instant": True,
            "format": "table",
        },
    ]),
    "transformations": [
        {"id": "merge", "options": {}},
        {
            "id": "organize",
            "options": {
                "excludeByName": {"Time": True},
                "indexByName": {
                    "alert_type": 0,
                    "Value #A": 1,
                    "mac": 2,
                    "iot_model": 3,
                    "machine_id": 4,
                    "detail": 5,
                    "Value #B": 6,
                },
                "renameByName": {
                    "alert_type": "Tipe Alert",
                    "Value #A": "Severity",
                    "mac": "MAC",
                    "iot_model": "IOT Model",
                    "machine_id": "Mesin",
                    "detail": "Keterangan",
                    "Value #B": "Kejadian",
                },
            },
        },
    ],
    "fieldConfig": {
        "defaults": {
            "custom": {"align": "auto", "cellOptions": {"type": "auto"}, "inspect": False},
            "noValue": "Tidak ada konflik",
        },
        "overrides": [
            {
                "matcher": {"id": "byName", "options": "Severity"},
                "properties": [
                    {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                    {"id": "mappings", "value": SEVERITY_MAP},
                ],
            },
            {
                "matcher": {"id": "byName", "options": "Kejadian"},
                "properties": [{"id": "decimals", "value": 0}],
            },
        ],
    },
    "options": {"showHeader": True, "cellHeight": "sm"},
})

# ------------------------------------------------------------------ Row 5: Runtime & Detail Perangkat (y=41..48)
row("Runtime & Detail Perangkat", 41)
panels.append({
    "id": nid(),
    "type": "bargauge",
    "title": "Runtime Mesin (Power / Motor / Active Time)",
    "datasource": DS,
    "gridPos": {"h": 7, "w": 10, "x": 0, "y": 42},
    "targets": targets_multi([
        {"expr": f'max by (machine_id) (pt_machine_pow_time_sec{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} POW_TIME", "instant": True},
        {"expr": f'max by (machine_id) (pt_machine_moto_time_sec{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} MOTO_TIME", "instant": True},
        {"expr": f'max by (machine_id) (pt_machine_act_time_sec{{{BASE_SELECTOR}}})', "legend": "{{machine_id}} ACT_TIME", "instant": True},
    ]),
    "fieldConfig": {
        "defaults": {
            "unit": "s",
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

GRP_DETAIL = "(machine_id, mac, firmware)"
panels.append({
    "id": nid(),
    "type": "table",
    "title": "Detail Perangkat & Parameter Teaching (MAC, FW, Utilisasi, STI/TRI/DLY)",
    "datasource": DS,
    "gridPos": {"h": 7, "w": 14, "x": 10, "y": 42},
    "targets": targets_multi([
        {"expr": f'max by {GRP_DETAIL} (pt_machine_utilization_pct{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_DETAIL} (pt_machine_handling_time_sec{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_DETAIL} (pt_machine_teach_sti{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_DETAIL} (pt_machine_teach_tri{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
        {"expr": f'max by {GRP_DETAIL} (pt_machine_teach_dly{{{BASE_SELECTOR}}})', "legend": "", "instant": True, "format": "table"},
    ]),
    "transformations": [
        {"id": "merge", "options": {}},
        {
            "id": "organize",
            "options": {
                "excludeByName": {"Time": True},
                "indexByName": {
                    "machine_id": 0,
                    "mac": 1,
                    "firmware": 2,
                    "Value #A": 3,
                    "Value #B": 4,
                    "Value #C": 5,
                    "Value #D": 6,
                    "Value #E": 7,
                },
                "renameByName": {
                    "machine_id": "Mesin",
                    "mac": "MAC",
                    "firmware": "Firmware",
                    "Value #A": "Utilisasi (%)",
                    "Value #B": "Handling (s)",
                    "Value #C": "STI",
                    "Value #D": "TRI",
                    "Value #E": "DLY",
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

# ------------------------------------------------------------------ Row 6: Kesehatan Jembatan Collector (Collapsed, y=49)
collector_children = [
    stat_panel(
        "Source Broker PT",
        "max(pt_collector_source_connected) or vector(0)",
        0, 50, 4, 4,
        th=steps(("red", None), ("green", 1)),
        mappings=CONN_MAP,
    ),
    stat_panel(
        "Destination Home",
        "max(pt_collector_dest_connected) or vector(0)",
        4, 50, 4, 4,
        th=steps(("red", None), ("green", 1)),
        mappings=CONN_MAP,
    ),
    stat_panel(
        "Source msg/menit",
        "sum(rate(pt_collector_source_messages_total[2m]) * 60) or vector(0)",
        8, 50, 4, 4,
        dec=1,
        th=steps(("blue", None), ("green", 1)),
        graph_mode="area",
    ),
    stat_panel(
        "Messages Forwarded",
        "max(pt_collector_forwarded_messages_total) or vector(0)",
        12, 50, 4, 4,
        th=steps(("green", None)),
        graph_mode="area",
    ),
    stat_panel(
        "Pending Buffer",
        "max(pt_collector_pending_buffer_count) or vector(0)",
        16, 50, 4, 4,
        th=steps(("green", None), ("orange", 1), ("red", 100)),
    ),
    stat_panel(
        "Collector Uptime",
        "max(pt_collector_uptime_seconds) or vector(0)",
        20, 50, 4, 4,
        unit="s",
        th=steps(("purple", None)),
    ),
    ts_panel(
        "Source vs Forwarded Throughput (msg/menit)",
        [
            {"expr": "sum(rate(pt_collector_source_messages_total[2m])) * 60", "legend": "Source / menit"},
            {"expr": "sum(rate(pt_collector_forwarded_messages_total[2m])) * 60", "legend": "Forwarded / menit"},
        ],
        0, 54, 12, 7,
        mn=0,
        colors={"Source / menit": "blue", "Forwarded / menit": "green"},
    ),
    ts_panel(
        "Pending Buffer Queue & Flush Activity",
        [
            {"expr": "max(pt_collector_pending_buffer_count)", "legend": "Pending Queue (SQLite)"},
            {"expr": "sum(rate(pt_collector_buffer_enqueued_total[2m])) * 60", "legend": "Enqueued / menit"},
            {"expr": "sum(rate(pt_collector_buffer_flushed_total[2m])) * 60", "legend": "Flushed / menit"},
        ],
        12, 54, 12, 7,
        mn=0,
        colors={"Pending Queue (SQLite)": "orange", "Enqueued / menit": "red", "Flushed / menit": "green"},
    ),
]

panels.append({
    "id": nid(),
    "type": "row",
    "title": "Kesehatan Jembatan pt-mqtt-collector (PT 10.109.25.97 → Rumah)",
    "collapsed": True,
    "gridPos": {"h": 1, "w": 24, "x": 0, "y": 49},
    "panels": collector_children,
})

dash = {
    "id": None,
    "uid": "pt-mqtt-collector",
    "title": "PT Industrial IoT — Monitoring Mesin Produksi (Realtime)",
    "description": "Dashboard visual modern untuk monitoring mesin produksi PT berbasis MAC-unique SQLite registry, alert konflik/duplikat, gauge suhu/utilisasi, donut output/runtime, state timeline, dan dual-axis produksi.",
    "tags": ["pt", "mqtt", "collector", "machines", "heatpress", "industrial-iot"],
    "timezone": "Asia/Jakarta",
    "schemaVersion": 39,
    "version": 6,
    "editable": True,
    "graphTooltip": 1,
    "refresh": "10s",
    "time": {"from": "now-6h", "to": "now"},
    "timepicker": {"refresh_intervals": ["5s", "10s", "15s", "30s", "1m", "5m"]},
    "templating": {
        "list": [
            {
                "name": "machine",
                "label": "Mesin Produksi",
                "type": "query",
                "datasource": DS,
                "definition": f"label_values(pt_machine_online{{{VALID_MACHINE}}}, machine_id)",
                "query": {
                    "query": f"label_values(pt_machine_online{{{VALID_MACHINE}}}, machine_id)",
                    "refId": "StandardVariableQuery",
                },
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
print("written", out, len(panels), "top-level panels")
