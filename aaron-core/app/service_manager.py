import asyncio
import json
import logging
import re
import socket
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

import httpx

from .config import settings
from .db_manager import AaronDBManager
from .mqtt_hub import AaronMQTTHub
from .realtime import realtime_hub
from .redis_store import redis_store

logger = logging.getLogger("aaron.services")


class AaronServiceManager:
    """Manages homelab services, health checks, multi-source real-state topology & live diff tracking."""

    def __init__(self, db: AaronDBManager, mqtt_hub: AaronMQTTHub, notifier=None, docker_manager=None) -> None:
        self.db = db
        self.mqtt_hub = mqtt_hub
        self.notifier = notifier
        self.docker_manager = docker_manager
        self._last_status: Dict[str, str] = {}
        self._runtime_snapshot: Optional[Dict[str, Any]] = None
        self._runtime_ts: float = 0.0
        self._prom_targets: List[Dict[str, Any]] = []
        self._prom_ts: float = 0.0
        # Live Topology Diff State
        self._prev_graph_sig: Optional[Dict[str, Any]] = None
        self._new_nodes_until: Dict[str, float] = {}
        self._new_edges_until: Dict[tuple[str, str], float] = {}
        self._change_history: Deque[Dict[str, Any]] = deque(maxlen=50)
        self._last_diff: Dict[str, Any] = {
            "has_changes": False,
            "summary": "",
            "added_nodes": [],
            "removed_nodes": [],
            "status_changes": [],
            "added_edges": [],
            "removed_edges": [],
            "broken_edges": [],
            "recovered_edges": [],
        }

    async def refresh_prometheus_targets(self, force: bool = False) -> List[Dict[str, Any]]:
        """Discover live Prometheus scrape targets (cached 30s) so Aaron sees real observability flows."""
        now = time.monotonic()
        if not force and self._prom_targets and (now - self._prom_ts) < 60.0:
            return self._prom_targets
        if not force:
            cached = redis_store.cache_get_json("topology:prom_targets")
            if isinstance(cached, list):
                self._prom_targets = cached
                self._prom_ts = now
                return cached
        url = f"{settings.prometheus_url.rstrip('/')}/api/v1/targets"
        targets: List[Dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    active = (resp.json().get("data") or {}).get("activeTargets") or []
                    for t in active:
                        labels = t.get("labels") or {}
                        inst = str(labels.get("instance") or "")
                        host = inst.split(":", 1)[0].strip().lower()
                        port = None
                        if ":" in inst:
                            try:
                                port = int(inst.split(":", 1)[1])
                            except ValueError:
                                port = None
                        targets.append({
                            "job": str(labels.get("job") or ""),
                            "instance": inst,
                            "host": host,
                            "port": port,
                            "health": str(t.get("health") or "unknown").lower(),
                        })
        except Exception:
            targets = []
        self._prom_targets = targets
        self._prom_ts = now
        redis_store.cache_set_json("topology:prom_targets", targets, ttl_sec=60)
        return targets

    async def refresh_runtime_graph(self, force: bool = False) -> Dict[str, Any]:
        if self.docker_manager is None:
            return {"available": False, "containers": [], "running": 0, "total": 0}
        now = time.monotonic()
        if not force and self._runtime_snapshot is not None and (now - self._runtime_ts) < 60.0:
            return self._runtime_snapshot
        snap, _ = await asyncio.gather(
            self.docker_manager.inspect_runtime_graph(),
            self.refresh_prometheus_targets(force=force),
        )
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
    # Live Homelab Flow Topology (Multi-Source Auto-Discovery + Live Diff)
    # ------------------------------------------------------------------
    def _load_cf_routes(self) -> List[Dict[str, Any]]:
        if not settings.routes_json_path.exists():
            return []
        try:
            return list(json.loads(settings.routes_json_path.read_text(encoding="utf-8")).get("ingress", []))
        except Exception:
            return []

    def _load_nginx_routes(self) -> List[Dict[str, Any]]:
        """Parse Nginx project vhost configs (router/conf.d/projects/*.conf) for real reverse-proxy flows."""
        proj_dir = settings.router_projects_dir
        if not proj_dir.exists():
            return []
        routes: List[Dict[str, Any]] = []
        for conf in sorted(proj_dir.glob("*.conf")):
            try:
                txt = conf.read_text(encoding="utf-8", errors="ignore")
                m_srv = re.search(r"server_name\s+([^;]+);", txt)
                m_pass = re.search(r"proxy_pass\s+(https?://[^;\s]+);", txt)
                if not m_pass:
                    continue
                domains = [d.strip().lower() for d in (m_srv.group(1).split() if m_srv else []) if d.strip()]
                target_url = m_pass.group(1).strip().rstrip("/")
                routes.append({
                    "file": conf.name,
                    "domain": domains[0] if domains else conf.stem,
                    "target_url": target_url,
                })
            except Exception:
                continue
        return routes

    def list_custom_links(self) -> List[Dict[str, Any]]:
        data = settings.read_storage_json("config/custom_links.json", {"links": []})
        links = data.get("links") if isinstance(data, dict) else []
        return list(links) if isinstance(links, list) else []

    def add_custom_link(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        src = str(payload.get("from_node") or payload.get("from") or "").strip()
        dst = str(payload.get("to_node") or payload.get("to") or "").strip()
        label = str(payload.get("label") or "").strip()
        proto = str(payload.get("protocol") or "http").strip().lower()
        if not src or not dst or src == dst:
            raise ValueError("Node asal dan tujuan wajib diisi dan tidak boleh sama.")
        if proto not in ("https", "http", "mqtt", "sql", "redis", "s3", "prom"):
            proto = "http"
        links = self.list_custom_links()
        link_id = f"{src}->{dst}"
        item = {
            "id": link_id,
            "from": src,
            "to": dst,
            "label": (label or proto.upper())[:32],
            "protocol": proto,
            "created_by": actor,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        links = [x for x in links if x.get("id") != link_id]
        links.append(item)
        settings.write_storage_json("config/custom_links.json", {"links": links})
        self.db.record_event("action", "topology", "custom_link_added", f"Koneksi manual ditambahkan: {src} -> {dst} ({item['label']})", actor=actor)
        return item

    def delete_custom_link(self, link_id: str, actor: str = "system") -> bool:
        links = self.list_custom_links()
        after = [x for x in links if x.get("id") != link_id]
        if len(after) == len(links):
            raise ValueError(f"Custom link '{link_id}' tidak ditemukan.")
        settings.write_storage_json("config/custom_links.json", {"links": after})
        self.db.record_event("action", "topology", "custom_link_removed", f"Koneksi manual dihapus: {link_id}", actor=actor)
        return True

    def get_topology_changes(self, limit: int = 20) -> List[Dict[str, Any]]:
        return list(self._change_history)[: max(1, min(limit, 50))]

    def _compute_and_apply_diff(self, topo: Dict[str, Any]) -> Dict[str, Any]:
        """Compare previous topology with current real-state graph, highlight new items, and record changes."""
        now_m = time.monotonic()
        now_iso = datetime.now(timezone.utc).isoformat()
        nodes_map = {n["id"]: n for n in topo.get("nodes", [])}
        edges_map = {(e["from"], e["to"]): e for e in topo.get("edges", [])}

        # Prune expired "NEW" visual highlights (5 minutes)
        self._new_nodes_until = {k: v for k, v in self._new_nodes_until.items() if v > now_m}
        self._new_edges_until = {k: v for k, v in self._new_edges_until.items() if v > now_m}

        diff: Dict[str, Any] = {
            "has_changes": False,
            "summary": "",
            "detected_at": now_iso,
            "added_nodes": [],
            "removed_nodes": [],
            "status_changes": [],
            "added_edges": [],
            "removed_edges": [],
            "broken_edges": [],
            "recovered_edges": [],
        }

        if self._prev_graph_sig is not None:
            prev_nodes: Dict[str, Dict[str, str]] = self._prev_graph_sig.get("nodes", {})
            prev_edges: Dict[tuple[str, str], Dict[str, str]] = self._prev_graph_sig.get("edges", {})

            for nid, n in nodes_map.items():
                if nid not in prev_nodes:
                    diff["added_nodes"].append({"id": nid, "label": n.get("label", nid), "layer": n.get("layer", "")})
                    self._new_nodes_until[nid] = now_m + 300.0
                else:
                    old_st = prev_nodes[nid].get("status", "unknown")
                    new_st = n.get("status", "unknown")
                    if old_st != new_st:
                        diff["status_changes"].append({"id": nid, "label": n.get("label", nid), "from": old_st, "to": new_st})

            for nid, pn in prev_nodes.items():
                if nid not in nodes_map:
                    diff["removed_nodes"].append({"id": nid, "label": pn.get("label", nid)})

            for ek, e in edges_map.items():
                if ek not in prev_edges:
                    diff["added_edges"].append({
                        "from": e["from"], "to": e["to"], "label": e.get("label", ""),
                        "protocol": e.get("protocol", "http"), "source": e.get("source", "auto"),
                    })
                    self._new_edges_until[ek] = now_m + 300.0
                else:
                    old_es = prev_edges[ek].get("state", "active")
                    new_es = e.get("state", "active")
                    if old_es != "broken" and new_es == "broken":
                        diff["broken_edges"].append({"from": e["from"], "to": e["to"], "label": e.get("label", "")})
                    elif old_es == "broken" and new_es == "active":
                        diff["recovered_edges"].append({"from": e["from"], "to": e["to"], "label": e.get("label", "")})

            for ek, pe in prev_edges.items():
                if ek not in edges_map:
                    diff["removed_edges"].append({"from": ek[0], "to": ek[1], "label": pe.get("label", "")})

            parts = []
            if diff["added_nodes"]:
                parts.append(f"+{len(diff['added_nodes'])} modul ({', '.join(x['id'] for x in diff['added_nodes'][:3])})")
            if diff["removed_nodes"]:
                parts.append(f"-{len(diff['removed_nodes'])} modul ({', '.join(x['id'] for x in diff['removed_nodes'][:3])})")
            if diff["added_edges"]:
                parts.append(f"+{len(diff['added_edges'])} jalur baru")
            if diff["removed_edges"]:
                parts.append(f"-{len(diff['removed_edges'])} jalur dilepas")
            if diff["broken_edges"]:
                parts.append(f"{len(diff['broken_edges'])} jalur terputus")
            if diff["recovered_edges"]:
                parts.append(f"{len(diff['recovered_edges'])} jalur pulih")
            if diff["status_changes"]:
                parts.append(f"{len(diff['status_changes'])} status berubah")

            if parts:
                diff["has_changes"] = True
                diff["summary"] = " • ".join(parts)
                self._change_history.appendleft(diff)
                self._last_diff = diff
                self.db.record_event(
                    "warn" if diff["broken_edges"] else "info",
                    "topology-diff",
                    "topology_changed",
                    f"Perubahan Skema Flow terdeteksi: {diff['summary']}",
                    details={
                        "added_nodes": [x["id"] for x in diff["added_nodes"]],
                        "removed_nodes": [x["id"] for x in diff["removed_nodes"]],
                        "added_edges": [f"{x['from']}->{x['to']}" for x in diff["added_edges"]],
                        "broken_edges": [f"{x['from']}->{x['to']}" for x in diff["broken_edges"]],
                    },
                )

        # Apply "is_new" marker onto nodes & edges for SVG visual highlight
        for n in topo.get("nodes", []):
            if n["id"] in self._new_nodes_until:
                n["is_new"] = True
        for e in topo.get("edges", []):
            if (e["from"], e["to"]) in self._new_edges_until:
                e["is_new"] = True

        self._prev_graph_sig = {
            "nodes": {nid: {"label": n.get("label", nid), "status": n.get("status", "unknown")} for nid, n in nodes_map.items()},
            "edges": {ek: {"label": e.get("label", ""), "state": e.get("state", "active")} for ek, e in edges_map.items()},
        }
        topo["diff"] = diff if diff["has_changes"] else self._last_diff
        topo["recent_changes"] = list(self._change_history)[:15]
        topo["custom_links"] = self.list_custom_links()
        return topo

    def build_topology(self, mode: str = "auto", runtime_snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        req_mode = (mode or "auto").strip().lower()
        snap = runtime_snapshot if runtime_snapshot is not None else self._runtime_snapshot
        has_live = bool(snap and snap.get("available") and snap.get("containers"))
        if req_mode == "compact" or (req_mode == "auto" and not has_live):
            topo = self._build_compact_topology(live_available=has_live)
            topo["diff"] = self._last_diff
            topo["recent_changes"] = list(self._change_history)[:15]
            topo["custom_links"] = self.list_custom_links()
            return topo
        if has_live and snap is not None:
            topo = self._build_live_topology(snap)
            return self._compute_and_apply_diff(topo)
        topo = self._build_compact_topology(live_available=False)
        topo["diff"] = self._last_diff
        topo["recent_changes"] = list(self._change_history)[:15]
        topo["custom_links"] = self.list_custom_links()
        return topo

    @staticmethod
    def _classify_container_layer(c: Dict[str, Any]) -> str:
        override = str(c.get("aaron_layer") or "").strip().lower()
        if override in ("edge", "ingress", "orchestrator", "data", "apps"):
            return override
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
        nginx_routes = self._load_nginx_routes()
        custom_links = self.list_custom_links()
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

        # Lookup tables for matching dependency hosts, aliases, and host ports
        node_by_key: Dict[str, str] = {}
        node_by_port: Dict[int, str] = {}
        container_nodes: Dict[str, Dict[str, Any]] = {}
        represented_slugs = set()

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
        pt_online = 0
        if hasattr(self.mqtt_hub, "pt_summary"):
            try:
                pt_online = int(self.mqtt_hub.pt_summary().get("online_machines", 0))
            except Exception:
                pt_online = 0
        if self.mqtt_hub.group_counts.get("pt", 0) > 0 or pt_online > 0 or any("pt-mqtt" in c["name"].lower() for c in containers):
            layer_buckets["edge"].append({
                "id": "pt-collector",
                "label": "PT MQTT Collector",
                "sub": f"Tailscale • {pt_online}/5 mesin" if pt_online else "Tailscale Bridge :9108",
                "layer": "edge",
                "status": "online" if (self.mqtt_hub.group_counts.get("pt", 0) > 0 or pt_online > 0) else "unknown",
                "icon": "factory",
            })

        # 1. Live Docker Containers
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
                "managed_by": "docker",
                "public_domain": matched_svc.get("public_domain", "") if matched_svc else "",
                "local_domain": matched_svc.get("local_domain", "") if matched_svc else "",
                "docker": {
                    "id": c.get("id", ""),
                    "image": c.get("image", ""),
                    "state": c.get("state", ""),
                    "health": c.get("health", ""),
                    "ports": c.get("ports", ""),
                    "networks": c.get("networks", []),
                    "aliases": c.get("network_aliases", []),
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
            for alias in (c.get("network_aliases") or []):
                al_l = str(alias).strip().lower()
                if al_l:
                    node_by_key.setdefault(al_l, cname)
                    node_by_key.setdefault(al_l.replace("_", "-"), cname)
            if matched_svc:
                represented_slugs.add(matched_svc["slug"].lower())
                node_by_key.setdefault(matched_svc["slug"].lower(), cname)
            for p in c.get("public_ports") or []:
                node_by_port.setdefault(int(p), cname)

        # 2. Live Host/Coolify/External Services (not already represented by a Docker container)
        for svc in services:
            slug_l = str(svc.get("slug") or "").lower()
            managed = str(svc.get("managed_by") or "").lower()
            if slug_l in represented_slugs or slug_l in node_by_key:
                continue
            if managed not in ("host", "coolify", "external"):
                continue
            # Avoid duplicating if a container already owns the same host port
            svc_port = svc.get("port")
            if svc_port and int(svc_port) in node_by_port:
                represented_slugs.add(slug_l)
                node_by_key.setdefault(slug_l, node_by_port[int(svc_port)])
                continue
            # Only surface active/probed host apps (online/degraded) or ones with explicit routes so topology stays clean
            svc_status = str(svc.get("status") or "unknown").lower()
            if svc_status not in ("online", "degraded"):
                continue
            layer = "orchestrator" if slug_l == "coolify" else "apps"
            host_node = {
                "id": slug_l,
                "label": svc.get("name") or slug_l,
                "sub": f"host :{svc_port} • {svc_status}" if svc_port else f"host • {svc_status}",
                "layer": layer,
                "status": svc_status,
                "icon": "rocket" if slug_l == "coolify" else "apps",
                "managed_by": managed,
                "public_domain": svc.get("public_domain", ""),
                "local_domain": svc.get("local_domain", ""),
            }
            layer_buckets[layer].append(host_node)
            container_nodes[slug_l] = host_node
            node_by_key[slug_l] = slug_l
            if svc_port:
                node_by_port.setdefault(int(svc_port), slug_l)

        # ------------------------------------------------------------------
        # Build deduplicated multi-source edges BEFORE final Y layout so
        # Barycenter sorting can minimize line crossings automatically!
        # ------------------------------------------------------------------
        all_nodes_by_id: Dict[str, Dict[str, Any]] = {}
        status_by_id: Dict[str, str] = {}
        for lname, items in layer_buckets.items():
            for n in items:
                all_nodes_by_id[n["id"]] = n
                status_by_id[n["id"]] = n["status"]

        edges: List[Dict[str, Any]] = []
        seen_edges = set()
        source_counts: Dict[str, int] = {}

        def resolve_url_target(raw_url: str) -> Optional[str]:
            u = str(raw_url or "").strip().lower()
            if not u:
                return None
            m_port = re.search(r":(\d+)(?:/|$)", u)
            port_num = int(m_port.group(1)) if m_port else None
            raw_host = re.sub(r"^https?://", "", u).split("/", 1)[0].split(":", 1)[0].strip().lower()
            host_refs = {"host.docker.internal", "localhost", "127.0.0.1", settings.server_lan_ip.lower(), settings.server_ts_ip.lower()}
            if raw_host in host_refs:
                return node_by_port.get(port_num) if port_num else None
            return (
                node_by_key.get(raw_host)
                or node_by_key.get(raw_host.replace("_", "-"))
                or (node_by_port.get(port_num) if port_num else None)
            )

        def add_edge(src: str, dst: str, label: str, proto: str, speed: str = "normal", source: str = "auto", force_broken: bool = False) -> None:
            if not src or not dst or src == dst:
                return
            if src not in status_by_id or dst not in status_by_id:
                return
            key = (src, dst)
            if key in seen_edges:
                return
            seen_edges.add(key)
            broken = force_broken or status_by_id.get(src) in ("offline", "degraded") or status_by_id.get(dst) in ("offline", "degraded")
            source_counts[source] = source_counts.get(source, 0) + 1
            edges.append({
                "id": f"e{len(edges) + 1}",
                "from": src,
                "to": dst,
                "label": label[:30],
                "protocol": proto,
                "source": source,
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
        prom_id = node_by_key.get("prometheus")

        # 1. Edge -> Ingress
        if cf_id:
            add_edge("internet", cf_id, "HTTPS / Zero-Trust", "https", "fast", source="ingress")
        if router_id:
            add_edge("internet", router_id, "LAN / Tailscale", "http", "normal", source="ingress")

        # 2. Cloudflare Tunnel -> Target Modules (from routes.json)
        if cf_id:
            for route in cf_routes:
                host = str(route.get("hostname") or "").strip().lower()
                svc_url = str(route.get("service") or "").strip()
                target_id = resolve_url_target(svc_url)
                if target_id:
                    short_host = host.split(".", 1)[0] if host else target_id
                    if target_id in container_nodes and host and not container_nodes[target_id].get("public_domain"):
                        container_nodes[target_id]["public_domain"] = host
                    add_edge(cf_id, target_id, f"{short_host}.{domain}" if host else "Tunnel", "https", "fast" if target_id == aaron_id else "normal", source="cloudflare")

        # 3. Nginx Reverse Proxy -> Target Modules (from router/conf.d/projects/*.conf)
        if router_id:
            if aaron_id:
                add_edge(router_id, aaron_id, "aaron.homelab", "http", "fast", source="nginx")
            for nr in nginx_routes:
                target_id = resolve_url_target(nr.get("target_url", ""))
                if target_id:
                    dom = nr.get("domain") or target_id
                    if target_id in container_nodes and not container_nodes[target_id].get("local_domain"):
                        container_nodes[target_id]["local_domain"] = dom
                    add_edge(router_id, target_id, dom, "http", "normal", source="nginx")

        # 4. Module -> Module Dependencies (Docker env hosts, host:port refs, network aliases & labels)
        for c in containers:
            src_id = c["name"]
            targets = list(c.get("dep_targets") or [])
            if not targets and c.get("dep_hosts"):
                targets = [{"host": h, "port": None, "proto": p, "is_host_ref": False, "source": "env"} for h, p in (c.get("dep_hosts") or {}).items()]
            for t in targets:
                proto = str(t.get("proto") or "http")
                t_host = str(t.get("host") or "").lower()
                t_port = t.get("port")
                if t.get("is_host_ref"):
                    dst_id = node_by_port.get(int(t_port)) if t_port else None
                else:
                    dst_id = node_by_key.get(t_host) or node_by_key.get(t_host.replace("_", "-"))
                    if not dst_id and t_port:
                        dst_id = node_by_port.get(int(t_port))
                if dst_id:
                    lbl = f"{proto.upper()} -> {dst_id}" if len(dst_id) <= 14 else proto.upper()
                    add_edge(src_id, dst_id, lbl, proto, "fast" if proto in ("sql", "redis", "mqtt") else "normal", source=str(t.get("source") or "env"))

        # 5. Prometheus Live Scrape Targets (real exporter -> prometheus flows)
        if prom_id and self._prom_targets:
            for pt in self._prom_targets:
                target_id = node_by_key.get(pt["host"]) or node_by_key.get(pt["host"].replace("_", "-"))
                if not target_id and pt.get("port"):
                    target_id = node_by_port.get(int(pt["port"]))
                if target_id and target_id != prom_id:
                    job_lbl = f"Scrape ({pt['job']})" if pt.get("job") else "Metrics Scrape"
                    add_edge(target_id, prom_id, job_lbl, "prom", "normal", source="prometheus", force_broken=(pt.get("health") == "down"))

        # 6. MQTT & Control Plane Links
        if mosq_id:
            if "esp32-eternal" in status_by_id:
                add_edge("esp32-eternal", mosq_id, "MQTT /Eternal/#, /SysCtrl", "mqtt", "fast", source="mqtt")
            if "pt-collector" in status_by_id:
                add_edge("pt-collector", mosq_id, "MQTT company/pt/#", "mqtt", "fast", source="mqtt")
            if aaron_id:
                add_edge(mosq_id, aaron_id, f"MQTT History ({int(mqtt_rate)}/m)", "mqtt", "fast", source="mqtt")
            if nodered_id:
                add_edge(mosq_id, nodered_id, "Live IoT & Cmd", "mqtt", "fast", source="mqtt")
            if telegraf_id:
                add_edge(mosq_id, telegraf_id, "Metrics Sub", "mqtt", "normal", source="mqtt")
        if aaron_id and cf_id:
            add_edge(aaron_id, cf_id, "DNS & CF API Sync", "http", "normal", source="control")
        if kuma_id and aaron_id:
            add_edge(kuma_id, aaron_id, "Health Monitors", "http", "slow", source="control")

        # 7. Custom User-Declared Module Links (persisted in storage/config/custom_links.json)
        for cl in custom_links:
            src_c = node_by_key.get(str(cl.get("from", "")).lower()) or str(cl.get("from", ""))
            dst_c = node_by_key.get(str(cl.get("to", "")).lower()) or str(cl.get("to", ""))
            add_edge(src_c, dst_c, str(cl.get("label") or cl.get("protocol", "link")), str(cl.get("protocol") or "http"), "normal", source="custom")

        # ------------------------------------------------------------------
        # Aaron Blueprint Auto-Layout: Priority Anchors + 2-Pass Barycenter
        # Ordering + Clean Swimlane Coordinates & Port Slot Offsets
        # ------------------------------------------------------------------
        lane_specs = [
            {"id": "edge", "num": "01", "title": "EDGE & IOT", "accent": "#22d3ee", "x": 135},
            {"id": "ingress", "num": "02", "title": "INGRESS & BROKER", "accent": "#38bdf8", "x": 420},
            {"id": "orchestrator", "num": "03", "title": "AARON BRAIN & FLOWS", "accent": "#a78bfa", "x": 725},
            {"id": "data", "num": "04", "title": "DATA & METRICS", "accent": "#f59e0b", "x": 1030},
            {"id": "apps", "num": "05", "title": "APPS & SERVICES", "accent": "#10b981", "x": 1320},
        ]
        lane_order = [ls["id"] for ls in lane_specs]
        col_x = {ls["id"]: ls["x"] for ls in lane_specs}

        # Deterministic semantic anchor weights inside each lane (keeps core architecture consistent)
        anchor_rank = {
            "internet": 0, "esp32-eternal": 5, "pt-collector": 6,
            "cloudflared": 0, "homelab_router": 1, "homelab-router": 1, "homelab_dns": 2, "mosquitto": 5, "telegraf": 6,
            "aaron-core": 0, "nodered": 4, "coolify": 6,
            "postgres": 0, "mysql": 1, "redis": 2, "minio": 3, "prometheus": 5, "node-exporter": 6, "rapl-exporter": 7, "cadvisor": 8,
            "nextcloud": 0, "uptime-kuma": 7, "dozzle": 8,
        }
        in_deg: Dict[str, int] = {nid: 0 for nid in all_nodes_by_id}
        out_deg: Dict[str, int] = {nid: 0 for nid in all_nodes_by_id}
        neighbors: Dict[str, List[str]] = {nid: [] for nid in all_nodes_by_id}
        for e in edges:
            out_deg[e["from"]] = out_deg.get(e["from"], 0) + 1
            in_deg[e["to"]] = in_deg.get(e["to"], 0) + 1
            neighbors[e["from"]].append(e["to"])
            neighbors[e["to"]].append(e["from"])

        for lname in lane_order:
            layer_buckets[lname].sort(
                key=lambda n: (
                    0 if n.get("featured") else 1,
                    anchor_rank.get(n["id"].lower(), 50),
                    -(in_deg.get(n["id"], 0) + out_deg.get(n["id"], 0)),
                    n["id"].lower(),
                )
            )

        # 2-pass Barycenter ordering (forward & backward) to pull connected modules together & reduce crossings
        def _assign_ranks() -> Dict[str, float]:
            rk: Dict[str, float] = {}
            for ln in lane_order:
                for idx, item in enumerate(layer_buckets[ln]):
                    rk[item["id"]] = float(idx)
            return rk

        for sweep in (lane_order[1:], list(reversed(lane_order[:-1]))):
            ranks = _assign_ranks()
            for ln in sweep:
                items = layer_buckets[ln]
                if len(items) <= 2:
                    continue

                def _bary_key(node: Dict[str, Any]) -> tuple:
                    nid = node["id"]
                    if node.get("featured"):
                        return (-1000.0, nid)
                    # Keep explicitly anchored core infra in semantic order, sort dynamic apps/modules by neighbor barycenter
                    if nid.lower() in anchor_rank:
                        return (float(anchor_rank[nid.lower()]), nid)
                    nbr_ranks = [ranks[nb] for nb in neighbors.get(nid, []) if nb in ranks and all_nodes_by_id[nb]["layer"] != ln]
                    bary = (sum(nbr_ranks) / len(nbr_ranks)) if nbr_ranks else (20.0 + ranks.get(nid, 0.0))
                    return (bary, nid.lower())

                items.sort(key=_bary_key)

        max_col = max((len(v) for v in layer_buckets.values()), default=1)
        canvas_width = 1460
        canvas_height = max(700, max_col * 98 + 135)
        y_top = 104
        nodes: List[Dict[str, Any]] = []
        node_pos: Dict[str, tuple[int, int]] = {}
        lanes_meta: List[Dict[str, Any]] = []

        for ls in lane_specs:
            ln = ls["id"]
            items = layer_buckets[ln]
            x = col_x[ln]
            lanes_meta.append({
                "id": ln,
                "num": ls["num"],
                "title": ls["title"],
                "accent": ls["accent"],
                "x": x,
                "width": 236 if ln == "orchestrator" else 222,
                "count": len(items),
            })
            count = len(items)
            if count == 0:
                continue
            step = max(92, min(144, (canvas_height - 150) // max(1, count)))
            total_span = (count - 1) * step
            start_y = max(y_top, (canvas_height + 30 - total_span) // 2)
            for idx, node in enumerate(items):
                node["x"] = x
                node["y"] = start_y + idx * step
                node["in_count"] = in_deg.get(node["id"], 0)
                node["out_count"] = out_deg.get(node["id"], 0)
                nodes.append(node)
                node_pos[node["id"]] = (node["x"], node["y"])

        # Allocate clean non-overlapping socket offsets (src_offset, dst_offset) per edge
        out_groups: Dict[str, List[Dict[str, Any]]] = {}
        in_groups: Dict[str, List[Dict[str, Any]]] = {}
        for e in edges:
            out_groups.setdefault(e["from"], []).append(e)
            in_groups.setdefault(e["to"], []).append(e)

        for nid, group in out_groups.items():
            group.sort(key=lambda e: node_pos.get(e["to"], (0, 0))[1])
            n_g = len(group)
            for i, e in enumerate(group):
                e["src_offset"] = round(((i - (n_g - 1) / 2.0) * min(10.0, 34.0 / max(1, n_g))), 1) if n_g > 1 else 0.0

        for nid, group in in_groups.items():
            group.sort(key=lambda e: node_pos.get(e["from"], (0, 0))[1])
            n_g = len(group)
            for i, e in enumerate(group):
                e["dst_offset"] = round(((i - (n_g - 1) / 2.0) * min(10.0, 34.0 / max(1, n_g))), 1) if n_g > 1 else 0.0

        return {
            "mode": "live",
            "live_docker": True,
            "style": "aaron-blueprint",
            "canvas": {"width": canvas_width, "height": canvas_height},
            "lanes": lanes_meta,
            "nodes": nodes,
            "edges": edges,
            "discovery_sources": source_counts,
            "stats": {
                "total_services": len(services),
                "online_services": sum(1 for s in services if s.get("status") == "online"),
                "docker_total": len(containers),
                "docker_running": sum(1 for c in containers if c.get("state") == "running"),
                "docker_unhealthy": sum(1 for c in containers if self._container_status(c) in ("degraded", "offline")),
                "mqtt_per_min": mqtt_rate,
                "mqtt_connected": self.mqtt_hub.connected,
                "prom_targets": len(self._prom_targets),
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

        # Compute clean socket offsets & node degrees for compact mode too
        node_pos_c = {n["id"]: (n["x"], n["y"]) for n in nodes}
        in_c: Dict[str, int] = {n["id"]: 0 for n in nodes}
        out_c: Dict[str, int] = {n["id"]: 0 for n in nodes}
        og_c: Dict[str, List[Dict[str, Any]]] = {}
        ig_c: Dict[str, List[Dict[str, Any]]] = {}
        for e in edges:
            out_c[e["from"]] = out_c.get(e["from"], 0) + 1
            in_c[e["to"]] = in_c.get(e["to"], 0) + 1
            og_c.setdefault(e["from"], []).append(e)
            ig_c.setdefault(e["to"], []).append(e)
        for n in nodes:
            n["in_count"] = in_c.get(n["id"], 0)
            n["out_count"] = out_c.get(n["id"], 0)
        for _, grp in og_c.items():
            grp.sort(key=lambda e: node_pos_c.get(e["to"], (0, 0))[1])
            for i, e in enumerate(grp):
                e["src_offset"] = round(((i - (len(grp) - 1) / 2.0) * min(10.0, 32.0 / max(1, len(grp)))), 1) if len(grp) > 1 else 0.0
        for _, grp in ig_c.items():
            grp.sort(key=lambda e: node_pos_c.get(e["from"], (0, 0))[1])
            for i, e in enumerate(grp):
                e["dst_offset"] = round(((i - (len(grp) - 1) / 2.0) * min(10.0, 32.0 / max(1, len(grp)))), 1) if len(grp) > 1 else 0.0

        compact_lanes = [
            {"id": "edge", "num": "01", "title": "EDGE & IOT", "accent": "#22d3ee", "x": 105, "width": 200, "count": 3},
            {"id": "ingress", "num": "02", "title": "INGRESS & BROKER", "accent": "#38bdf8", "x": 365, "width": 204, "count": 4},
            {"id": "orchestrator", "num": "03", "title": "AARON BRAIN & FLOWS", "accent": "#a78bfa", "x": 670, "width": 224, "count": 2},
            {"id": "data", "num": "04", "title": "DATA & METRICS", "accent": "#f59e0b", "x": 965, "width": 204, "count": 5},
            {"id": "apps", "num": "05", "title": "APPS & SERVICES", "accent": "#10b981", "x": 1225, "width": 200, "count": 5},
        ]

        return {
            "mode": "compact",
            "live_docker": live_available,
            "style": "aaron-blueprint",
            "canvas": {"width": 1340, "height": 700},
            "lanes": compact_lanes,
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
