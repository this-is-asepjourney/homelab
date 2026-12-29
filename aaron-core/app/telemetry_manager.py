import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from .config import settings
from .redis_store import redis_store

logger = logging.getLogger("aaron.telemetry")


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        if f != f:  # NaN check
            return default
        return f
    except (TypeError, ValueError):
        return default


class AaronTelemetryManager:
    """Prometheus + Node Exporter + cAdvisor + RAPL Power/PLN Telemetry Hub (v3.0)."""

    def __init__(self, db_manager=None) -> None:
        self.db = db_manager
        self._last_snapshot: Optional[Dict[str, Any]] = None

    def get_config(self) -> Dict[str, Any]:
        cfg = settings.read_storage_json(
            "config/prometheus_settings.json",
            {
                "prometheus_url": settings.prometheus_url,
                "pln_tariff_idr": settings.pln_tariff_idr,
                "power_base_watts": settings.power_base_watts,
                "pln_tariff_label": "R-1/TR 1300VA+ (Rp 1.444,70/kWh)",
            },
        )
        if "pln_tariff_idr" not in cfg:
            cfg["pln_tariff_idr"] = settings.pln_tariff_idr
        if "power_base_watts" not in cfg:
            cfg["power_base_watts"] = settings.power_base_watts
        if "prometheus_url" not in cfg or not cfg["prometheus_url"]:
            cfg["prometheus_url"] = settings.prometheus_url
        return cfg

    def update_config(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        cur = self.get_config()
        merged = dict(cur)
        if "pln_tariff_idr" in payload:
            merged["pln_tariff_idr"] = max(100.0, float(payload["pln_tariff_idr"]))
        if "power_base_watts" in payload:
            merged["power_base_watts"] = max(0.0, float(payload["power_base_watts"]))
        if "pln_tariff_label" in payload:
            merged["pln_tariff_label"] = str(payload["pln_tariff_label"]).strip()[:80]
        if "prometheus_url" in payload and str(payload["prometheus_url"]).strip():
            merged["prometheus_url"] = str(payload["prometheus_url"]).strip()
        settings.write_storage_json("config/prometheus_settings.json", merged)
        redis_store.cache_delete("telemetry:snapshot")
        if self.db is not None:
            self.db.record_event("action", "telemetry", "config_updated", f"Konfigurasi Telemetry/PLN diperbarui oleh {actor}", actor=actor)
        return merged

    async def _prom_query(self, client: httpx.AsyncClient, prom_url: str, expr: str) -> List[Dict[str, Any]]:
        try:
            resp = await client.get(f"{prom_url.rstrip('/')}/api/v1/query", params={"query": expr})
            if resp.status_code != 200:
                return []
            body = resp.json()
            if body.get("status") != "success":
                return []
            return body.get("data", {}).get("result", []) or []
        except Exception:
            return []

    def _first_val(self, rows: List[Dict[str, Any]], default: Optional[float] = None) -> Optional[float]:
        if not rows:
            return default
        val = rows[0].get("value")
        if isinstance(val, list) and len(val) >= 2:
            return _safe_float(val[1], default if default is not None else 0.0)
        return default

    def compute_pln_estimate(self, cpu_watts: float, base_watts: float, tariff_idr: float) -> Dict[str, Any]:
        est_total_watts = round(max(0.0, cpu_watts) + max(0.0, base_watts), 2)
        kwh_day = round((est_total_watts * 24.0) / 1000.0, 3)
        kwh_month = round(kwh_day * 30.0, 2)
        cost_day_idr = round(kwh_day * tariff_idr)
        cost_month_idr = round(kwh_month * tariff_idr)
        return {
            "cpu_package_watts": round(max(0.0, cpu_watts), 2),
            "base_system_watts": round(max(0.0, base_watts), 2),
            "estimated_total_watts": est_total_watts,
            "kwh_per_day": kwh_day,
            "kwh_per_month": kwh_month,
            "cost_per_day_idr": cost_day_idr,
            "cost_per_month_idr": cost_month_idr,
            "tariff_idr_per_kwh": tariff_idr,
        }

    async def collect(self, force: bool = False) -> Dict[str, Any]:
        if not force:
            cached = redis_store.cache_get_json("telemetry:snapshot")
            if cached is not None:
                return cached

        cfg = self.get_config()
        prom_url = str(cfg.get("prometheus_url") or settings.prometheus_url)
        tariff_idr = _safe_float(cfg.get("pln_tariff_idr"), settings.pln_tariff_idr)
        base_watts = _safe_float(cfg.get("power_base_watts"), settings.power_base_watts)
        now_iso = datetime.now(timezone.utc).isoformat()

        queries = {
            "cpu_pct": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[2m])) * 100)',
            "mem_total": "node_memory_MemTotal_bytes",
            "mem_avail": "node_memory_MemAvailable_bytes",
            "disk_total": 'node_filesystem_size_bytes{mountpoint="/",fstype!="tmpfs"}',
            "disk_avail": 'node_filesystem_avail_bytes{mountpoint="/",fstype!="tmpfs"}',
            "load_1m": "node_load1",
            "load_5m": "node_load5",
            "load_15m": "node_load15",
            "uptime_sec": "node_time_seconds - node_boot_time_seconds",
            "net_rx_kbps": 'sum(rate(node_network_receive_bytes_total{device!="lo"}[2m])) / 1024',
            "net_tx_kbps": 'sum(rate(node_network_transmit_bytes_total{device!="lo"}[2m])) / 1024',
            "rapl_domains": "rapl_power_watts",
            "cadvisor_mem": 'container_memory_working_set_bytes{name!=""}',
            "cadvisor_limit": 'container_spec_memory_limit_bytes{name!=""}',
            "cadvisor_cpu": 'rate(container_cpu_usage_seconds_total{name!=""}[2m]) * 100',
        }

        results: Dict[str, List[Dict[str, Any]]] = {}
        prom_online = False
        err_msg = ""
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                h_resp = await client.get(f"{prom_url.rstrip('/')}/-/healthy")
                prom_online = h_resp.status_code == 200
                if prom_online:
                    keys = list(queries.keys())
                    coros = [self._prom_query(client, prom_url, queries[k]) for k in keys]
                    res_list = await asyncio.gather(*coros)
                    results = dict(zip(keys, res_list))
        except Exception as exc:
            err_msg = str(exc)
            prom_online = False

        if not prom_online:
            snap = {
                "status": "offline",
                "prometheus_url": prom_url,
                "error": err_msg or "Prometheus unreachable",
                "checked_at": now_iso,
                "host": {},
                "power": {**self.compute_pln_estimate(0.0, base_watts, tariff_idr), "domains": [], "sensor_online": False},
                "containers": [],
                "flat_metrics": {},
            }
            redis_store.cache_set_json("telemetry:snapshot", snap, ttl_sec=10)
            self._last_snapshot = snap
            return snap

        cpu_pct = round(_safe_float(self._first_val(results.get("cpu_pct", []), 0.0)), 1)
        mem_total = _safe_float(self._first_val(results.get("mem_total", []), 0.0))
        mem_avail = _safe_float(self._first_val(results.get("mem_avail", []), 0.0))
        mem_used = max(0.0, mem_total - mem_avail)
        mem_pct = round((mem_used / mem_total * 100.0), 1) if mem_total > 0 else 0.0

        disk_total = _safe_float(self._first_val(results.get("disk_total", []), 0.0))
        disk_avail = _safe_float(self._first_val(results.get("disk_avail", []), 0.0))
        disk_used = max(0.0, disk_total - disk_avail)
        disk_pct = round((disk_used / disk_total * 100.0), 1) if disk_total > 0 else 0.0

        load_1m = round(_safe_float(self._first_val(results.get("load_1m", []), 0.0)), 2)
        load_5m = round(_safe_float(self._first_val(results.get("load_5m", []), 0.0)), 2)
        load_15m = round(_safe_float(self._first_val(results.get("load_15m", []), 0.0)), 2)
        uptime_sec = int(_safe_float(self._first_val(results.get("uptime_sec", []), 0.0)))
        net_rx_kbps = round(_safe_float(self._first_val(results.get("net_rx_kbps", []), 0.0)), 1)
        net_tx_kbps = round(_safe_float(self._first_val(results.get("net_tx_kbps", []), 0.0)), 1)

        # RAPL domains
        domains = []
        pkg_watts = 0.0
        for row in results.get("rapl_domains", []):
            dom = str((row.get("metric") or {}).get("domain") or "unknown")
            w = round(_safe_float((row.get("value") or [0, 0])[1]), 2)
            domains.append({"domain": dom, "watts": w})
            if dom.startswith("package"):
                pkg_watts += w
        if pkg_watts == 0.0 and domains:
            pkg_watts = sum(d["watts"] for d in domains)
        power_info = {
            **self.compute_pln_estimate(pkg_watts, base_watts, tariff_idr),
            "domains": domains,
            "sensor_online": len(domains) > 0,
            "tariff_label": cfg.get("pln_tariff_label", "PLN R-1"),
        }

        # cAdvisor top containers
        mem_map: Dict[str, float] = {}
        lim_map: Dict[str, float] = {}
        cpu_map: Dict[str, float] = {}
        for row in results.get("cadvisor_mem", []):
            name = str((row.get("metric") or {}).get("name") or "").lstrip("/")
            if name:
                mem_map[name] = _safe_float((row.get("value") or [0, 0])[1])
        for row in results.get("cadvisor_limit", []):
            name = str((row.get("metric") or {}).get("name") or "").lstrip("/")
            if name:
                lim_map[name] = _safe_float((row.get("value") or [0, 0])[1])
        for row in results.get("cadvisor_cpu", []):
            name = str((row.get("metric") or {}).get("name") or "").lstrip("/")
            if name:
                cpu_map[name] = round(_safe_float((row.get("value") or [0, 0])[1]), 2)

        containers = []
        for name, mem_b in mem_map.items():
            lim_b = lim_map.get(name, 0.0)
            # Ignore unrealistic huge limits (> 64 GB) from containers without mem_limit
            has_limit = 0 < lim_b < (64 * 1024**3)
            mem_pct_c = round((mem_b / lim_b * 100.0), 1) if has_limit else None
            containers.append({
                "name": name,
                "memory_bytes": int(mem_b),
                "memory_mb": round(mem_b / (1024 * 1024), 1),
                "limit_mb": round(lim_b / (1024 * 1024), 1) if has_limit else None,
                "memory_pct": mem_pct_c,
                "cpu_pct": cpu_map.get(name, 0.0),
            })
        containers.sort(key=lambda c: c["memory_bytes"], reverse=True)

        host_info = {
            "cpu_pct": cpu_pct,
            "memory_pct": mem_pct,
            "memory_used_mb": round(mem_used / (1024 * 1024), 1),
            "memory_total_mb": round(mem_total / (1024 * 1024), 1),
            "disk_pct": disk_pct,
            "disk_used_gb": round(disk_used / (1024**3), 2),
            "disk_total_gb": round(disk_total / (1024**3), 2),
            "load_1m": load_1m,
            "load_5m": load_5m,
            "load_15m": load_15m,
            "uptime_sec": uptime_sec,
            "net_rx_kbps": net_rx_kbps,
            "net_tx_kbps": net_tx_kbps,
        }
        flat_metrics = {
            "cpu_pct": cpu_pct,
            "memory_pct": mem_pct,
            "disk_pct": disk_pct,
            "load_1m": load_1m,
            "power_watts": power_info["estimated_total_watts"],
            "cpu_watts": power_info["cpu_package_watts"],
            "pln_daily_idr": power_info["cost_per_day_idr"],
            "net_rx_kbps": net_rx_kbps,
            "net_tx_kbps": net_tx_kbps,
        }
        snap = {
            "status": "online",
            "prometheus_url": prom_url,
            "checked_at": now_iso,
            "host": host_info,
            "power": power_info,
            "containers": containers[:25],
            "flat_metrics": flat_metrics,
        }
        redis_store.cache_set_json("telemetry:snapshot", snap, ttl_sec=settings.prometheus_cache_ttl_sec)
        self._last_snapshot = snap
        return snap

    @property
    def last_snapshot(self) -> Optional[Dict[str, Any]]:
        return self._last_snapshot
