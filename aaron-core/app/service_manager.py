import asyncio
import json
import logging
import socket
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from .config import settings
from .db_manager import AaronDBManager
from .mqtt_hub import AaronMQTTHub
from .realtime import realtime_hub

logger = logging.getLogger("aaron.services")


class AaronServiceManager:
    """Manages all homelab services, web applications, health checks, and live flow topology."""

    def __init__(self, db: AaronDBManager, mqtt_hub: AaronMQTTHub, notifier=None) -> None:
        self.db = db
        self.mqtt_hub = mqtt_hub
        self.notifier = notifier
        self._last_status: Dict[str, str] = {}

    def list_services(self, category: Optional[str] = None) -> List[Dict[str, Any]]:
        if category and category != "all":
            return self.db.query_all(
                "SELECT * FROM aaron_services WHERE category = %s ORDER BY id ASC",
                "SELECT * FROM aaron_services WHERE category = ? ORDER BY id ASC",
                (category,),
            )
        return self.db.query_all(
            "SELECT * FROM aaron_services ORDER BY id ASC",
            "SELECT * FROM aaron_services ORDER BY id ASC",
        )

    def upsert_service(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        slug = str(payload["slug"]).strip().lower().replace(" ", "-")
        name = str(payload["name"]).strip()
        category = str(payload.get("category", "web-app")).strip()
        description = str(payload.get("description", "")).strip()
        internal_url = str(payload.get("internal_url", "")).strip()
        local_domain = str(payload.get("local_domain", "")).strip()
        public_domain = str(payload.get("public_domain", "")).strip()
        port = payload.get("port")
        protocol = str(payload.get("protocol", "http")).strip()
        health_endpoint = str(payload.get("health_endpoint") or internal_url).strip()
        container_name = str(payload.get("container_name", "")).strip()
        managed_by = str(payload.get("managed_by", "host")).strip()

        self.db.execute(
            """
            INSERT INTO aaron_services
            (slug, name, category, description, internal_url, local_domain, public_domain, port, protocol, health_endpoint, container_name, managed_by, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
            ON CONFLICT (slug) DO UPDATE SET
                name = EXCLUDED.name,
                category = EXCLUDED.category,
                description = EXCLUDED.description,
                internal_url = EXCLUDED.internal_url,
                local_domain = EXCLUDED.local_domain,
                public_domain = EXCLUDED.public_domain,
                port = EXCLUDED.port,
                protocol = EXCLUDED.protocol,
                health_endpoint = EXCLUDED.health_endpoint,
                container_name = EXCLUDED.container_name,
                managed_by = EXCLUDED.managed_by,
                updated_at = NOW()
            """,
            """
            INSERT INTO aaron_services
            (slug, name, category, description, internal_url, local_domain, public_domain, port, protocol, health_endpoint, container_name, managed_by, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT (slug) DO UPDATE SET
                name = excluded.name,
                category = excluded.category,
                description = excluded.description,
                internal_url = excluded.internal_url,
                local_domain = excluded.local_domain,
                public_domain = excluded.public_domain,
                port = excluded.port,
                protocol = excluded.protocol,
                health_endpoint = excluded.health_endpoint,
                container_name = excluded.container_name,
                managed_by = excluded.managed_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (slug, name, category, description, internal_url, local_domain, public_domain, port, protocol, health_endpoint, container_name, managed_by),
        )
        self.db.record_event("action", "service-manager", "service_upserted", f"Registered/updated service '{name}' ({slug})")
        rows = self.db.query_all(
            "SELECT * FROM aaron_services WHERE slug = %s",
            "SELECT * FROM aaron_services WHERE slug = ?",
            (slug,),
        )
        return rows[0] if rows else {"slug": slug, "name": name}

    def delete_service(self, slug: str) -> bool:
        if slug == "aaron-core":
            raise ValueError("Aaron Core tidak dapat dihapus.")
        self.db.execute(
            "DELETE FROM aaron_services WHERE slug = %s",
            "DELETE FROM aaron_services WHERE slug = ?",
            (slug,),
        )
        self.db.record_event("action", "service-manager", "service_deleted", f"Deleted service '{slug}'")
        return True

    async def _probe_single(self, svc: Dict[str, Any], client: httpx.AsyncClient) -> Dict[str, Any]:
        slug = svc["slug"]
        if slug == "aaron-core":
            status, latency = "online", 0.5
        elif svc.get("protocol") == "http" and svc.get("health_endpoint"):
            t0 = time.perf_counter()
            try:
                resp = await client.get(svc["health_endpoint"])
                latency = round((time.perf_counter() - t0) * 1000.0, 1)
                status = "online" if resp.status_code < 500 else "degraded"
            except Exception:
                latency = None
                status = "offline"
        elif svc.get("protocol") == "tunnel" or slug == "cloudflared":
            t0 = time.perf_counter()
            try:
                socket.getaddrinfo("cloudflared", None)
                latency = round((time.perf_counter() - t0) * 1000.0, 1)
                status = "online"
            except Exception:
                latency = None
                status = "offline"
        elif svc.get("protocol") in ("tcp", "udp") and svc.get("internal_url") and ":" in svc["internal_url"]:
            host, port_str = svc["internal_url"].split(":", 1)
            t0 = time.perf_counter()
            try:
                port = int(port_str)
                if svc["protocol"] == "tcp":
                    _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=1.5)
                    writer.close()
                    await writer.wait_closed()
                else:
                    socket.getaddrinfo(host, port)
                latency = round((time.perf_counter() - t0) * 1000.0, 1)
                status = "online"
            except Exception:
                latency = None
                status = "offline"
        else:
            status = svc.get("status") or "unknown"
            latency = svc.get("latency_ms")

        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            self.db.execute(
                "UPDATE aaron_services SET status = %s, latency_ms = %s, last_checked_at = NOW(), updated_at = NOW() WHERE slug = %s",
                "UPDATE aaron_services SET status = ?, latency_ms = ?, last_checked_at = ?, updated_at = ? WHERE slug = ?",
                (status, latency, slug) if self.db.backend == "postgresql" else (status, latency, now_iso, now_iso, slug),
            )
        except Exception:
            pass
        svc["status"] = status
        svc["latency_ms"] = latency
        svc["last_checked_at"] = now_iso

        # Tahap 1: Detect online <-> offline state transitions and notify via Discord/Telegram
        prev = self._last_status.get(slug)
        self._last_status[slug] = status
        if self.notifier is not None and prev is not None and prev != status:
            if status == "offline" and prev == "online":
                await self.notifier.send_alert(
                    title=f"Service Offline: {svc.get('name', slug)}",
                    message=f"Komponen `{slug}` berubah status dari ONLINE menjadi OFFLINE.",
                    level="error",
                    dedup_key=f"svc_down:{slug}",
                    cooldown_sec=300,
                )
            elif status == "online" and prev == "offline":
                await self.notifier.send_alert(
                    title=f"Service Recovered: {svc.get('name', slug)}",
                    message=f"Komponen `{slug}` kembali ONLINE (latency {latency}ms).",
                    level="info",
                    dedup_key=f"svc_up:{slug}",
                    cooldown_sec=60,
                )
        return svc

    async def probe_all(self) -> List[Dict[str, Any]]:
        services = self.list_services()
        async with httpx.AsyncClient(timeout=2.0, follow_redirects=True, verify=False) as client:
            tasks = [self._probe_single(s, client) for s in services]
            results = list(await asyncio.gather(*tasks))
        await realtime_hub.publish("topology", self.build_topology())
        return results

    # ------------------------------------------------------------------
    # Live Homelab Flow Topology (untuk animasi garis semut / marching ants)
    # ------------------------------------------------------------------
    def build_topology(self) -> Dict[str, Any]:
        services = self.list_services()
        by_slug = {s["slug"]: s for s in services}

        def st(slug: str) -> str:
            if slug == "aaron-core":
                return "online"
            return (by_slug.get(slug) or {}).get("status", "unknown")

        mqtt_rate = self.mqtt_hub.messages_per_minute()
        mqtt_active = self.mqtt_hub.connected or mqtt_rate > 0
        domain = settings.cloudflare_domain.strip().lower()

        cf_routes_count = 0
        if settings.routes_json_path.exists():
            try:
                cf_routes_count = len(json.loads(settings.routes_json_path.read_text(encoding="utf-8")).get("ingress", []))
            except Exception:
                cf_routes_count = 0
        if cf_routes_count == 0:
            cf_routes_count = sum(1 for s in services if s.get("public_domain"))

        web_apps = [s for s in services if s.get("category") == "web-app" and s.get("slug") != "coolify"]
        web_apps_online = sum(1 for s in web_apps if s.get("status") == "online")
        web_apps_status = (
            "online"
            if web_apps_online > 0
            else ("offline" if web_apps and all(s.get("status") == "offline" for s in web_apps) else "unknown")
        )
        preview_names = [s.get("name", s["slug"]).split()[0] for s in web_apps]
        if any(s["slug"] == "atlaspedia" for s in web_apps):
            preview_names = ["AtlasPedia"] + [n for n in preview_names if n.lower() != "atlaspedia"]
        web_apps_sub = f"{web_apps_online}/{len(web_apps)} online • {', '.join(preview_names[:2])}"
        if len(preview_names) > 2:
            web_apps_sub += ", ..."
        web_apps_summary = [
            {
                "slug": s["slug"],
                "name": s.get("name", s["slug"]),
                "status": s.get("status", "unknown"),
                "public_domain": s.get("public_domain", ""),
                "local_domain": s.get("local_domain", ""),
            }
            for s in web_apps
        ]

        # Layout coordinates on a clean 1340x700 canvas organized in 5 architectural layers
        nodes = [
            # Layer 1: Edge / External Sources (x=105)
            {"id": "internet", "label": "Internet / User", "sub": f"*.{domain}", "layer": "edge", "x": 105, "y": 115, "status": "online", "icon": "globe"},
            {"id": "esp32-eternal", "label": "ESP32 Eternal IoT", "sub": "v3.4.0 • NFC & DHT11", "layer": "edge", "x": 105, "y": 335, "status": "online" if mqtt_active else "unknown", "icon": "chip"},
            {"id": "pt-collector", "label": "PT MQTT Collector", "sub": "Tailscale Bridge :9108", "layer": "edge", "x": 105, "y": 525, "status": "online" if self.mqtt_hub.group_counts.get("pt", 0) > 0 else "unknown", "icon": "factory"},

            # Layer 2: Ingress & Messaging Bus (x=365)
            {"id": "cloudflared", "label": "Cloudflare Tunnel", "sub": f"Zero-Trust • {cf_routes_count} Routes", "layer": "ingress", "x": 365, "y": 95, "status": st("cloudflared"), "icon": "cloud"},
            {"id": "homelab-router", "label": "Nginx Router + DNS", "sub": "*.homelab (:8088/:53)", "layer": "ingress", "x": 365, "y": 225, "status": st("homelab-router"), "icon": "router"},
            {"id": "mosquitto", "label": "Mosquitto MQTT", "sub": "Broker :1883", "layer": "iot", "x": 365, "y": 395, "status": st("mosquitto"), "icon": "radio"},
            {"id": "telegraf", "label": "Telegraf Agent", "sub": "MQTT -> Prom :9273", "layer": "iot", "x": 365, "y": 555, "status": st("telegraf"), "icon": "bolt"},

            # Layer 3: THE BRAIN — AARON CORE & NODE-RED (x=670)
            {"id": "aaron-core", "label": "AARON CORE", "sub": "Auth • DNS • DB • MQTT :8090", "layer": "orchestrator", "x": 670, "y": 245, "status": "online", "icon": "brain", "featured": True},
            {"id": "nodered", "label": "Node-RED Flows", "sub": "Eternal v3.4 & PT :1880", "layer": "iot", "x": 670, "y": 465, "status": st("nodered"), "icon": "flow"},

            # Layer 4: Databases & Unified Storage (x=965)
            {"id": "postgres", "label": "PostgreSQL 16", "sub": "aaron_core, eternal_iot, +4", "layer": "core-db", "x": 965, "y": 95, "status": st("postgres"), "icon": "db"},
            {"id": "mysql", "label": "MySQL 8.4", "sub": "Web Apps DB (fadb)", "layer": "core-db", "x": 965, "y": 215, "status": st("mysql"), "icon": "db"},
            {"id": "redis", "label": "Redis 7", "sub": "Cache & Event Bus", "layer": "core-db", "x": 965, "y": 335, "status": st("redis"), "icon": "bolt"},
            {"id": "minio", "label": "MinIO / Silo S3", "sub": "S3 :9000 / Console :9001", "layer": "storage", "x": 965, "y": 455, "status": st("minio"), "icon": "box"},
            {"id": "prometheus", "label": "Prometheus + Exporters", "sub": "Node, RAPL, cAdvisor", "layer": "observability", "x": 965, "y": 585, "status": st("prometheus"), "icon": "chart"},

            # Layer 5: Apps, PaaS & Observability (x=1225)
            {"id": "nextcloud", "label": "Nextcloud", "sub": f"cloud.{domain}", "layer": "web-app", "x": 1225, "y": 95, "status": st("nextcloud"), "icon": "cloud"},
            {"id": "web-apps", "label": "Web Apps Suite", "sub": web_apps_sub, "layer": "web-app", "x": 1225, "y": 225, "status": web_apps_status, "icon": "apps", "apps": web_apps_summary},
            {"id": "coolify", "label": "Coolify Platform", "sub": f"coolify.{domain}", "layer": "web-app", "x": 1225, "y": 355, "status": st("coolify"), "icon": "rocket"},
            {"id": "uptime-kuma", "label": "Uptime Kuma", "sub": f"status.{domain}", "layer": "observability", "x": 1225, "y": 485, "status": st("uptime-kuma"), "icon": "heart"},
            {"id": "dozzle", "label": "Dozzle Logs", "sub": f"logs.{domain}", "layer": "observability", "x": 1225, "y": 605, "status": st("dozzle"), "icon": "logs"},
        ]

        edges = [
            # Ingress & Web routing
            {"id": "e1", "from": "internet", "to": "cloudflared", "label": "HTTPS / Zero-Trust", "protocol": "https", "color": "#38bdf8", "speed": "fast"},
            {"id": "e2", "from": "cloudflared", "to": "aaron-core", "label": f"aaron.{domain}", "protocol": "http", "color": "#38bdf8", "speed": "fast"},
            {"id": "e3", "from": "aaron-core", "to": "cloudflared", "label": "DNS & CF API Sync", "protocol": "http", "color": "#a78bfa", "speed": "normal"},
            {"id": "e4", "from": "cloudflared", "to": "nodered", "label": f"nodered.{domain}", "protocol": "http", "color": "#38bdf8", "speed": "normal"},
            {"id": "e5", "from": "internet", "to": "homelab-router", "label": "LAN / Tailscale", "protocol": "http", "color": "#22d3ee", "speed": "normal"},
            {"id": "e6", "from": "homelab-router", "to": "aaron-core", "label": "aaron.homelab", "protocol": "http", "color": "#22d3ee", "speed": "fast"},
            {"id": "e7", "from": "homelab-router", "to": "nodered", "label": "nodered.homelab", "protocol": "http", "color": "#22d3ee", "speed": "normal"},

            # IoT & MQTT Stream
            {"id": "e8", "from": "esp32-eternal", "to": "mosquitto", "label": "MQTT /Eternal/#, /SysCtrl", "protocol": "mqtt", "color": "#10b981", "speed": "fast"},
            {"id": "e9", "from": "pt-collector", "to": "mosquitto", "label": "MQTT company/pt/#", "protocol": "mqtt", "color": "#10b981", "speed": "fast"},
            {"id": "e10", "from": "mosquitto", "to": "aaron-core", "label": f"MQTT History ({int(mqtt_rate)}/m)", "protocol": "mqtt", "color": "#10b981", "speed": "fast"},
            {"id": "e11", "from": "mosquitto", "to": "nodered", "label": "Live IoT & Cmd", "protocol": "mqtt", "color": "#34d399", "speed": "fast"},
            {"id": "e12", "from": "mosquitto", "to": "telegraf", "label": "Metrics Sub", "protocol": "mqtt", "color": "#f59e0b", "speed": "normal"},
            {"id": "e13", "from": "nodered", "to": "aaron-core", "label": "History Sync (API Key)", "protocol": "http", "color": "#a78bfa", "speed": "fast"},

            # Aaron Core -> Databases & Unified Storage
            {"id": "e14", "from": "aaron-core", "to": "postgres", "label": "DB Control, RBAC & Logs", "protocol": "sql", "color": "#a78bfa", "speed": "fast"},
            {"id": "e15", "from": "aaron-core", "to": "mysql", "label": "DB Gateway", "protocol": "sql", "color": "#a78bfa", "speed": "normal"},
            {"id": "e16", "from": "aaron-core", "to": "redis", "label": "Cache & Event Bus", "protocol": "redis", "color": "#f43f5e", "speed": "fast"},
            {"id": "e17", "from": "aaron-core", "to": "minio", "label": "S3 Storage & Backups", "protocol": "s3", "color": "#f59e0b", "speed": "normal"},

            # Observability & Metrics
            {"id": "e18", "from": "telegraf", "to": "prometheus", "label": "Scrape :9273", "protocol": "prom", "color": "#f59e0b", "speed": "normal"},
            {"id": "e19", "from": "nodered", "to": "prometheus", "label": "PromQL Dash", "protocol": "http", "color": "#f59e0b", "speed": "normal"},
            {"id": "e20", "from": "aaron-core", "to": "prometheus", "label": "/metrics Scrape", "protocol": "prom", "color": "#f59e0b", "speed": "normal"},

            # Downstream Applications & Observability
            {"id": "e21", "from": "postgres", "to": "nextcloud", "label": "nextcloud DB", "protocol": "sql", "color": "#38bdf8", "speed": "normal"},
            {"id": "e22", "from": "aaron-core", "to": "web-apps", "label": "Registry & Health", "protocol": "http", "color": "#38bdf8", "speed": "normal"},
            {"id": "e23", "from": "minio", "to": "web-apps", "label": "S3 Assets (stock-umkm)", "protocol": "s3", "color": "#f59e0b", "speed": "normal"},
            {"id": "e24", "from": "coolify", "to": "web-apps", "label": "PaaS Deploy", "protocol": "http", "color": "#a78bfa", "speed": "slow"},
            {"id": "e25", "from": "uptime-kuma", "to": "aaron-core", "label": "Health Monitors", "protocol": "http", "color": "#10b981", "speed": "slow"},
            {"id": "e26", "from": "aaron-core", "to": "dozzle", "label": "Docker Logs", "protocol": "http", "color": "#f59e0b", "speed": "slow"},
        ]

        return {
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "total_services": len(services),
                "online_services": sum(1 for s in services if s.get("status") == "online"),
                "mqtt_per_min": mqtt_rate,
                "mqtt_connected": self.mqtt_hub.connected,
            },
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
