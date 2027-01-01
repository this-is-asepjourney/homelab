#!/usr/bin/env python3
"""Build and sync Uptime Kuma monitors strictly from local IP + Docker container names."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LEGACY_PREFIXES = (
    "[public] ",
    "[db] ",
    "[core] ",
    "[app] ",
    "[iot] ",
    "[obs] ",
    "[ingress] ",
    "[storage] ",
)

SKIP_NAMES = {"uptime-kuma"}

PREFERRED_CONTAINER_PORTS: Dict[str, int] = {
    "minio": 9000,
    "syncthing": 8384,
    "homelab_router": 80,
    "homelab-router": 80,
}

TCP_PORTS = {53, 1883, 3306, 5432, 6379, 8883}
TCP_NAME_RE = re.compile(r"(postgres|mysql|mariadb|redis|mosquitto|dns)", re.IGNORECASE)

HEALTH_PATHS: Dict[str, str] = {
    "aaron-core": "/api/health",
    "perbaikan-iot": "/api/health",
    "nextcloud": "/status.php",
    "minio": "/minio/health/live",
    "nodered": "/api/dash/health",
    "prometheus": "/-/healthy",
    "cadvisor": "/healthz",
    "syncthing": "/rest/noauth/health",
    "telegraf": "/metrics",
}

KNOWN_INTERNAL_PORTS: Dict[str, int] = {
    "redis": 6379,
    "node-exporter": 9100,
    "rapl-exporter": 9112,
}


def load_containers(inspect_file: Optional[str]) -> List[Dict[str, Any]]:
    if inspect_file:
        data = json.loads(Path(inspect_file).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []

    ps_out = subprocess.check_output(["docker", "ps", "-a", "-q"], text=True).strip()
    ids = [line.strip() for line in ps_out.splitlines() if line.strip()]
    if not ids:
        return []
    insp_out = subprocess.check_output(["docker", "inspect", *ids], text=True)
    data = json.loads(insp_out)
    return data if isinstance(data, list) else []


def extract_tcp_bindings(container: Dict[str, Any]) -> List[Tuple[int, int]]:
    """Return list of (container_port, host_port) TCP bindings.

    Reads HostConfig.PortBindings first so stopped containers (e.g. nextcloud)
    are still discovered accurately, then falls back to NetworkSettings.Ports.
    """
    bindings: List[Tuple[int, int]] = []
    seen: set[Tuple[int, int]] = set()

    def _collect(port_map: Optional[Dict[str, Any]]) -> None:
        if not isinstance(port_map, dict):
            return
        for key, items in port_map.items():
            if not key.endswith("/tcp") or not isinstance(items, list):
                continue
            try:
                c_port = int(key.split("/", 1)[0])
            except ValueError:
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                hp_raw = str(item.get("HostPort") or "").strip()
                if not hp_raw.isdigit():
                    continue
                h_port = int(hp_raw)
                pair = (c_port, h_port)
                if pair not in seen:
                    seen.add(pair)
                    bindings.append(pair)

    _collect((container.get("HostConfig") or {}).get("PortBindings"))
    if not bindings:
        _collect((container.get("NetworkSettings") or {}).get("Ports"))
    return bindings


def extract_container_bridge_ip(container: Dict[str, Any]) -> str:
    networks = (container.get("NetworkSettings") or {}).get("Networks") or {}
    if isinstance(networks, dict):
        if isinstance(networks.get("homelab"), dict):
            ip = str(networks["homelab"].get("IPAddress") or "").strip()
            if ip:
                return ip
        for net_info in networks.values():
            if isinstance(net_info, dict):
                ip = str(net_info.get("IPAddress") or "").strip()
                if ip:
                    return ip
    return ""


def choose_primary_binding(name: str, bindings: List[Tuple[int, int]]) -> Tuple[int, int]:
    pref = PREFERRED_CONTAINER_PORTS.get(name)
    if pref is not None:
        for c_port, h_port in bindings:
            if c_port == pref:
                return c_port, h_port
    return sorted(bindings, key=lambda p: (p[0], p[1]))[0]


def should_skip_container(name: str, container: Dict[str, Any]) -> Optional[str]:
    if not name:
        return "nama kosong"
    if name in SKIP_NAMES:
        return "Uptime Kuma sendiri"
    if name.endswith("-init"):
        return "container one-shot (*-init)"
    rp = ((container.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or ""
    if str(rp).strip().lower() == "no":
        return "restart policy 'no' (one-shot)"
    return None


def build_monitor_spec(
    name: str,
    target_ip: str,
    container_port: int,
    target_port: int,
    state_status: str,
) -> Dict[str, Any]:
    is_tcp = (container_port in TCP_PORTS) or (target_port in TCP_PORTS) or bool(TCP_NAME_RE.search(name))
    if is_tcp:
        return {
            "name": name,
            "type": "port",
            "hostname": target_ip,
            "port": target_port,
            "interval": 60,
            "state": state_status,
        }

    path = HEALTH_PATHS.get(name, "/")
    accepted = ["200-299"] if name in HEALTH_PATHS else ["200-399"]
    return {
        "name": name,
        "type": "http",
        "url": f"http://{target_ip}:{target_port}{path}",
        "interval": 60,
        "accepted_statuscodes": accepted,
        "state": state_status,
    }


def discover_monitors(
    containers: List[Dict[str, Any]],
    local_ip: str,
    include_internal: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    monitors: List[Dict[str, Any]] = []
    skipped: List[Tuple[str, str]] = []

    for c in containers:
        name = str(c.get("Name") or "").lstrip("/").strip()
        state_status = str((c.get("State") or {}).get("Status") or "unknown").lower()
        reason = should_skip_container(name, c)
        if reason:
            skipped.append((name or "?", reason))
            continue

        bindings = extract_tcp_bindings(c)
        if bindings:
            c_port, h_port = choose_primary_binding(name, bindings)
            monitors.append(build_monitor_spec(name, local_ip, c_port, h_port, state_status))
            continue

        if include_internal:
            ip = extract_container_bridge_ip(c)
            int_port = KNOWN_INTERNAL_PORTS.get(name)
            if int_port is None:
                exposed = (c.get("Config") or {}).get("ExposedPorts") or {}
                tcp_exp = sorted(
                    int(k.split("/", 1)[0])
                    for k in exposed.keys()
                    if k.endswith("/tcp") and k.split("/", 1)[0].isdigit()
                )
                int_port = tcp_exp[0] if tcp_exp else None
            if ip and int_port:
                monitors.append(build_monitor_spec(name, ip, int_port, int_port, state_status))
                continue

        skipped.append((name, "tanpa host port di IP lokal"))

    monitors.sort(key=lambda m: m["name"].lower())
    return monitors, skipped


def is_legacy_monitor_name(name: str) -> bool:
    low = name.strip().lower()
    return any(low.startswith(prefix) for prefix in LEGACY_PREFIXES)


def _needs_update(existing: Dict[str, Any], target: Dict[str, Any]) -> bool:
    ex_type = str(existing.get("type") or "").lower()
    if ex_type.endswith("." + target["type"]):
        ex_type = target["type"]
    if target["type"] == "port":
        return (
            ex_type != "port"
            or str(existing.get("hostname") or "") != target["hostname"]
            or int(existing.get("port") or 0) != int(target["port"])
        )
    return (
        ex_type != "http"
        or str(existing.get("url") or "").rstrip("/") != target["url"].rstrip("/")
    )


def sync_to_kuma(
    monitors: List[Dict[str, Any]],
    kuma_url: str,
    kuma_user: str,
    kuma_pass: str,
    prune: bool = False,
    keep_legacy: bool = False,
) -> Dict[str, int]:
    from uptime_kuma_api import MonitorType, UptimeKumaApi

    target_names_low = {m["name"].strip().lower() for m in monitors}
    created = updated = unchanged = deleted = 0

    with UptimeKumaApi(kuma_url.rstrip("/")) as api:
        api.login(kuma_user, kuma_pass)
        existing_list = api.get_monitors()
        existing_map = {str(m.get("name") or "").strip().lower(): m for m in existing_list}

        for m in monitors:
            key = m["name"].strip().lower()
            ex = existing_map.get(key)
            if m["type"] == "port":
                kwargs = {
                    "type": MonitorType.PORT,
                    "name": m["name"],
                    "hostname": m["hostname"],
                    "port": m["port"],
                    "interval": m.get("interval", 60),
                    "retryInterval": 30,
                    "maxretries": 2,
                }
            else:
                kwargs = {
                    "type": MonitorType.HTTP,
                    "name": m["name"],
                    "url": m["url"],
                    "interval": m.get("interval", 60),
                    "retryInterval": 30,
                    "maxretries": 2,
                    "accepted_statuscodes": m.get("accepted_statuscodes", ["200-399"]),
                    "ignoreTls": True,
                }

            if ex is None:
                api.add_monitor(**kwargs)
                created += 1
                print(f"  + Added   : {m['name']}")
            elif _needs_update(ex, m):
                api.edit_monitor(int(ex["id"]), **kwargs)
                updated += 1
                print(f"  ~ Updated : {m['name']}")
            else:
                unchanged += 1

        for ex in existing_list:
            ex_name = str(ex.get("name") or "").strip()
            ex_low = ex_name.lower()
            if ex_low in target_names_low:
                continue
            should_delete = prune or (not keep_legacy and is_legacy_monitor_name(ex_name))
            if should_delete:
                api.delete_monitor(int(ex["id"]))
                deleted += 1
                print(f"  - Deleted : {ex_name}")

    return {
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "deleted": deleted,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sync Uptime Kuma monitors from Docker using local IP only.")
    parser.add_argument("--dry-run", action="store_true", help="Preview tanpa mengubah Uptime Kuma")
    parser.add_argument("--prune", action="store_true", help="Hapus monitor yang tidak ada di Docker")
    parser.add_argument("--keep-legacy", action="store_true", help="Jangan hapus monitor lama berprefiks [Public]/[DB]/dll.")
    parser.add_argument("--include-internal", action="store_true", help="Ikutkan container tanpa host port memakai IP bridge lokal")
    parser.add_argument("--inspect-file", default=os.environ.get("INSPECT_FILE", ""), help="Baca JSON docker inspect dari file")
    parser.add_argument("--local-ip", default=os.environ.get("SERVER_LAN_IP", "192.168.25.105"), help="IP lokal server")
    parser.add_argument("--kuma-url", default=os.environ.get("KUMA_URL", "http://uptime-kuma:3001"))
    args = parser.parse_args(argv)

    kuma_user = os.environ.get("KUMA_USER", "")
    kuma_pass = os.environ.get("KUMA_PASS", "")

    if not args.dry_run and (not kuma_user or not kuma_pass):
        print("ERROR: Isi KUMA_USER dan KUMA_PASS (via env atau di .env).", file=sys.stderr)
        return 1

    containers = load_containers(args.inspect_file or None)
    monitors, skipped = discover_monitors(
        containers,
        local_ip=args.local_ip,
        include_internal=args.include_internal,
    )

    print("==========================================================")
    print(f" Uptime Kuma Auto-Sync (Docker + IP Lokal {args.local_ip})")
    print("==========================================================")
    print(f"Mode      : {'DRY-RUN (preview saja)' if args.dry_run else 'APPLY (live update)'}")
    print(f"Kuma URL  : {args.kuma_url}")
    print(f"Target    : {len(monitors)} container Docker")
    print(f"Skipped   : {len(skipped)} container")
    print("----------------------------------------------------------")
    for m in monitors:
        tgt = m.get("url") or f"tcp://{m['hostname']}:{m['port']}"
        st = m.get("state", "")
        print(f"  {m['name']:<24} [{st:<8}] -> {tgt}")
    if skipped:
        print("----------------------------------------------------------")
        print("Dilewati:")
        for s_name, s_reason in skipped:
            print(f"  - {s_name:<22} ({s_reason})")
    print("==========================================================")

    if args.dry_run:
        print("[DRY-RUN] Tidak ada perubahan dikirim ke Uptime Kuma.")
        return 0

    stats = sync_to_kuma(
        monitors,
        kuma_url=args.kuma_url,
        kuma_user=kuma_user,
        kuma_pass=kuma_pass,
        prune=args.prune,
        keep_legacy=args.keep_legacy,
    )
    print(
        f"Selesai! created={stats['created']}, updated={stats['updated']}, "
        f"unchanged={stats['unchanged']}, deleted={stats['deleted']}, total_target={len(monitors)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
