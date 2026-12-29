import asyncio
import json
import logging
import re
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

    def __init__(self, db: AaronDBManager, mqtt_hub: AaronMQTTHub, notifier=None, docker_manager=None) -> None:
        self.db = db
        self.mqtt_hub = mqtt_hub
        self.notifier = notifier
        self.docker_manager = docker_manager
        self._last_status: Dict[str, str] = {}
        self._runtime_snapshot: Optional[Dict[str, Any]] = None
        self._runtime_ts: float = 0.0

    async def refresh_runtime_graph(self, force: bool = False) -> Dict[str, Any]:
        if self.docker_manager is None:
            return {"available": False, "containers": [], "running": 0, "total": 0}
        now = time.monotonic()
        if not force and self._runtime_snapshot is not None and (now - self._runtime_ts) < 15.0:
            return self._runtime_snapshot
        snap = await self.docker_manager.inspect_runtime_graph()
        self._runtime_snapshot = snap
        self._runtime_ts = time.monotonic()
        return snap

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
                await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, "cloudflared", None), timeout=1.5)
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
                    await asyncio.wait_for(asyncio.to_thread(socket.getaddrinfo, host, port), timeout=1.5)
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
        sem = asyncio.Semaphore(settings.probe_concurrency)

        async def _bounded_probe(svc: Dict[str, Any], client: httpx.AsyncClient) -> Dict[str, Any]:
            async with sem:
                return await self._probe_single(svc, client)

        async with httpx.AsyncClient(timeout=2.5, follow_redirects=True, verify=False) as client:
            tasks = [_bounded_probe(s, client) for s in services]
            results = list(await asyncio.gather(*tasks))
        await self.refresh_runtime_graph(force=False)
        if realtime_hub.client_count > 0:
            await realtime_hub.publish("topology", self.build_topology(mode="auto"))
        return results

    # ------------------------------------------------------------------
    # Live Homelab Flow Topology (Compact & Real-Time Docker Auto-Discovery)
    # ------------------------------------------------------------------
    def _load_cf_routes(self) -> List[Dict[str, Any]]:
        if not settings.routes_json_path.exists():
            return []
        try:
            return list(json.loads(settings.routes_json_path.read_text(encoding="utf-8")).get("ingress", []))
        except Exception:
            return []

    def build_topology(self, mode: str = "auto", runtime_snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        req_mode = (mode or "auto").strip().lower()
        snap = runtime_snapshot if runtime_snapshot is not None else self._runtime_snapshot
        has_live = bool(snap and snap.get("available") and snap.get("containers"))
        if req_mode == "compact" or (req_mode == "auto" and not has_live):
            return self._build_compact_topology(live_available=has_live)
        if has_live and snap is not None:
            return self._build_live_topology(snap)
        return self._build_compact_topology(live_available=False)

    @staticmethod
    def _classify_container_layer(c: Dict[str, Any]) -> str:
        text = f"{c.get('name', '')} {c.get('service', '')} {c.get('image', '')}".lower()
        if "aaron-core" in text or "aaron_core" in text:
            return "orchestrator"
        if any(k in text for k in ("nodered", "node-red", "coolify-sentinel")) or c.get("name", "").lower() == "coolify":
            return "orchestrator"
        if any(k in text for k in ("cloudflared", "homelab_router", "homelab-router", "homelab_dns", "coredns", "mosquitto", "telegraf", "traefik", "coolify-proxy", "error-pages")):
            return "ingress"
        if any(k in text for k in ("postgres", "mysql", "mariadb", "redis", "minio", "silo", "timescale", "prometheus", "exporter", "cadvisor", "mongo", "influx")):
            return "data"
        return "apps"

    @staticmethod
    def _container_status(c: Dict[str, Any]) -> str:
        state = str(c.get("state") or "unknown").lower()
        health = str(c.get("health") or "").lower()
        if state == "running":
            if health in ("unhealthy", "starting"):
                return "degraded"
            return "online"
        if state in ("restarting", "exited", "dead", "paused"):
            return "offline"
        return "unknown"

    @staticmethod
    def _node_icon(c: Dict[str, Any], layer: str) -> str:
        text = f"{c.get('name', '')} {c.get('image', '')}".lower()
        if "aaron" in text:
            return "brain"
        if "cloudflared" in text or "nextcloud" in text:
            return "cloud"
        if "router" in text or "nginx" in text or "traefik" in text or "proxy" in text or "dns" in text:
            return "router"
        if "mosquitto" in text:
            return "radio"
        if "nodered" in text or "node-red" in text:
            return "flow"
        if "postgres" in text or "mysql" in text or "mariadb" in text or "timescale" in text:
            return "db"
        if "redis" in text or "telegraf" in text:
            return "bolt"
        if "minio" in text or "silo" in text:
            return "box"
        if "prometheus" in text or "exporter" in text or "cadvisor" in text:
            return "chart"
        if "kuma" in text:
            return "heart"
        if "dozzle" in text:
            return "logs"
        return "apps" if layer == "apps" else "chip"

    @staticmethod
    def _proto_color(proto: str) -> str:
        return {
            "https": "#38bdf8",
            "http": "#22d3ee",
            "mqtt": "#10b981",
            "sql": "#a78bfa",
            "redis": "#f43f5e",
            "s3": "#f59e0b",
            "prom": "#f59e0b",
        }.get(proto, "#38bdf8")

    def _build_live_topology(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        services = self.list_services()
        by_slug = {s["slug"].lower(): s for s in services}
        by_container = {str(s.get("container_name") or "").lower(): s for s in services if s.get("container_name")}
        cf_routes = self._load_cf_routes()
        domain = settings.cloudflare_domain.strip().lower()
        mqtt_rate = self.mqtt_hub.messages_per_minute()
        mqtt_active = self.mqtt_hub.connected or mqtt_rate > 0

        containers = list(snapshot.get("containers") or [])
        layer_buckets: Dict[str, List[Dict[str, Any]]] = {
            "edge": [],
            "ingress": [],
            "orchestrator": [],
            "data": [],
            "apps": [],
        }

        # Lookup tables for matching dependency hosts and tunnel routes
        node_by_key: Dict[str, str] = {}
        node_by_port: Dict[int, str] = {}
        container_nodes: Dict[str, Dict[str, Any]] = {}

        # Always add internet edge node
        layer_buckets["edge"].append({
            "id": "internet",
            "label": "Internet / User",
            "sub": f"*.{domain}",
            "layer": "edge",
            "status": "online",
            "icon": "globe",
        })

        has_mosquitto = any("mosquitto" in c["name"].lower() for c in containers)
        if has_mosquitto or mqtt_active:
            layer_buckets["edge"].append({
                "id": "esp32-eternal",
                "label": "ESP32 Eternal IoT",
                "sub": "v3.4.0 • NFC & DHT11",
                "layer": "edge",
                "status": "online" if mqtt_active else "unknown",
                "icon": "chip",
            })
        if self.mqtt_hub.group_counts.get("pt", 0) > 0 or any("pt-mqtt" in c["name"].lower() for c in containers):
            layer_buckets["edge"].append({
                "id": "pt-collector",
                "label": "PT MQTT Collector",
                "sub": "Tailscale Bridge :9108",
                "layer": "edge",
                "status": "online" if self.mqtt_hub.group_counts.get("pt", 0) > 0 else "unknown",
                "icon": "factory",
            })

        for c in containers:
            cname = str(c.get("name") or "")
            cname_l = cname.lower()
            svc_l = str(c.get("service") or "").lower()
            layer = self._classify_container_layer(c)
            status = self._container_status(c)
            matched_svc = by_container.get(cname_l) or by_slug.get(cname_l) or (by_slug.get(svc_l) if svc_l else None)

            health_txt = c.get("health") or c.get("state") or ""
            ports_txt = c.get("ports") or (f"project:{c.get('project')}" if c.get("project") else "")
            sub = f"{health_txt} • {ports_txt}".strip(" •") if ports_txt else (health_txt or c.get("image", ""))
            is_featured = "aaron-core" in cname_l or "aaron_core" in cname_l

            node: Dict[str, Any] = {
                "id": cname,
                "label": (matched_svc.get("name") if matched_svc and is_featured else cname),
                "sub": sub[:42],
                "layer": layer,
                "status": status,
                "icon": self._node_icon(c, layer),
                "featured": is_featured,
                "public_domain": matched_svc.get("public_domain", "") if matched_svc else "",
                "local_domain": matched_svc.get("local_domain", "") if matched_svc else "",
                "docker": {
                    "id": c.get("id", ""),
                    "image": c.get("image", ""),
                    "state": c.get("state", ""),
                    "health": c.get("health", ""),
                    "ports": c.get("ports", ""),
                    "networks": c.get("networks", []),
                    "project": c.get("project", ""),
                },
            }
            if is_featured:
                layer_buckets[layer].insert(0, node)
            else:
                layer_buckets[layer].append(node)
            container_nodes[cname] = node

            node_by_key[cname_l] = cname
            node_by_key[cname_l.replace("_", "-")] = cname
            if svc_l:
                node_by_key.setdefault(svc_l, cname)
            if matched_svc:
                node_by_key.setdefault(matched_svc["slug"].lower(), cname)
            for p in c.get("public_ports") or []:
                node_by_port.setdefault(int(p), cname)

        # Dynamic vertical layout per layer
        col_x = {"edge": 105, "ingress": 365, "orchestrator": 670, "data": 965, "apps": 1225}
        max_col = max((len(v) for v in layer_buckets.values()), default=1)
        canvas_height = max(680, max_col * 82 + 96)
        y_start = 84
        nodes: List[Dict[str, Any]] = []
        status_by_id: Dict[str, str] = {}

        for layer_name, items in layer_buckets.items():
            x = col_x[layer_name]
            count = len(items)
            if count == 0:
                continue
            step = max(78, min(140, (canvas_height - 130) // max(1, count)))
            total_span = (count - 1) * step
            start_y = max(y_start, (canvas_height + 24 - total_span) // 2)
            for idx, node in enumerate(items):
                node["x"] = x
                node["y"] = start_y + idx * step
                nodes.append(node)
                status_by_id[node["id"]] = node["status"]

        # Build deduplicated auto-discovered edges
        edges: List[Dict[str, Any]] = []
        seen_edges = set()

        def add_edge(src: str, dst: str, label: str, proto: str, speed: str = "normal") -> None:
            if not src or not dst or src == dst:
                return
            if src not in status_by_id or dst not in status_by_id:
                return
            key = (src, dst)
            if key in seen_edges:
                return
            seen_edges.add(key)
            broken = status_by_id.get(src) in ("offline", "degraded") or status_by_id.get(dst) in ("offline", "degraded")
            edges.append({
                "id": f"e{len(edges) + 1}",
                "from": src,
                "to": dst,
                "label": label[:30],
                "protocol": proto,
                "color": "#f43f5e" if broken else self._proto_color(proto),
                "speed": "paused" if broken else speed,
                "state": "broken" if broken else "active",
            })

        cf_id = node_by_key.get("cloudflared")
        router_id = node_by_key.get("homelab-router") or node_by_key.get("homelab_router")
        mosq_id = node_by_key.get("mosquitto")
        aaron_id = node_by_key.get("aaron-core")
        nodered_id = node_by_key.get("nodered")
        telegraf_id = node_by_key.get("telegraf")
        kuma_id = node_by_key.get("uptime-kuma")

        # 1. Edge -> Ingress
        if cf_id:
            add_edge("internet", cf_id, "HTTPS / Zero-Trust", "https", "fast")
        if router_id:
            add_edge("internet", router_id, "LAN / Tailscale", "http", "normal")

        # 2. Cloudflare Tunnel -> Target Containers (from routes.json by hostname/service or host port)
        if cf_id:
            for route in cf_routes:
                host = str(route.get("hostname") or "").strip().lower()
                svc_url = str(route.get("service") or "").strip().lower()
                if not svc_url:
                    continue
                target_id = None
                m_port = re.search(r":(\d+)(?:/|$)", svc_url)
                if "host.docker.internal" in svc_url and m_port:
                    target_id = node_by_port.get(int(m_port.group(1)))
                else:
                    raw_host = re.sub(r"^https?://", "", svc_url).split("/", 1)[0].split(":", 1)[0].strip().lower()
                    target_id = node_by_key.get(raw_host) or node_by_key.get(raw_host.replace("_", "-"))
                    if not target_id and m_port:
                        target_id = node_by_port.get(int(m_port.group(1)))
                if target_id:
                    short_host = host.split(".", 1)[0] if host else target_id
                    if target_id in container_nodes and host and not container_nodes[target_id].get("public_domain"):
                        container_nodes[target_id]["public_domain"] = host
                    add_edge(cf_id, target_id, f"{short_host}.{domain}" if host else "Tunnel", "https", "fast" if target_id == aaron_id else "normal")

        # 3. Container -> Container dependencies from env host/URL inspection
        for c in containers:
            src_id = c["name"]
            for dep_host, proto in (c.get("dep_hosts") or {}).items():
                dst_id = node_by_key.get(dep_host) or node_by_key.get(dep_host.replace("_", "-"))
                if dst_id:
                    lbl = f"{proto.upper()} -> {dst_id}" if len(dst_id) <= 14 else proto.upper()
                    add_edge(src_id, dst_id, lbl, proto, "fast" if proto in ("sql", "redis", "mqtt") else "normal")

        # 4. MQTT & control plane links
        if mosq_id:
            if "esp32-eternal" in status_by_id:
                add_edge("esp32-eternal", mosq_id, "MQTT /Eternal/#, /SysCtrl", "mqtt", "fast")
            if "pt-collector" in status_by_id:
                add_edge("pt-collector", mosq_id, "MQTT company/pt/#", "mqtt", "fast")
            if aaron_id:
                add_edge(mosq_id, aaron_id, f"MQTT History ({int(mqtt_rate)}/m)", "mqtt", "fast")
            if nodered_id:
                add_edge(mosq_id, nodered_id, "Live IoT & Cmd", "mqtt", "fast")
            if telegraf_id:
                add_edge(mosq_id, telegraf_id, "Metrics Sub", "mqtt", "normal")
        if aaron_id and cf_id:
            add_edge(aaron_id, cf_id, "DNS & CF API Sync", "http", "normal")
        if kuma_id and aaron_id:
            add_edge(kuma_id, aaron_id, "Health Monitors", "http", "slow")
        if router_id and aaron_id:
            add_edge(router_id, aaron_id, "aaron.homelab", "http", "fast")

        return {
            "mode": "live",
            "live_docker": True,
            "canvas": {"width": 1340, "height": canvas_height},
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "total_services": len(services),
                "online_services": sum(1 for s in services if s.get("status") == "online"),
                "docker_total": len(containers),
                "docker_running": sum(1 for c in containers if c.get("state") == "running"),
                "docker_unhealthy": sum(1 for c in containers if self._container_status(c) in ("degraded", "offline")),
                "mqtt_per_min": mqtt_rate,
                "mqtt_connected": self.mqtt_hub.connected,
            },
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _build_compact_topology(self, live_available: bool = False) -> Dict[str, Any]:
        services = self.list_services()
        by_slug = {s["slug"]: s for s in services}

        def st(slug: str) -> str:
            if slug == "aaron-core":
                return "online"
            return (by_slug.get(slug) or {}).get("status", "unknown")

        mqtt_rate = self.mqtt_hub.messages_per_minute()
        mqtt_active = self.mqtt_hub.connected or mqtt_rate > 0
        domain = settings.cloudflare_domain.strip().lower()
        cf_routes_count = len(self._load_cf_routes())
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
            "mode": "compact",
            "live_docker": live_available,
            "canvas": {"width": 1340, "height": 700},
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
