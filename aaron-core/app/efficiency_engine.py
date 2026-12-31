import asyncio
import gc
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from .config import settings
from .redis_store import redis_store

logger = logging.getLogger("aaron.efficiency")

PROTECTED_CONTAINERS = {
    "aaron-core",
    "postgres",
    "mysql",
    "redis",
    "minio",
    "mosquitto",
    "homelab_router",
    "homelab_dns",
    "cloudflared",
}

DEFAULT_EFFICIENCY_CONFIG: Dict[str, Any] = {
    "mode": "auto",  # auto | eco | balanced | turbo
    "autopilot_enabled": True,
    "auto_heal_unhealthy": True,
    "auto_prune_images_mb": 300,
    "auto_vacuum_dead_tuples": 1000,
    "mqtt_dedup_window_sec": 0.0,
    "eco_ram_threshold_pct": 82.0,
    "eco_cpu_threshold_pct": 75.0,
    "optional_containers": ["cadvisor", "dozzle", "uptime-kuma"],
    "digest_min_score": 70,
}


def read_cgroup_mem_limit_mb(default_mb: int = 256) -> int:
    """Read container cgroup memory limit in MB (supports cgroups v2 & v1)."""
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        path = Path(p)
        if path.exists():
            try:
                raw = path.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    val = int(raw)
                    if 32 * 1024 * 1024 <= val < 64 * 1024**3:
                        return round(val / (1024 * 1024))
            except Exception:
                pass
    return default_mb


def read_process_rss_mb() -> float:
    """Zero-dependency RSS memory reader for Aaron Core itself (Linux /proc + fallback)."""
    proc_status = Path("/proc/self/status")
    if proc_status.exists():
        try:
            for line in proc_status.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(int(parts[1]) / 1024.0, 1)
        except Exception:
            pass
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux reports KB
        return round(usage / (1024.0 * 1024.0) if sys.platform == "darwin" else usage / 1024.0, 1)
    except Exception:
        return 0.0


class AaronEfficiencyEngine:
    """Aaron Core v3.5 — Lightweight Server Efficiency Brain, Flow Auditor & Autopilot Optimizer."""

    def __init__(
        self,
        db_manager,
        docker_manager,
        mqtt_hub,
        service_manager,
        telemetry_manager,
        rule_engine,
        notifier,
        realtime_hub,
    ) -> None:
        self.db = db_manager
        self.docker = docker_manager
        self.mqtt = mqtt_hub
        self.services = service_manager
        self.telemetry = telemetry_manager
        self.rules = rule_engine
        self.notifier = notifier
        self.realtime = realtime_hub
        self._started_at: float = time.monotonic()
        self._last_report: Optional[Dict[str, Any]] = None
        self._last_autopilot_at: Optional[str] = None
        self._deploy_guard_active: bool = False
        self._deploy_guard_paused: List[str] = []
        self._apply_mqtt_dedup_from_config()

    def get_config(self) -> Dict[str, Any]:
        saved = settings.read_storage_json("config/efficiency_settings.json", {})
        cfg = {**DEFAULT_EFFICIENCY_CONFIG, **(saved if isinstance(saved, dict) else {})}
        if not saved and settings.efficiency_mode in ("auto", "eco", "balanced", "turbo"):
            cfg["mode"] = settings.efficiency_mode
        if not saved and settings.mqtt_dedup_window_sec > 0:
            cfg["mqtt_dedup_window_sec"] = settings.mqtt_dedup_window_sec
        # Never allow protected containers inside optional_containers
        opts = [str(c).strip() for c in (cfg.get("optional_containers") or []) if str(c).strip() and str(c).strip() not in PROTECTED_CONTAINERS]
        cfg["optional_containers"] = opts
        return cfg

    def _apply_mqtt_dedup_from_config(self) -> None:
        try:
            cfg = self.get_config()
            if hasattr(self.mqtt, "set_dedup_window"):
                self.mqtt.set_dedup_window(float(cfg.get("mqtt_dedup_window_sec", 0.0)))
        except Exception:
            pass

    def update_config(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        cur = self.get_config()
        merged = dict(cur)
        if "mode" in payload and str(payload["mode"]).lower() in ("auto", "eco", "balanced", "turbo"):
            merged["mode"] = str(payload["mode"]).lower()
        for bkey in ("autopilot_enabled", "auto_heal_unhealthy"):
            if bkey in payload:
                merged[bkey] = bool(payload[bkey])
        if "auto_prune_images_mb" in payload:
            merged["auto_prune_images_mb"] = max(50, int(payload["auto_prune_images_mb"]))
        if "auto_vacuum_dead_tuples" in payload:
            merged["auto_vacuum_dead_tuples"] = max(100, int(payload["auto_vacuum_dead_tuples"]))
        if "mqtt_dedup_window_sec" in payload:
            merged["mqtt_dedup_window_sec"] = max(0.0, min(300.0, float(payload["mqtt_dedup_window_sec"])))
        if "eco_ram_threshold_pct" in payload:
            merged["eco_ram_threshold_pct"] = max(50.0, min(98.0, float(payload["eco_ram_threshold_pct"])))
        if "eco_cpu_threshold_pct" in payload:
            merged["eco_cpu_threshold_pct"] = max(40.0, min(98.0, float(payload["eco_cpu_threshold_pct"])))
        if "digest_min_score" in payload:
            merged["digest_min_score"] = max(20, min(95, int(payload["digest_min_score"])))
        if "optional_containers" in payload and isinstance(payload["optional_containers"], list):
            merged["optional_containers"] = [
                str(c).strip() for c in payload["optional_containers"]
                if str(c).strip() and str(c).strip() not in PROTECTED_CONTAINERS
            ]

        settings.write_storage_json("config/efficiency_settings.json", merged)
        self._apply_mqtt_dedup_from_config()
        redis_store.cache_delete("efficiency:report")
        self.db.record_event(
            "action",
            "efficiency-engine",
            "config_updated",
            f"Mode efisiensi diatur ke '{merged['mode']}' (autopilot={merged['autopilot_enabled']}, dedup={merged['mqtt_dedup_window_sec']}s)",
            actor=actor,
        )
        return merged

    # ------------------------------------------------------------------
    # Adaptive Self-Throttling (Aaron stays lightweight!)
    # ------------------------------------------------------------------
    def resolve_effective_mode(self, host_metrics: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        cfg = self.get_config()
        configured = cfg["mode"]
        sse_clients = int(self.realtime.client_count)
        host = host_metrics if host_metrics is not None else ((self.telemetry.last_snapshot or {}).get("host") or {})
        cpu = float(host.get("cpu_pct") or 0.0)
        ram = float(host.get("memory_pct") or 0.0)
        ram_th = float(cfg.get("eco_ram_threshold_pct", 82.0))
        cpu_th = float(cfg.get("eco_cpu_threshold_pct", 75.0))

        reason = "manual"
        if configured == "auto":
            if ram >= ram_th or cpu >= cpu_th:
                eff = "eco"
                reason = f"host_pressure (CPU {cpu:.0f}%, RAM {ram:.0f}%)"
            elif sse_clients == 0:
                eff = "eco"
                reason = "idle_no_ui_clients"
            else:
                eff = "balanced"
                reason = f"active_ui ({sse_clients} client)"
        else:
            eff = configured
            reason = f"manual_{configured}"

        intervals = {
            "eco": {"health_sec": 180, "telemetry_sec": 90},
            "balanced": {"health_sec": 60, "telemetry_sec": 30},
            "turbo": {"health_sec": 20, "telemetry_sec": 12},
        }[eff]

        return {
            "configured_mode": configured,
            "effective_mode": eff,
            "reason": reason,
            "sse_clients": sse_clients,
            "intervals": intervals,
        }

    def self_footprint(self) -> Dict[str, Any]:
        mode_info = self.resolve_effective_mode()
        rss_mb = read_process_rss_mb()
        mem_lim = read_cgroup_mem_limit_mb(256)
        mqtt_flow = self.mqtt.flow_efficiency_stats() if hasattr(self.mqtt, "flow_efficiency_stats") else {}
        sh_status = self.rules.self_heal_status() if hasattr(self.rules, "self_heal_status") else {}
        return {
            "rss_mb": rss_mb,
            "mem_limit_mb": mem_lim,
            "mem_pct_of_limit": round((rss_mb / float(mem_lim)) * 100.0, 1) if rss_mb > 0 and mem_lim > 0 else 0.0,
            "uptime_sec": int(time.monotonic() - self._started_at),
            "db_backend": self.db.backend,
            "db_pool_active": bool(getattr(self.db, "_pg_pool", None) is not None),
            "redis_backend": redis_store.status()["backend"],
            "mqtt_buffer_pending": mqtt_flow.get("buffer_pending", 0),
            "mqtt_dedup_saved": mqtt_flow.get("dedup_suppressed", 0),
            "mqtt_batches_flushed": mqtt_flow.get("batches_flushed", 0),
            "anti_loop_guard": {
                "probe_concurrency": settings.probe_concurrency,
                "docker_event_cooldown_sec": settings.docker_event_min_interval_sec,
                **sh_status,
            },
            **mode_info,
        }

    # ------------------------------------------------------------------
    # Node-RED Live Flow Inspection (Read-only, 2s timeout, optional)
    # ------------------------------------------------------------------
    async def _audit_nodered_flows(self) -> Dict[str, Any]:
        url = f"{settings.nodered_url.rstrip('/')}/flows"
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return {"available": False, "status_code": resp.status_code}
                nodes = resp.json()
                if not isinstance(nodes, list):
                    return {"available": False}
        except Exception:
            return {"available": False}

        fast_loops = []
        mqtt_in_topics: List[str] = []
        for n in nodes:
            ntype = n.get("type")
            if ntype == "inject" and n.get("repeat"):
                try:
                    rep = float(n["repeat"])
                    if 0 < rep <= 10.0:
                        fast_loops.append({"name": n.get("name") or n.get("id"), "repeat_sec": rep})
                except (TypeError, ValueError):
                    pass
            elif ntype == "mqtt in" and n.get("topic"):
                mqtt_in_topics.append(str(n["topic"]))

        dup_topics = sorted({t for t in mqtt_in_topics if mqtt_in_topics.count(t) > 1})
        return {
            "available": True,
            "node_count": len(nodes),
            "fast_inject_loops": fast_loops,
            "duplicate_mqtt_subscriptions": dup_topics,
        }

    # ------------------------------------------------------------------
    # Full-Server & Cross-Stack Flow Efficiency Audit
    # ------------------------------------------------------------------
    async def analyze(self, force: bool = False) -> Dict[str, Any]:
        if not force:
            cached = redis_store.cache_get_json("efficiency:report")
            if cached is not None:
                return cached

        tel, dk_df, dk_health, nr_audit, db_eff = await asyncio.gather(
            self.telemetry.collect(force=False),
            self.docker.system_df(),
            self.docker.inspect_container_health_details(),
            self._audit_nodered_flows(),
            asyncio.to_thread(self.db.inspect_db_efficiency),
        )

        host = tel.get("host") or {}
        cadvisor_containers = tel.get("containers") or []
        mqtt_flow = self.mqtt.flow_efficiency_stats() if hasattr(self.mqtt, "flow_efficiency_stats") else {}
        services = self.services.list_services()
        footprint = self.self_footprint()
        cfg = self.get_config()

        findings: List[Dict[str, Any]] = []
        score = 100

        def add_finding(
            fid: str,
            category: str,
            severity: str,
            penalty: int,
            title: str,
            detail: str,
            recommendation: str,
            action_key: Optional[str] = None,
        ) -> None:
            nonlocal score
            score = max(0, score - penalty)
            findings.append({
                "id": fid,
                "category": category,
                "severity": severity,  # critical | warn | info
                "title": title,
                "detail": detail,
                "recommendation": recommendation,
                "action_key": action_key,
                "auto_fixable": bool(action_key),
            })

        # 1. Host RAM / CPU / Disk Pressure
        ram_pct = float(host.get("memory_pct") or 0.0)
        cpu_pct = float(host.get("cpu_pct") or 0.0)
        disk_pct = float(host.get("disk_pct") or 0.0)
        if ram_pct >= 88.0:
            add_finding(
                "host_ram_critical", "host", "critical", 20,
                f"Tekanan RAM Host Tinggi ({ram_pct:.1f}%)",
                f"RAM terpakai {host.get('memory_used_mb', 0)} MB dari {host.get('memory_total_mb', 0)} MB. Risiko OOMKill meningkat.",
                "Aktifkan Server Relief Mode untuk menghentikan sementara container opsional (cadvisor/dozzle/uptime-kuma) & beralih ke ECO Mode.",
                action_key="suspend_optional_services",
            )
        elif ram_pct >= 78.0:
            add_finding(
                "host_ram_warn", "host", "warn", 8,
                f"Penggunaan RAM Host Mulai Tinggi ({ram_pct:.1f}%)",
                f"RAM terpakai {host.get('memory_used_mb', 0)} MB / {host.get('memory_total_mb', 0)} MB.",
                "Pastikan Aaron berada di mode AUTO/ECO dan pantau container dengan RAM > 80% limit.",
                action_key="set_eco_mode",
            )
        if cpu_pct >= 80.0:
            add_finding(
                "host_cpu_high", "host", "warn", 10,
                f"Beban CPU Host Tinggi ({cpu_pct:.1f}%)",
                f"Load average: {host.get('load_1m', 0)} / {host.get('load_5m', 0)} / {host.get('load_15m', 0)}.",
                "Kurangi interval polling Node-RED/Telegraf dan aktifkan ECO mode di Aaron Core.",
                action_key="set_eco_mode",
            )
        if disk_pct >= 85.0:
            add_finding(
                "host_disk_high", "host", "critical", 15,
                f"Disk Root Hampir Penuh ({disk_pct:.1f}%)",
                f"Terpakai {host.get('disk_used_gb', 0)} GB dari {host.get('disk_total_gb', 0)} GB.",
                "Jalankan Docker Image/Build Cache Prune & compaksi log MQTT untuk membebaskan ruang disk.",
                action_key="docker_prune_images",
            )

        # 2. Container OOM-Risk, Crash-Loops & Unhealthy
        oom_risk = [c for c in cadvisor_containers if c.get("memory_pct") is not None and float(c["memory_pct"]) >= 82.0]
        if oom_risk:
            names = ", ".join(f"{c['name']} ({c['memory_pct']}%)" for c in oom_risk[:5])
            add_finding(
                "container_oom_risk", "docker", "warn", min(15, 5 * len(oom_risk)),
                f"{len(oom_risk)} Container Mendekati Batas RAM (mem_limit)",
                f"Container mendekati OOM limit: {names}.",
                "Pertimbangkan menaikkan mem_limit atau restart container yang mengalami memory leak.",
                action_key="heal_unhealthy_containers",
            )

        if dk_health.get("available"):
            unhealthy = dk_health.get("unhealthy") or []
            crash_loop = dk_health.get("crash_looping") or []
            oom_killed = dk_health.get("oom_killed") or []
            exited = dk_health.get("exited") or []
            if unhealthy:
                names = ", ".join(c["name"] for c in unhealthy[:6])
                add_finding(
                    "containers_unhealthy", "docker", "critical", min(20, 8 * len(unhealthy)),
                    f"{len(unhealthy)} Container Unhealthy / Restarting",
                    f"Container bermasalah: {names}.",
                    "Jalankan Auto-Heal untuk me-restart container unhealthy secara aman (anti-loop guard aktif).",
                    action_key="heal_unhealthy_containers",
                )
            if crash_loop:
                names = ", ".join(f"{c['name']} ({c['restart_count']}x)" for c in crash_loop[:5])
                add_finding(
                    "containers_crash_loop", "docker", "warn", 10,
                    f"{len(crash_loop)} Container Terdeteksi Sering Restart",
                    f"Restart berulang boros CPU & I/O: {names}.",
                    "Periksa Live Logs container tersebut di tab Docker untuk mengatasi root-cause crash.",
                )
            if oom_killed:
                names = ", ".join(c["name"] for c in oom_killed[:5])
                add_finding(
                    "containers_oom_killed", "docker", "critical", 12,
                    f"{len(oom_killed)} Container Pernah Terkena OOMKilled",
                    f"Kernel pernah memutus container karena kehabisan RAM: {names}.",
                    "Naikkan mem_limit di docker-compose.yml atau kurangi beban heap/cache aplikasi tersebut.",
                )
            if len(exited) >= 2:
                add_finding(
                    "containers_exited_junk", "docker", "info", 3,
                    f"{len(exited)} Container Stopped/Exited Menumpuk",
                    "Container tidak aktif tetap memakan ruang writable layer disk.",
                    "Bersihkan container exited yang tidak terpakai (volume data tetap aman).",
                    action_key="docker_prune_containers",
                )

        # 3. Docker Disk Waste (/system/df)
        if dk_df.get("available"):
            img_mb = round(dk_df.get("images_reclaimable_bytes", 0) / (1024 * 1024), 1)
            cache_mb = round(dk_df.get("build_cache_reclaimable_bytes", 0) / (1024 * 1024), 1)
            if img_mb >= 150:
                add_finding(
                    "docker_dangling_images", "storage", "warn" if img_mb >= 400 else "info", 6 if img_mb >= 400 else 3,
                    f"Image Docker Tidak Terpakai: {img_mb} MB",
                    f"Terdapat {dk_df.get('images_unused', 0)} image unused/dangling yang bisa direclaim.",
                    "Jalankan Prune Dangling Images (1-klik aman, tidak menyentuh container aktif/volume).",
                    action_key="docker_prune_images",
                )
            if cache_mb >= 300:
                add_finding(
                    "docker_build_cache", "storage", "info", 4,
                    f"Build Cache Docker Besar: {cache_mb} MB",
                    f"{dk_df.get('build_cache_count', 0)} entri build cache dapat dibersihkan.",
                    "Bersihkan build cache lama untuk menjaga disk root tetap lega.",
                    action_key="docker_prune_build_cache",
                )

        # 4. MQTT Flow Efficiency (Noisy / Redundant Topics & Log Bloat)
        noisy_topics = mqtt_flow.get("noisy_topics") or []
        if noisy_topics:
            top_txt = ", ".join(f"{t['topic']} ({t['per_min']}/m, dup {t['dup_pct']}%)" for t in noisy_topics[:4])
            add_finding(
                "mqtt_noisy_flow", "flow", "warn", 8,
                f"{len(noisy_topics)} Flow MQTT Berisik / Duplikat Terdeteksi",
                f"Topik dengan frekuensi atau payload identik tinggi: {top_txt}.",
                "Aktifkan MQTT Noise Deduplication (mis. 5-15 detik) di Autopilot agar DB tidak dibanjiri payload identik.",
                action_key="enable_mqtt_dedup",
            )
        mqtt_rows = int(db_eff.get("mqtt_logs_count") or 0)
        if mqtt_rows >= 50000:
            add_finding(
                "mqtt_table_large", "database", "warn", 7,
                f"Tabel Log MQTT Besar ({mqtt_rows:,} baris)",
                "Query riwayat MQTT & ukuran backup PostgreSQL akan melambat jika log lama menumpuk.",
                "Jalankan Compact/Prune Log MQTT (>14-30 hari) + VACUUM ANALYZE.",
                action_key="mqtt_compact_logs",
            )

        # 5. Database Efficiency (Connections, Dead Tuples, Audit Events)
        pg_conns = int(db_eff.get("pg_connections") or 0)
        pg_max = max(1, int(db_eff.get("pg_max_connections") or 60))
        conn_pct = round(pg_conns / pg_max * 100.0, 1)
        if db_eff.get("backend") == "postgresql" and conn_pct >= 70.0:
            add_finding(
                "pg_connections_high", "database", "warn", 10,
                f"Koneksi PostgreSQL Tinggi ({pg_conns}/{pg_max} — {conn_pct}%)",
                "Koneksi mendekati max_connections=60 berisiko menolak request aplikasi.",
                "Pastikan semua aplikasi memakai connection pooling & tutup koneksi idle.",
            )
        dead_tup = int(db_eff.get("pg_dead_tuples") or 0)
        if dead_tup >= int(cfg.get("auto_vacuum_dead_tuples", 1000)):
            add_finding(
                "pg_dead_tuples", "database", "info", 5,
                f"PostgreSQL Memiliki {dead_tup:,} Dead Tuples",
                "Dead tuples menyebabkan bloat tabel dan memperlambat query planner.",
                "Jalankan VACUUM ANALYZE otomatis untuk memulihkan efisiensi indeks & ruang tabel.",
                action_key="db_vacuum_analyze",
            )

        # 6. Service & Routing Flow Efficiency
        offline_svcs = [s for s in services if s.get("status") == "offline"]
        slow_svcs = [s for s in services if s.get("latency_ms") is not None and float(s["latency_ms"]) >= 500.0]
        if len(offline_svcs) >= 3:
            names = ", ".join(s["slug"] for s in offline_svcs[:6])
            add_finding(
                "services_offline_routes", "flow", "warn", 6,
                f"{len(offline_svcs)} Layanan Terdaftar Sedang Offline",
                f"Layanan offline (masih rutin di-probe): {names}.",
                "Matikan/hapus layanan tak terpakai di tab Web Apps agar probing & routing lebih bersih.",
            )
        if slow_svcs:
            names = ", ".join(f"{s['slug']} ({s['latency_ms']}ms)" for s in slow_svcs[:4])
            add_finding(
                "services_high_latency", "flow", "info", 4,
                f"{len(slow_svcs)} Layanan Memiliki Latency Tinggi (>500ms)",
                f"Layanan lambat: {names}.",
                "Cek bottleneck database/CPU pada layanan tersebut atau manfaatkan Redis cache.",
            )

        # 7. Node-RED Fast Polling Flow Audit
        if nr_audit.get("available"):
            fast_loops = nr_audit.get("fast_inject_loops") or []
            if fast_loops:
                txt = ", ".join(f"{x['name']} (tiap {x['repeat_sec']}s)" for x in fast_loops[:4])
                add_finding(
                    "nodered_fast_polling", "flow", "info", 5,
                    f"Node-RED Memiliki {len(fast_loops)} Polling Loop Cepat (<=10s)",
                    f"Flow berulang cepat terdeteksi: {txt}.",
                    "Arahkan dashboard Node-RED ke endpoint bersama GET /api/relay/server-pulse milik Aaron agar tidak mem-poll Prometheus/RAPL secara duplikat.",
                )

        # 8. Redis Cache Fallback Notice
        if not redis_store.connected:
            add_finding(
                "redis_cache_fallback", "cache", "info", 3,
                "Aaron Menggunakan In-Memory Cache (Redis Belum Terhubung)",
                "JTI revokasi & cache telemetri akan reset jika container Aaron restart.",
                "Pastikan container `redis` sehat di network `homelab`.",
            )

        grade = "OPTIMAL" if score >= 88 else "GOOD" if score >= 72 else "NEEDS_TUNING" if score >= 50 else "CRITICAL"
        report = {
            "ok": True,
            "score": score,
            "grade": grade,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "last_autopilot_at": self._last_autopilot_at,
            "config": cfg,
            "footprint": footprint,
            "findings_count": len(findings),
            "findings": findings,
            "docker_df": dk_df,
            "docker_health": {
                "available": dk_health.get("available", False),
                "unhealthy_count": len(dk_health.get("unhealthy") or []),
                "crash_loop_count": len(dk_health.get("crash_looping") or []),
                "oom_killed_count": len(dk_health.get("oom_killed") or []),
                "exited_count": len(dk_health.get("exited") or []),
                "oom_risk_containers": oom_risk[:10],
            },
            "db_efficiency": db_eff,
            "mqtt_flow": mqtt_flow,
            "nodered_audit": nr_audit,
            "shared_relay_endpoint": "/api/relay/server-pulse",
        }
        redis_store.cache_set_json("efficiency:report", report, ttl_sec=20)
        self._last_report = report
        return report

    # ------------------------------------------------------------------
    # 1-Click Safe Optimization Actions
    # ------------------------------------------------------------------
    async def run_action(self, action: str, actor: str = "system", params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        params = params or {}
        if action == "docker_prune_images":
            res = await self.docker.prune_safe("images", actor=actor)
        elif action == "docker_prune_containers":
            res = await self.docker.prune_safe("containers", actor=actor)
        elif action == "docker_prune_build_cache":
            res = await self.docker.prune_safe("build_cache", actor=actor)
        elif action == "db_vacuum_analyze":
            res = await asyncio.to_thread(self.db.vacuum_analyze, actor)
        elif action == "mqtt_compact_logs":
            days = max(1, int(params.get("days", min(14, settings.mqtt_retention_days))))
            pruned = await asyncio.to_thread(self.db.prune_old_mqtt_logs, days)
            res = {"ok": True, "action": action, **pruned}
        elif action == "enable_mqtt_dedup":
            sec = float(params.get("seconds", 10.0))
            updated = self.update_config({"mqtt_dedup_window_sec": sec}, actor=actor)
            res = {"ok": True, "action": action, "mqtt_dedup_window_sec": updated["mqtt_dedup_window_sec"]}
        elif action == "redis_clear_cache":
            cleared = redis_store.clear_aaron_cache()
            self.db.record_event("action", "efficiency-engine", "cache_cleared", f"Aaron cache dibersihkan ({cleared} key)", actor=actor)
            res = {"ok": True, "action": action, "cleared_keys": cleared}
        elif action == "set_eco_mode":
            updated = self.update_config({"mode": "eco"}, actor=actor)
            res = {"ok": True, "action": action, "mode": updated["mode"]}
        elif action == "set_auto_mode":
            updated = self.update_config({"mode": "auto"}, actor=actor)
            res = {"ok": True, "action": action, "mode": updated["mode"]}
        elif action == "heal_unhealthy_containers":
            # Protect i3-7100 from restart storms when host is already overloaded
            host = (self.telemetry.last_snapshot or {}).get("host") or {}
            if float(host.get("cpu_pct") or 0.0) >= 85.0 or float(host.get("memory_pct") or 0.0) >= 90.0:
                res = {"ok": True, "action": action, "restarted": [], "skipped": ["host_overloaded_circuit_guard"]}
                redis_store.cache_delete("efficiency:report")
                return res
            health = await self.docker.inspect_container_health_details()
            restarted: List[str] = []
            skipped: List[str] = []
            for c in (health.get("unhealthy") or []):
                cname = c["name"]
                if cname in ("aaron-core",) or not self.rules._can_self_heal(cname, min_cooldown_sec=300.0):
                    skipped.append(cname)
                    continue
                try:
                    await self.docker.container_action(cname, "restart")
                    restarted.append(cname)
                except Exception:
                    skipped.append(cname)
            self.db.record_event("action", "efficiency-engine", "heal_unhealthy", f"Auto-Heal selesai: restarted={restarted}, skipped={skipped}", actor=actor)
            res = {"ok": True, "action": action, "restarted": restarted, "skipped": skipped}
        elif action == "suspend_optional_services":
            cfg = self.get_config()
            stopped: List[str] = []
            errors: Dict[str, str] = {}
            for cname in cfg.get("optional_containers", []):
                if cname in PROTECTED_CONTAINERS:
                    continue
                try:
                    await self.docker.container_action(cname, "stop")
                    stopped.append(cname)
                except Exception as exc:
                    errors[cname] = str(exc)
            self.db.record_event("action", "efficiency-engine", "relief_mode_on", f"Server Relief Mode: menghentikan container opsional {stopped}", actor=actor)
            res = {"ok": True, "action": action, "stopped": stopped, "errors": errors}
        elif action == "resume_optional_services":
            cfg = self.get_config()
            started: List[str] = []
            errors: Dict[str, str] = {}
            for cname in cfg.get("optional_containers", []):
                try:
                    await self.docker.container_action(cname, "start")
                    started.append(cname)
                except Exception as exc:
                    errors[cname] = str(exc)
            self.db.record_event("action", "efficiency-engine", "relief_mode_off", f"Server Relief Mode selesai: menyalakan kembali {started}", actor=actor)
            res = {"ok": True, "action": action, "started": started, "errors": errors}
        elif action == "deploy_guard_on":
            cfg = self.get_config()
            self.update_config({"mode": "eco"}, actor=actor)
            cleared = redis_store.clear_aaron_cache()
            gc.collect()
            stopped: List[str] = []
            errors: Dict[str, str] = {}
            for cname in cfg.get("optional_containers", []):
                if cname in PROTECTED_CONTAINERS:
                    continue
                try:
                    await self.docker.container_action(cname, "stop")
                    stopped.append(cname)
                except Exception as exc:
                    errors[cname] = str(exc)
            self._deploy_guard_active = True
            self._deploy_guard_paused = list(stopped)
            self.db.record_event(
                "action",
                "efficiency-engine",
                "deploy_guard_on",
                f"Deploy Guard AKTIF (mode=eco, cache_cleared={cleared}, stopped={stopped})",
                actor=actor,
            )
            res = {
                "ok": True,
                "action": action,
                "deploy_guard_active": True,
                "mode": "eco",
                "cache_cleared": cleared,
                "stopped": stopped,
                "errors": errors,
            }
        elif action == "deploy_guard_off":
            cfg = self.get_config()
            targets = list(self._deploy_guard_paused) if self._deploy_guard_paused else list(cfg.get("optional_containers", []))
            started: List[str] = []
            errors: Dict[str, str] = {}
            for cname in targets:
                if cname in PROTECTED_CONTAINERS:
                    continue
                try:
                    await self.docker.container_action(cname, "start")
                    started.append(cname)
                except Exception as exc:
                    errors[cname] = str(exc)
            self.update_config({"mode": "auto"}, actor=actor)
            self._deploy_guard_active = False
            self._deploy_guard_paused = []
            self.db.record_event(
                "action",
                "efficiency-engine",
                "deploy_guard_off",
                f"Deploy Guard NONAKTIF (mode=auto, started={started})",
                actor=actor,
            )
            res = {
                "ok": True,
                "action": action,
                "deploy_guard_active": False,
                "mode": "auto",
                "started": started,
                "errors": errors,
            }
        elif action == "smart_optimize_all":
            results: Dict[str, Any] = {}
            try:
                results["docker_images"] = await self.docker.prune_safe("images", actor=actor)
            except Exception as exc:
                results["docker_images"] = {"ok": False, "error": str(exc)}
            results["db_vacuum"] = await asyncio.to_thread(self.db.vacuum_analyze, actor)
            results["mqtt_prune"] = await asyncio.to_thread(self.db.prune_old_mqtt_logs, settings.mqtt_retention_days)
            results["cache_cleared"] = redis_store.clear_aaron_cache()
            self.db.record_event("action", "efficiency-engine", "smart_optimize_all", "Smart Optimize All selesai dijalankan", details=results, actor=actor)
            res = {"ok": True, "action": action, "results": results}
        else:
            raise ValueError(f"Aksi optimasi tidak dikenali: {action}")

        redis_store.cache_delete("efficiency:report")
        return res

    # ------------------------------------------------------------------
    # Deploy Readiness Advisor (Pre-build guard for i3-7100 / 3.2 GiB RAM)
    # ------------------------------------------------------------------
    def deploy_readiness(self) -> Dict[str, Any]:
        cfg = self.get_config()
        host = (self.telemetry.last_snapshot or {}).get("host") or {}
        cpu_pct = float(host.get("cpu_pct") or 0.0)
        memory_pct = float(host.get("memory_pct") or 0.0)
        if memory_pct >= 88.0 or cpu_pct >= 90.0:
            verdict = "blocked"
        elif memory_pct >= 72.0 or cpu_pct >= 75.0:
            verdict = "caution"
        else:
            verdict = "ready"
        return {
            "ok": True,
            "verdict": verdict,
            "deploy_guard_active": self._deploy_guard_active,
            "cpu_pct": round(cpu_pct, 1),
            "memory_pct": round(memory_pct, 1),
            "optional_containers": cfg.get("optional_containers", []),
            "recommended_cmd": "./scripts/safe-deploy.sh ~/homelab <service>",
        }

    # ------------------------------------------------------------------
    # Shared Ultra-Light Relay Pulse (Replaces duplicate polling in Node-RED/Apps)
    # ------------------------------------------------------------------
    async def build_server_pulse(self) -> Dict[str, Any]:
        cached = redis_store.cache_get_json("relay:server_pulse")
        if cached is not None:
            return cached
        tel = await self.telemetry.collect(force=False)
        svcs = self.services.list_services()
        online = sum(1 for s in svcs if s.get("status") == "online")
        rep = self._last_report or {}
        pulse = {
            "service": "aaron-core",
            "version": settings.version,
            "ts": datetime.now(timezone.utc).isoformat(),
            "mode": self.resolve_effective_mode(tel.get("host") or {}).get("effective_mode", "balanced"),
            "efficiency_score": rep.get("score"),
            "efficiency_grade": rep.get("grade"),
            "host": tel.get("host", {}),
            "power": tel.get("power", {}),
            "services": {"online": online, "total": len(svcs)},
            "mqtt": {
                "connected": self.mqtt.connected,
                "messages_per_min": self.mqtt.messages_per_minute(),
                "total_session": self.mqtt.total_received,
            },
        }
        redis_store.cache_set_json("relay:server_pulse", pulse, ttl_sec=5)
        return pulse

    # ------------------------------------------------------------------
    # Background Autopilot Tick (Safe, conservative & low-overhead)
    # ------------------------------------------------------------------
    async def run_autopilot_tick(self) -> Dict[str, Any]:
        cfg = self.get_config()
        if not cfg.get("autopilot_enabled", True):
            return {"ran": False, "reason": "disabled"}

        report = await self.analyze(force=True)
        taken: List[str] = []

        if cfg.get("auto_heal_unhealthy", True) and report["docker_health"].get("unhealthy_count", 0) > 0:
            r = await self.run_action("heal_unhealthy_containers", actor="autopilot")
            if r.get("restarted"):
                taken.append(f"healed:{','.join(r['restarted'])}")

        img_mb = report["docker_df"].get("images_reclaimable_bytes", 0) / (1024 * 1024)
        if report["docker_df"].get("available") and img_mb >= float(cfg.get("auto_prune_images_mb", 300)):
            try:
                await self.run_action("docker_prune_images", actor="autopilot")
                taken.append(f"pruned_images:{img_mb:.0f}MB")
            except Exception:
                pass

        if int(report["db_efficiency"].get("pg_dead_tuples") or 0) >= int(cfg.get("auto_vacuum_dead_tuples", 1000)):
            try:
                await self.run_action("db_vacuum_analyze", actor="autopilot")
                taken.append("db_vacuum")
            except Exception:
                pass

        if report["score"] < int(cfg.get("digest_min_score", 70)):
            top_f = "; ".join(f["title"] for f in report["findings"][:3])
            await self.notifier.send_alert(
                title=f"Efisiensi Server Menurun (Skor {report['score']}/100)",
                message=f"Temuan utama: {top_f}. Aksi otomatis: {', '.join(taken) if taken else 'tidak ada'}.",
                level="warn",
                dedup_key="efficiency_digest",
                cooldown_sec=3600,
            )

        self._last_autopilot_at = datetime.now(timezone.utc).isoformat()
        await self.realtime.publish(
            "efficiency",
            {
                "score": report["score"],
                "grade": report["grade"],
                "effective_mode": report["footprint"]["effective_mode"],
                "findings_count": report["findings_count"],
                "autopilot_actions": taken,
            },
        )
        return {"ran": True, "score": report["score"], "actions": taken}
