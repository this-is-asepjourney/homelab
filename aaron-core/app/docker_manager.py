import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List

import httpx

from .config import settings

logger = logging.getLogger("aaron.docker")

ALLOWED_ACTIONS = {"start", "stop", "restart"}
SAFE_CID_RE = re.compile(r"^[a-zA-Z0-9_.-]{2,128}$")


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
