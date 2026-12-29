import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx

from .config import settings

logger = logging.getLogger("aaron.docker")

ALLOWED_ACTIONS = {"start", "stop", "restart"}
SAFE_CID_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,128}$")

_DEP_ENV_PROTO: Dict[str, str] = {
    "POSTGRES_HOST": "sql",
    "PGHOST": "sql",
    "MYSQL_HOST": "sql",
    "DB_HOST": "sql",
    "DATABASE_URL": "sql",
    "REDIS_HOST": "redis",
    "REDIS_URL": "redis",
    "MQTT_BROKER_HOST": "mqtt",
    "MQTT_HOST": "mqtt",
    "MINIO_ENDPOINT": "s3",
    "S3_ENDPOINT": "s3",
    "PROMETHEUS_URL": "prom",
    "AARON_CORE_URL": "http",
    "NODERED_URL": "http",
}
_SECRET_KEY_TOKENS = (
    "PASS", "SECRET", "TOKEN", "KEY", "AUTH", "CRED", "SALT", "CERT",
    "COOKIE", "JWT", "SIGN", "HASH", "ORIGIN", "CORS", "DOMAIN", "USER", "EMAIL",
)
_LOCAL_HOST_ALIAS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
_IGNORED_HOSTS = {"", "localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal", "::1"}
_WATCH_ACTIONS = {"start", "stop", "die", "destroy", "create", "restart", "health_status", "rename", "connect", "disconnect"}


def _infer_proto_from_key_or_url(key: str, val: str, port: Optional[int]) -> str:
    k = key.upper()
    v = val.lower()
    if any(t in k for t in ("POSTGRES", "PG_", "PGHOST", "MYSQL", "MARIADB", "TIMESCALE", "MONGO", "DB_", "DATABASE", "SQL")) or v.startswith(("postgres", "mysql", "mariadb", "mongodb")):
        return "sql"
    if "REDIS" in k or v.startswith("redis://") or port == 6379:
        return "redis"
    if any(t in k for t in ("MQTT", "BROKER", "AMQP", "RABBIT", "NATS")) or v.startswith(("mqtt://", "amqp://")) or port in (1883, 8883, 5672):
        return "mqtt"
    if any(t in k for t in ("MINIO", "S3_", "AWS_ENDPOINT", "STORAGE_ENDPOINT")) or port in (9000, 9001):
        return "s3"
    if any(t in k for t in ("PROMETHEUS", "EXPORTER", "OTEL", "METRICS")) or port in (9090, 9100, 9112, 9273):
        return "prom"
    if v.startswith("https://"):
        return "https"
    return "http"


def _parse_host_port(raw_val: str) -> tuple[str, Optional[int]]:
    val = raw_val.strip()
    if not val or val.startswith("$") or " " in val:
        return "", None
    if "://" in val:
        try:
            u = urlparse(val)
            return (u.hostname or "").strip().lower(), u.port
        except Exception:
            return "", None
    if "@" in val:
        val = val.rsplit("@", 1)[-1]
    host_part = val.split("/", 1)[0].strip()
    if ":" in host_part:
        h, p_str = host_part.rsplit(":", 1)
        try:
            return h.strip().lower(), int(p_str)
        except ValueError:
            return h.strip().lower(), None
    return host_part.lower(), None


def _extract_dep_hosts(env_list: List[str]) -> Dict[str, str]:
    """Extract ONLY dependency hostnames and protocol tags from container env (never secrets)."""
    deps: Dict[str, str] = {}
    for entry in env_list or []:
        if "=" not in entry:
            continue
        key, raw_val = entry.split("=", 1)
        k_clean = key.strip()
        k_up = k_clean.upper()
        if any(tok in k_up for tok in _SECRET_KEY_TOKENS):
            continue
        proto = _DEP_ENV_PROTO.get(k_clean)
        if not proto:
            if not k_up.endswith(("_HOST", "_URL", "_URI", "_ENDPOINT", "_BROKER", "_SERVER")):
                continue
            host, port = _parse_host_port(raw_val)
            if not host or host in _IGNORED_HOSTS:
                continue
            proto = _infer_proto_from_key_or_url(k_clean, raw_val, port)
        else:
            host, _ = _parse_host_port(raw_val)
            if not host or host in _IGNORED_HOSTS:
                continue
        deps[host] = proto
    return deps


def _extract_dep_targets(env_list: List[str], labels: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Extract rich dependency targets (host + port + proto) from env vars and explicit aaron.connects_to labels."""
    targets: List[Dict[str, Any]] = []
    seen = set()
    host_ips = {settings.server_lan_ip.strip().lower(), settings.server_ts_ip.strip().lower()}

    for entry in env_list or []:
        if "=" not in entry:
            continue
        key, raw_val = entry.split("=", 1)
        k_clean = key.strip()
        k_up = k_clean.upper()
        if any(tok in k_up for tok in _SECRET_KEY_TOKENS):
            continue
        known_proto = _DEP_ENV_PROTO.get(k_clean)
        if not known_proto and not k_up.endswith(("_HOST", "_URL", "_URI", "_ENDPOINT", "_BROKER", "_SERVER")):
            continue
        host, port = _parse_host_port(raw_val)
        if not host:
            continue
        proto = known_proto or _infer_proto_from_key_or_url(k_clean, raw_val, port)
        # Allow host.docker.internal / LAN IP / Tailscale IP ONLY when an explicit port is present
        is_host_ref = host in _LOCAL_HOST_ALIAS or host in host_ips
        if is_host_ref and not port:
            continue
        sig = (host, port, proto)
        if sig in seen:
            continue
        seen.add(sig)
        targets.append({
            "host": host,
            "port": port,
            "proto": proto,
            "is_host_ref": is_host_ref,
            "source": "env:port" if is_host_ref else "env",
        })

    # Explicit Docker label: aaron.connects_to="postgres:sql,redis:redis,tio-api:http"
    if labels:
        raw_lbl = str(labels.get("aaron.connects_to") or "").strip()
        if raw_lbl:
            for item in raw_lbl.split(","):
                tok = item.strip()
                if not tok:
                    continue
                if ":" in tok:
                    h, pr = tok.split(":", 1)
                else:
                    h, pr = tok, "http"
                h = h.strip().lower()
                pr = pr.strip().lower() or "http"
                if h and (h, None, pr) not in seen:
                    seen.add((h, None, pr))
                    targets.append({"host": h, "port": None, "proto": pr, "is_host_ref": False, "source": "label"})
    return targets


class AaronDockerManager:
    """Zero-dependency Docker Engine HTTP API client (Unix socket or TCP docker-socket-proxy)."""

    def __init__(self, db_manager) -> None:
        self.db = db_manager

    def _make_client(self, timeout: float = 8.0) -> httpx.AsyncClient:
        if settings.docker_host:
            base = settings.docker_host.rstrip("/")
            if not base.startswith(("http://", "https://")):
                base = "http://" + base
            return httpx.AsyncClient(base_url=base, timeout=timeout)
        sock = Path(settings.docker_socket)
        if os.name == "nt" or not sock.exists():
            raise RuntimeError(f"Docker socket tidak tersedia ({settings.docker_socket}).")
        transport = httpx.AsyncHTTPTransport(uds=str(sock))
        return httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=timeout)

    async def list_containers(self) -> Dict[str, Any]:
        try:
            async with self._make_client() as client:
                resp = await client.get("/containers/json?all=true")
                resp.raise_for_status()
                raw_list = resp.json()
        except Exception as exc:
            return {"status": "unavailable", "error": str(exc), "containers": []}

        containers: List[Dict[str, Any]] = []
        for c in raw_list:
            names = [n.lstrip("/") for n in (c.get("Names") or [])]
            ports = []
            for p in (c.get("Ports") or []):
                if p.get("PublicPort"):
                    ports.append(f"{p.get('PublicPort')}->{p.get('PrivatePort')}/{p.get('Type', 'tcp')}")
                elif p.get("PrivatePort"):
                    ports.append(f"{p.get('PrivatePort')}/{p.get('Type', 'tcp')}")
            containers.append({
                "id": str(c.get("Id", ""))[:12],
                "name": names[0] if names else str(c.get("Id", ""))[:12],
                "image": c.get("Image", ""),
                "state": c.get("State", "unknown"),
                "status": c.get("Status", ""),
                "ports": ", ".join(ports[:4]),
            })
        containers.sort(key=lambda x: x["name"])
        return {
            "status": "online",
            "total": len(containers),
            "running": sum(1 for c in containers if c["state"] == "running"),
            "containers": containers,
        }

    async def container_action(self, container_id: str, action: str) -> Dict[str, Any]:
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"Aksi tidak valid: {action}")
        if not SAFE_CID_RE.match(container_id):
            raise ValueError("Container ID/nama tidak valid.")
        if container_id in ("aaron-core",) and action == "stop":
            raise ValueError("Tidak disarankan menghentikan aaron-core dari UI sendiri.")

        async with self._make_client(timeout=20.0) as client:
            resp = await client.post(f"/containers/{container_id}/{action}")
            if resp.status_code not in (204, 304, 200):
                raise RuntimeError(f"Docker API HTTP {resp.status_code}: {resp.text[:200]}")

        self.db.record_event("action", "docker-manager", f"container_{action}", f"Container '{container_id}' -> {action}")
        return {"ok": True, "container": container_id, "action": action}

    async def container_logs(self, container_id: str, tail: int = 100) -> Dict[str, Any]:
        if not SAFE_CID_RE.match(container_id):
            raise ValueError("Container ID/nama tidak valid.")
        n = max(10, min(tail, 500))
        async with self._make_client(timeout=10.0) as client:
            resp = await client.get(f"/containers/{container_id}/logs?stdout=true&stderr=true&tail={n}&timestamps=true")
            resp.raise_for_status()
            raw = resp.content

        # Strip Docker 8-byte multiplexed stream headers if present
        lines: List[str] = []
        idx = 0
        if len(raw) >= 8 and raw[0] in (1, 2) and raw[1:4] == b"\x00\x00\x00":
            while idx + 8 <= len(raw):
                size = int.from_bytes(raw[idx + 4 : idx + 8], "big")
                chunk = raw[idx + 8 : idx + 8 + size]
                lines.append(chunk.decode("utf-8", errors="replace").rstrip("\r\n"))
                idx += 8 + size
        else:
            lines = raw.decode("utf-8", errors="replace").splitlines()

        return {"ok": True, "container": container_id, "tail": n, "lines": lines[-n:]}

    async def exec_in_container(self, container_id: str, cmd: List[str], timeout: float = 15.0) -> Dict[str, Any]:
        """Run a command inside a running Docker container via Docker Engine /exec API."""
        if not SAFE_CID_RE.match(container_id):
            raise ValueError("Container ID/nama tidak valid.")
        if not cmd:
            raise ValueError("Command tidak boleh kosong.")
        async with self._make_client(timeout=timeout) as client:
            create_resp = await client.post(
                f"/containers/{container_id}/exec",
                json={"AttachStdout": True, "AttachStderr": True, "Cmd": cmd},
            )
            if create_resp.status_code not in (200, 201):
                raise RuntimeError(f"Docker exec create HTTP {create_resp.status_code}: {create_resp.text[:200]}")
            exec_id = create_resp.json().get("Id")
            start_resp = await client.post(
                f"/exec/{exec_id}/start",
                json={"Detach": False, "Tty": False},
            )
            if start_resp.status_code not in (200, 204):
                raise RuntimeError(f"Docker exec start HTTP {start_resp.status_code}: {start_resp.text[:200]}")
            raw = start_resp.content
            lines: List[str] = []
            idx = 0
            if len(raw) >= 8 and raw[0] in (1, 2) and raw[1:4] == b"\x00\x00\x00":
                while idx + 8 <= len(raw):
                    size = int.from_bytes(raw[idx + 4 : idx + 8], "big")
                    chunk = raw[idx + 8 : idx + 8 + size]
                    lines.append(chunk.decode("utf-8", errors="replace").rstrip("\r\n"))
                    idx += 8 + size
            else:
                lines = raw.decode("utf-8", errors="replace").splitlines()

            insp = await client.get(f"/exec/{exec_id}/json")
            exit_code = int((insp.json() if insp.status_code == 200 else {}).get("ExitCode", 0))
            return {
                "ok": exit_code == 0,
                "exit_code": exit_code,
                "container": container_id,
                "output": "\n".join(lines).strip(),
            }

    async def reload_nginx(self, container_name: Optional[str] = None) -> Dict[str, Any]:
        """Validate Nginx config (nginx -t) and gracefully reload homelab_router."""
        target = container_name or settings.router_container_name
        try:
            res = await self.exec_in_container(target, ["sh", "-c", "nginx -t && nginx -s reload"], timeout=12.0)
            if res["ok"]:
                self.db.record_event("action", "router-sync", "nginx_reloaded", f"Nginx ({target}) di-reload otomatis")
            return res
        except Exception as exc:
            return {"ok": False, "container": target, "error": str(exc)}

    async def system_df(self) -> Dict[str, Any]:
        """Inspect Docker disk usage & reclaimable space via /system/df (non-destructive)."""
        try:
            async with self._make_client(timeout=10.0) as client:
                resp = await client.get("/system/df")
                resp.raise_for_status()
                raw = resp.json()
        except Exception as exc:
            return {"available": False, "error": str(exc)}

        images = raw.get("Images") or []
        containers = raw.get("Containers") or []
        volumes = raw.get("Volumes") or []
        build_cache = raw.get("BuildCache") or []

        dangling_img_bytes = sum(int(i.get("Size") or 0) for i in images if int(i.get("Containers") or 0) == 0)
        dangling_img_count = sum(1 for i in images if int(i.get("Containers") or 0) == 0)
        total_img_bytes = sum(int(i.get("Size") or 0) for i in images)

        exited_containers = [c for c in containers if str(c.get("State") or "").lower() in ("exited", "dead", "created")]
        exited_bytes = sum(int(c.get("SizeRw") or 0) for c in exited_containers)

        unused_vols = [v for v in volumes if int((v.get("UsageData") or {}).get("RefCount") or 0) == 0]
        unused_vol_bytes = sum(int((v.get("UsageData") or {}).get("Size") or 0) for v in unused_vols)

        reclaim_cache_bytes = sum(int(b.get("Size") or 0) for b in build_cache if not b.get("InUse"))
        total_reclaimable = dangling_img_bytes + exited_bytes + reclaim_cache_bytes

        return {
            "available": True,
            "images_total": len(images),
            "images_unused": dangling_img_count,
            "images_total_bytes": total_img_bytes,
            "images_reclaimable_bytes": dangling_img_bytes,
            "containers_total": len(containers),
            "containers_exited": len(exited_containers),
            "containers_reclaimable_bytes": exited_bytes,
            "volumes_total": len(volumes),
            "volumes_unused": len(unused_vols),
            "volumes_unused_bytes": unused_vol_bytes,
            "build_cache_count": len(build_cache),
            "build_cache_reclaimable_bytes": reclaim_cache_bytes,
            "total_reclaimable_bytes": total_reclaimable,
        }

    async def inspect_container_health_details(self) -> Dict[str, Any]:
        """Inspect restart counts, OOMKilled flags, and unhealthy/restarting containers."""
        try:
            async with self._make_client(timeout=10.0) as client:
                resp = await client.get("/containers/json?all=true")
                resp.raise_for_status()
                raw_list = resp.json()
                sem = asyncio.Semaphore(6)
                details: List[Dict[str, Any]] = []

                async def _one(c: Dict[str, Any]) -> None:
                    cid = str(c.get("Id") or "")
                    names = [n.lstrip("/") for n in (c.get("Names") or [])]
                    name = names[0] if names else cid[:12]
                    state = str(c.get("State") or "unknown").lower()
                    status_txt = str(c.get("Status") or "")
                    item = {
                        "id": cid[:12],
                        "name": name,
                        "image": str(c.get("Image") or ""),
                        "state": state,
                        "status": status_txt,
                        "restart_count": 0,
                        "oom_killed": False,
                        "health": "healthy" if "(healthy)" in status_txt.lower() else ("unhealthy" if "(unhealthy)" in status_txt.lower() else ""),
                        "mem_limit_mb": None,
                    }
                    async with sem:
                        try:
                            ir = await client.get(f"/containers/{cid}/json")
                            if ir.status_code == 200:
                                info = ir.json()
                                st = info.get("State") or {}
                                item["restart_count"] = int(info.get("RestartCount") or 0)
                                item["oom_killed"] = bool(st.get("OOMKilled", False))
                                h = (st.get("Health") or {}).get("Status")
                                if h:
                                    item["health"] = str(h).lower()
                                mem_lim = int((info.get("HostConfig") or {}).get("Memory") or 0)
                                if mem_lim > 0:
                                    item["mem_limit_mb"] = round(mem_lim / (1024 * 1024), 1)
                        except Exception:
                            pass
                    details.append(item)

                await asyncio.gather(*(_one(c) for c in raw_list[:45]))
        except Exception as exc:
            return {"available": False, "error": str(exc), "containers": []}

        details.sort(key=lambda x: x["name"])
        return {
            "available": True,
            "containers": details,
            "unhealthy": [c for c in details if c["health"] == "unhealthy" or c["state"] == "restarting"],
            "crash_looping": [c for c in details if c["restart_count"] >= 3 or c["state"] == "restarting"],
            "oom_killed": [c for c in details if c["oom_killed"]],
            "exited": [c for c in details if c["state"] in ("exited", "dead") and not c["name"].endswith("-init")],
        }

    async def prune_safe(self, target: str = "images", actor: str = "system") -> Dict[str, Any]:
        """Safely reclaim Docker waste (dangling images, exited containers, or build cache). NEVER prunes volumes."""
        if target not in ("images", "containers", "build_cache"):
            raise ValueError("Target prune harus 'images', 'containers', atau 'build_cache'.")
        endpoint_map = {
            "images": "/images/prune?filters=%7B%22dangling%22%3A%5B%22true%22%5D%7D",
            "containers": "/containers/prune",
            "build_cache": "/build/prune",
        }
        async with self._make_client(timeout=30.0) as client:
            resp = await client.post(endpoint_map[target])
            if resp.status_code not in (200, 204):
                raise RuntimeError(f"Docker prune HTTP {resp.status_code}: {resp.text[:200]}")
            body = resp.json() if resp.content else {}
        reclaimed = int(body.get("SpaceReclaimed") or 0)
        self.db.record_event(
            "action",
            "efficiency-engine",
            f"docker_prune_{target}",
            f"Docker prune ({target}) selesai • ruang dibebaskan: {round(reclaimed / (1024*1024), 2)} MB",
            details={"target": target, "space_reclaimed": reclaimed},
            actor=actor,
        )
        return {"ok": True, "target": target, "space_reclaimed_bytes": reclaimed, "details": body}

    async def stream_container_logs(self, container_id: str, tail: int = 60):
        """Yield live log lines as SSE events from Docker container logs?follow=true."""
        if not SAFE_CID_RE.match(container_id):
            yield f"event: error\ndata: {json.dumps({'detail': 'Container ID tidak valid'})}\n\n"
            return
        n = max(10, min(tail, 300))
        try:
            async with self._make_client(timeout=None) as client:
                url = f"/containers/{container_id}/logs?stdout=true&stderr=true&follow=true&tail={n}&timestamps=true"
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        yield f"event: error\ndata: {json.dumps({'detail': f'HTTP {resp.status_code}'})}\n\n"
                        return
                    yield f"event: connected\ndata: {json.dumps({'container': container_id})}\n\n"
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        buf.extend(chunk)
                        # Handle Docker multiplexed stream (8-byte header) or raw text lines
                        while len(buf) >= 8 and buf[0] in (1, 2) and buf[1:4] == b"\x00\x00\x00":
                            frame_len = int.from_bytes(buf[4:8], "big")
                            if len(buf) < 8 + frame_len:
                                break
                            payload = bytes(buf[8 : 8 + frame_len]).decode("utf-8", errors="replace").rstrip("\r\n")
                            del buf[: 8 + frame_len]
                            for ln in payload.splitlines():
                                yield f"event: log\ndata: {json.dumps({'line': ln}, ensure_ascii=False)}\n\n"
                        if buf and not (buf[0] in (1, 2) and (len(buf) < 4 or buf[1:4] == b"\x00\x00\x00")):
                            while b"\n" in buf:
                                idx = buf.index(b"\n")
                                ln = bytes(buf[:idx]).decode("utf-8", errors="replace").rstrip("\r")
                                del buf[: idx + 1]
                                yield f"event: log\ndata: {json.dumps({'line': ln}, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            return
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'detail': str(exc)})}\n\n"

    async def inspect_runtime_graph(self) -> Dict[str, Any]:
        """Inspect live Docker containers and extract safe dependency metadata for dynamic topology."""
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            async with self._make_client(timeout=8.0) as client:
                resp = await client.get("/containers/json?all=true")
                resp.raise_for_status()
                raw_list = resp.json()
        except Exception as exc:
            return {"available": False, "error": str(exc), "containers": [], "running": 0, "total": 0, "detected_at": now_iso}

        filtered: List[Dict[str, Any]] = []
        for c in raw_list:
            names = [n.lstrip("/") for n in (c.get("Names") or [])]
            name = names[0] if names else str(c.get("Id", ""))[:12]
            state = str(c.get("State") or "unknown").lower()
            status_text = str(c.get("Status") or "")
            # Skip one-shot init containers that exited cleanly
            if name.endswith("-init") and state == "exited" and "Exited (0)" in status_text:
                continue
            filtered.append(c)

        sem = asyncio.Semaphore(3)
        inspect_targets = [c for c in filtered if str(c.get("State") or "").lower() in ("running", "restarting")][:35]
        inspected_map: Dict[str, Dict[str, Any]] = {}

        async def _inspect_one(client: httpx.AsyncClient, cid: str) -> None:
            async with sem:
                try:
                    ir = await client.get(f"/containers/{cid}/json")
                    if ir.status_code == 200:
                        inspected_map[cid] = ir.json()
                except Exception:
                    pass

        if inspect_targets:
            async with self._make_client(timeout=8.0) as client:
                await asyncio.gather(*(_inspect_one(client, str(c.get("Id", ""))) for c in inspect_targets))

        containers: List[Dict[str, Any]] = []
        for c in filtered:
            cid_full = str(c.get("Id", ""))
            cid = cid_full[:12]
            names = [n.lstrip("/") for n in (c.get("Names") or [])]
            name = names[0] if names else cid
            state = str(c.get("State") or "unknown").lower()
            status_text = str(c.get("Status") or "")
            labels = dict(c.get("Labels") or {})
            pub_ports: List[int] = []
            port_labels: List[str] = []
            for p in (c.get("Ports") or []):
                pub = p.get("PublicPort")
                priv = p.get("PrivatePort")
                ptype = p.get("Type", "tcp")
                if pub:
                    if int(pub) not in pub_ports:
                        pub_ports.append(int(pub))
                    port_labels.append(f"{pub}->{priv}/{ptype}")
                elif priv:
                    port_labels.append(f"{priv}/{ptype}")

            health = ""
            if "(healthy)" in status_text.lower():
                health = "healthy"
            elif "(unhealthy)" in status_text.lower():
                health = "unhealthy"
            elif "health: starting" in status_text.lower():
                health = "starting"

            detail = inspected_map.get(cid_full) or {}
            network_aliases: List[str] = []
            dep_targets: List[Dict[str, Any]] = []
            if detail:
                d_state = detail.get("State") or {}
                d_health = (d_state.get("Health") or {}).get("Status")
                if d_health:
                    health = str(d_health).lower()
                net_map = ((detail.get("NetworkSettings") or {}).get("Networks") or {})
                networks = sorted(net_map.keys())
                for net_info in net_map.values():
                    for al in (net_info.get("Aliases") or []):
                        al_s = str(al).strip().lower()
                        if al_s and len(al_s) <= 64 and al_s != cid and al_s not in network_aliases:
                            network_aliases.append(al_s)
                d_labels = (detail.get("Config") or {}).get("Labels") or {}
                if d_labels:
                    labels.update(d_labels)
                env_list = (detail.get("Config") or {}).get("Env") or []
                dep_hosts = _extract_dep_hosts(env_list)
                dep_targets = _extract_dep_targets(env_list, labels)
            else:
                net_map = ((c.get("NetworkSettings") or {}).get("Networks") or {})
                networks = sorted(net_map.keys())
                dep_hosts = {}
                dep_targets = _extract_dep_targets([], labels)

            containers.append({
                "id": cid,
                "name": name,
                "image": str(c.get("Image") or ""),
                "state": state,
                "status": status_text,
                "health": health,
                "public_ports": sorted(pub_ports),
                "ports": ", ".join(port_labels[:4]),
                "networks": networks,
                "network_aliases": network_aliases,
                "project": str(labels.get("com.docker.compose.project") or ""),
                "service": str(labels.get("com.docker.compose.service") or ""),
                "aaron_layer": str(labels.get("aaron.layer") or "").strip().lower(),
                "dep_hosts": dep_hosts,
                "dep_targets": dep_targets,
            })

        containers.sort(key=lambda x: x["name"])
        return {
            "available": True,
            "containers": containers,
            "running": sum(1 for c in containers if c["state"] == "running"),
            "total": len(containers),
            "detected_at": now_iso,
        }

    async def watch_events(self, on_change: Callable[[str], Awaitable[None]]) -> None:
        """Stream Docker container & network events with storm protection (4s debounce + 12s min cooldown)."""
        filters_q = quote(json.dumps({"type": ["container", "network"]}))
        debounce_task: Optional[asyncio.Task] = None
        last_summary: str = ""
        last_fired_mono: float = 0.0
        min_interval = settings.docker_event_min_interval_sec
        backoff = 5

        async def _debounced_fire() -> None:
            nonlocal last_fired_mono
            try:
                await asyncio.sleep(4.0)
                elapsed = asyncio.get_running_loop().time() - last_fired_mono
                if last_fired_mono > 0 and elapsed < min_interval:
                    await asyncio.sleep(min_interval - elapsed)
                last_fired_mono = asyncio.get_running_loop().time()
                await on_change(last_summary)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("Docker event callback error: %s", exc)

        while True:
            try:
                sock = Path(settings.docker_socket)
                if not settings.docker_host and (os.name == "nt" or not sock.exists()):
                    await asyncio.sleep(30)
                    continue

                async with self._make_client(timeout=None) as client:
                    async with client.stream("GET", f"/events?filters={filters_q}") as resp:
                        resp.raise_for_status()
                        backoff = 5
                        async for line in resp.aiter_lines():
                            if not line:
                                continue
                            try:
                                ev = json.loads(line)
                            except Exception:
                                continue
                            action = str(ev.get("Action") or "").split(":", 1)[0].strip()
                            if action not in _WATCH_ACTIONS:
                                continue
                            attrs = (ev.get("Actor") or {}).get("Attributes") or {}
                            cname = str(attrs.get("name") or str(ev.get("id", ""))[:12])
                            last_summary = f"{cname}:{action}"
                            if debounce_task and not debounce_task.done():
                                debounce_task.cancel()
                            debounce_task = asyncio.create_task(_debounced_fire())
            except asyncio.CancelledError:
                if debounce_task and not debounce_task.done():
                    debounce_task.cancel()
                raise
            except Exception as exc:
                logger.debug("Docker event stream reconnecting in %ss: %s", backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(30, backoff * 2)
