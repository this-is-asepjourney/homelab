import asyncio
import json
import logging
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from .auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SEC,
    authenticate_user,
    bind_auth_db,
    check_project_access,
    create_session_token,
    get_current_actor_info,
    hash_password,
    is_https_request,
    require_auth,
    require_auth_info,
    require_role,
    revoke_session_token,
    should_set_secure_cookie,
)
from .config import settings
from .db_manager import AaronDBManager
from .docker_manager import AaronDockerManager
from .eternal_manager import AaronEternalManager
from .mqtt_hub import AaronMQTTHub
from .notifier import AaronNotifier
from .project_manager import AaronProjectManager
from .realtime import realtime_hub
from .router_sync import AaronRouterSync
from .rule_engine import AaronRuleEngine
from .service_manager import AaronServiceManager
from .storage_manager import AaronStorageManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("aaron.main")

db_manager = AaronDBManager()
bind_auth_db(db_manager)
project_manager = AaronProjectManager(db_manager)
storage_manager = AaronStorageManager()
notifier = AaronNotifier(db_manager)
rule_engine = AaronRuleEngine(db_manager, notifier)
eternal_manager = AaronEternalManager(db_manager)
mqtt_hub = AaronMQTTHub(db_manager, rule_engine=rule_engine, eternal_manager=eternal_manager)
docker_manager = AaronDockerManager(db_manager)
service_manager = AaronServiceManager(db_manager, mqtt_hub, notifier=notifier, docker_manager=docker_manager)
router_sync = AaronRouterSync(db_manager)

_bg_tasks = []


async def _background_docker_watch_loop() -> None:
    """Real-time Docker /events watcher: rebuilds and broadcasts Skema Flow on container changes."""
    async def _on_change(summary: str) -> None:
        snap = await service_manager.refresh_runtime_graph(force=True)
        topo = service_manager.build_topology(mode="auto", runtime_snapshot=snap)
        db_manager.record_event(
            "info",
            "auto-discovery",
            "topology_updated",
            f"Skema Flow diperbarui otomatis ({summary}) • {snap.get('running', 0)}/{snap.get('total', 0)} container aktif",
        )
        await realtime_hub.publish("topology", topo)

    await asyncio.sleep(2)
    await docker_manager.watch_events(_on_change)


async def _background_health_loop() -> None:
    await asyncio.sleep(3)
    while True:
        try:
            await service_manager.probe_all()
        except Exception as exc:
            logger.debug("Background health probe warning: %s", exc)
        await asyncio.sleep(60)


async def _background_maintenance_loop() -> None:
    """Daily auto-backup (Tahap 1) & MQTT log retention pruning (Tahap 3)."""
    await asyncio.sleep(300)
    interval_sec = max(3600, settings.backup_interval_hours * 3600)
    while True:
        try:
            prune_res = db_manager.prune_old_mqtt_logs()
            logger.info("MQTT retention check: %s", prune_res)
            et_prune = eternal_manager.prune_old_telemetry()
            logger.info("Eternal telemetry retention check: %s", et_prune)
            if settings.backup_enabled:
                b_pg = storage_manager.backup_database_dump(db_manager, engine="postgresql", target_db=settings.pg_db)
                b_et = storage_manager.backup_database_dump(db_manager, engine="postgresql", target_db=settings.eternal_pg_db)
                b_cfg = storage_manager.backup_configs_snapshot(db_manager)
                await notifier.send_alert(
                    title="Auto-Backup Harian Selesai",
                    message=f"DB `{settings.pg_db}` ({b_pg['size_bytes']} B), `{settings.eternal_pg_db}` ({b_et['size_bytes']} B) & Config ({b_cfg['size_bytes']} B) berhasil dibackup.",
                    level="info",
                    dedup_key="daily_backup",
                    cooldown_sec=3600,
                )
        except Exception as exc:
            logger.warning("Maintenance loop warning: %s", exc)
        await asyncio.sleep(interval_sec)


@asynccontextmanager
async def lifespan(app: FastAPI):
    loop = asyncio.get_running_loop()
    realtime_hub.bind_loop(loop)
    rule_engine.bind(mqtt_publisher=mqtt_hub.publish, loop=loop)

    storage_manager.ensure_buckets()
    mqtt_hub.start()
    db_manager.record_event("info", "aaron-core", "startup", f"Aaron Core v{settings.version} online (backend={db_manager.backend})")

    _bg_tasks.append(asyncio.create_task(_background_health_loop()))
    _bg_tasks.append(asyncio.create_task(_background_docker_watch_loop()))
    _bg_tasks.append(asyncio.create_task(_background_maintenance_loop()))
    try:
        yield
    finally:
        for t in _bg_tasks:
            t.cancel()
        _bg_tasks.clear()
        mqtt_hub.stop()


app = FastAPI(
    title="Aaron Core — Homelab Central Orchestrator",
    description="Sang Jenius sistem penghubung semua komponen, database, storage, web apps, Docker, Rules & MQTT IoT homelab.",
    version=settings.version,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_PUBLIC_API_PATHS = {
    "/api/health",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/logout",
}


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    path = request.url.path
    if settings.auth_enabled and path.startswith("/api/") and path not in _PUBLIC_API_PATHS:
        if request.method != "OPTIONS" and get_current_actor_info(request) is None:
            resp = JSONResponse(
                status_code=401,
                content={"detail": "Autentikasi diperlukan. Silakan login terlebih dahulu."},
            )
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"
            resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            return resp
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response


_LOGIN_FAILS: Dict[str, deque] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_login_rate_limit(ip: str) -> None:
    now = time.time()
    q = _LOGIN_FAILS[ip]
    while q and now - q[0] > settings.login_window_sec:
        q.popleft()
    if len(q) >= settings.login_max_attempts:
        raise HTTPException(
            status_code=429,
            detail=f"Terlalu banyak percobaan login gagal. Coba lagi dalam {settings.login_window_sec} detik.",
        )


def _mask_secret(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 8:
        return "****"
    return f"{v[:4]}****{v[-4:]}"

STATIC_INDEX = Path(__file__).resolve().parents[1] / "static" / "index.html"
STATIC_LOGIN = Path(__file__).resolve().parents[1] / "static" / "login.html"


# ------------------------------------------------------------------
# Request Models
# ------------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str
    password: str
    remember_me: bool = True


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8, max_length=128)


class ServiceUpsertRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=120)
    category: str = "web-app"
    description: str = ""
    internal_url: str = ""
    local_domain: str = ""
    public_domain: str = ""
    port: Optional[int] = None
    protocol: str = "http"
    health_endpoint: str = ""
    container_name: str = ""
    managed_by: str = "host"
    auto_route: bool = False


class DatabaseCreateRequest(BaseModel):
    engine: str = Field(..., pattern="^(postgresql|mysql)$")
    database_name: str = Field(..., min_length=2, max_length=63)


class DatabaseQueryRequest(BaseModel):
    engine: str = Field(..., pattern="^(postgresql|mysql|sqlite)$")
    database_name: str
    sql: str = Field(..., min_length=4, max_length=4000)
    max_rows: int = Field(default=100, ge=1, le=200)


class DatabaseBackupRequest(BaseModel):
    engine: str = Field(default="postgresql", pattern="^(postgresql|mysql)$")
    database_name: Optional[str] = None


class MQTTIngestRequest(BaseModel):
    topic: str
    payload: Any
    qos: int = 0
    retained: bool = False


class MQTTPublishRequest(BaseModel):
    topic: str
    payload: Any
    qos: int = 0
    retain: bool = False


class RuleCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    source_group: str = "all"
    topic_contains: str = ""
    field_name: str = Field(..., min_length=1, max_length=64)
    operator: str = Field(default=">", pattern="^(>|>=|<|<=|==|!=|contains)$")
    threshold: str = ""
    action_notify: bool = True
    action_mqtt_topic: str = ""
    action_mqtt_payload: str = ""
    cooldown_sec: int = Field(default=300, ge=5, le=86400)
    is_enabled: bool = True


class ProjectUpsertRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=63)
    name: str = Field(..., min_length=2, max_length=120)
    description: str = ""
    status: str = Field(default="active", pattern="^(active|maintenance|archived)$")
    owner_username: str = ""
    repo_url: str = ""
    docs_url: str = ""
    local_domain: str = ""
    public_domain: str = ""
    db_name: str = ""
    minio_bucket: str = ""
    mqtt_prefix: str = ""
    runbook_md: str = ""
    service_slugs: list[str] = Field(default_factory=list)


class ProjectMemberRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=63)
    role: str = Field(default="developer", pattern="^(owner|developer|viewer)$")


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=63)
    password: str = Field(..., min_length=6, max_length=128)
    display_name: str = ""
    email: str = ""
    role: str = Field(default="developer", pattern="^(owner|developer|viewer)$")


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[str] = Field(default=None, pattern="^(owner|developer|viewer)$")
    is_active: Optional[bool] = None
    password: Optional[str] = None


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    project_slug: Optional[str] = None
    role: str = Field(default="developer", pattern="^(owner|developer|viewer)$")


class EternalUserRequest(BaseModel):
    uid: str = Field(..., min_length=2, max_length=32)
    nama: str = Field(..., min_length=1, max_length=100)
    username: str = ""
    role: str = "Operator"
    device_serial: str = "ETL-ESP32-001"
    is_active: bool = True


# ------------------------------------------------------------------
# UI, Auth & Health (Tahap 1)
# ------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def serve_dashboard(request: Request):
    if settings.auth_enabled and get_current_actor_info(request) is None:
        return RedirectResponse(url="/login", status_code=302, headers={"Cache-Control": "no-store"})
    if STATIC_INDEX.exists():
        return HTMLResponse(
            STATIC_INDEX.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    return HTMLResponse("<h1>Aaron Core Online</h1><p>UI file not found.</p>")


@app.get("/login", response_class=HTMLResponse)
async def serve_login_page(request: Request):
    if not settings.auth_enabled or get_current_actor_info(request) is not None:
        return RedirectResponse(url="/", status_code=302, headers={"Cache-Control": "no-store"})
    if STATIC_LOGIN.exists():
        return HTMLResponse(
            STATIC_LOGIN.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    return HTMLResponse("<h1>Login page not found</h1>", status_code=500)


@app.get("/api/auth/status")
async def auth_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    info = get_current_actor_info(request)
    return {
        "auth_enabled": settings.auth_enabled,
        "authenticated": info is not None,
        "user": info["username"] if info else None,
        "role": info["role"] if info else None,
        "project_slug": info.get("project_slug") if info else None,
        "auth_type": info.get("auth_type") if info else None,
        "is_https": is_https_request(request),
    }


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, request: Request, response: Response):
    ip = _client_ip(request)
    _check_login_rate_limit(ip)
    user = authenticate_user(req.username, req.password)
    if not user:
        _LOGIN_FAILS[ip].append(time.time())
        db_manager.record_event(
            "warn",
            "auth",
            "login_failed",
            f"Percobaan login gagal untuk '{req.username}' dari {ip}",
            actor=req.username,
        )
        raise HTTPException(status_code=401, detail="Username atau password salah.")
    _LOGIN_FAILS.pop(ip, None)
    ttl = SESSION_TTL_SEC if req.remember_me else 43200
    secure = should_set_secure_cookie(request)
    token = create_session_token(user["username"], role=user["role"], ttl_sec=ttl)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl if req.remember_me else None,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
    )
    db_manager.record_event(
        "info",
        "auth",
        "login",
        f"User '{user['username']}' ({user['role']}) login ke Aaron Core dari {ip}",
        actor=user["username"],
    )
    return {
        "ok": True,
        "user": user["username"],
        "role": user["role"],
        "redirect": "/",
        "cookie_secure": secure,
    }


@app.post("/api/auth/logout")
async def auth_logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    info = get_current_actor_info(request)
    revoke_session_token(token)
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", samesite="lax")
    if info:
        db_manager.record_event(
            "info",
            "auth",
            "logout",
            f"User '{info['username']}' logout dari Aaron Core",
            actor=info["username"],
        )
    return {"ok": True, "redirect": "/login"}


@app.post("/api/auth/change-password")
async def auth_change_password(
    req: ChangePasswordRequest,
    actor_info: Dict[str, Any] = Depends(require_auth_info),
):
    if actor_info.get("auth_type") != "session":
        raise HTTPException(status_code=400, detail="Ganti password hanya tersedia untuk akun login sesi.")
    username = actor_info["username"]
    if not authenticate_user(username, req.current_password):
        raise HTTPException(status_code=400, detail="Password saat ini salah.")
    new_hash = hash_password(req.new_password)
    is_sq = db_manager.backend == "sqlite"
    db_manager.execute(
        """
        INSERT INTO aaron_users (username, display_name, email, password_hash, role, is_active, updated_at)
        VALUES (%s, %s, '', %s, %s, TRUE, NOW())
        ON CONFLICT (username) DO UPDATE SET
            password_hash = EXCLUDED.password_hash,
            updated_at = NOW()
        """,
        """
        INSERT INTO aaron_users (username, display_name, email, password_hash, role, is_active, updated_at)
        VALUES (?, ?, '', ?, ?, 1, CURRENT_TIMESTAMP)
        ON CONFLICT (username) DO UPDATE SET
            password_hash = excluded.password_hash,
            updated_at = CURRENT_TIMESTAMP
        """,
        (username, username, new_hash, actor_info.get("role", "owner")) if not is_sq else (username, username, new_hash, actor_info.get("role", "owner")),
    )
    db_manager.record_event(
        "action",
        "auth",
        "password_changed",
        f"User '{username}' memperbarui password akun",
        actor=username,
    )
    return {"ok": True, "message": "Password berhasil diperbarui."}


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "service": "aaron-core",
        "version": settings.version,
        "control_plane_db": db_manager.backend,
        "mqtt_connected": mqtt_hub.connected,
        "mqtt_received_session": mqtt_hub.total_received,
        "sse_clients": realtime_hub.client_count,
    }


@app.get("/api/overview")
async def overview():
    services = service_manager.list_services()
    online = sum(1 for s in services if s.get("status") == "online")
    web_apps = [s for s in services if s.get("category") == "web-app"]
    rules = rule_engine.list_rules()
    return {
        "service": "aaron-core",
        "version": settings.version,
        "control_plane_db": db_manager.backend,
        "summary": {
            "total_services": len(services),
            "online_services": online,
            "web_apps_count": len(web_apps),
            "rules_count": len(rules),
            "sse_clients": realtime_hub.client_count,
            "mqtt_status": mqtt_hub.status(),
            "mqtt_db_stats": db_manager.mqtt_log_stats(),
        },
        "recent_events": db_manager.get_events(limit=25),
    }


# ------------------------------------------------------------------
# Real-Time SSE Stream & Live Topology (Tahap 3)
# ------------------------------------------------------------------
@app.get("/api/stream")
async def sse_stream():
    return StreamingResponse(
        realtime_hub.subscribe(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/topology")
async def get_topology(mode: str = Query(default="auto", pattern="^(auto|live|compact)$")):
    if mode != "compact":
        await service_manager.refresh_runtime_graph()
    return service_manager.build_topology(mode=mode)


@app.post("/api/topology/discover")
async def discover_topology(
    mode: str = Query(default="auto", pattern="^(auto|live|compact)$"),
    _actor: str = Depends(require_auth),
):
    snap = await service_manager.refresh_runtime_graph(force=True)
    topo = service_manager.build_topology(mode=mode, runtime_snapshot=snap)
    await realtime_hub.publish("topology", topo)
    return topo


# ------------------------------------------------------------------
# Web Apps, Services & Auto-Routing Sync (Tahap 2)
# ------------------------------------------------------------------
@app.get("/api/services")
async def list_services(category: Optional[str] = Query(default=None)):
    return {"services": service_manager.list_services(category=category)}


@app.post("/api/services")
async def upsert_service(req: ServiceUpsertRequest, _actor: str = Depends(require_auth)):
    try:
        data = req.model_dump()
        auto_route = bool(data.pop("auto_route", False))
        if data.get("protocol", "http") == "http":
            data["internal_url"] = router_sync.normalize_internal_url(data.get("internal_url", ""), port=data.get("port"))
            data["health_endpoint"] = router_sync.normalize_internal_url(data.get("health_endpoint") or data["internal_url"], port=data.get("port"))
        if data.get("public_domain") or auto_route:
            data["public_domain"] = router_sync.normalize_public_domain(data.get("public_domain", ""), data["slug"])
        item = service_manager.upsert_service(data)
        route_res = None
        if auto_route:
            route_res = router_sync.sync_service_routes(item, push_cloudflare=True)
        return {"ok": True, "service": item, "routing": route_res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/services/{slug}")
async def delete_service(slug: str, remove_routes: bool = False, _actor: str = Depends(require_auth)):
    try:
        rows = db_manager.query_all("SELECT public_domain FROM aaron_services WHERE slug = %s", "SELECT public_domain FROM aaron_services WHERE slug = ?", (slug,))
        pub = rows[0].get("public_domain", "") if rows else ""
        service_manager.delete_service(slug)
        route_res = router_sync.remove_service_routes(slug, public_domain=pub) if remove_routes else None
        return {"ok": True, "deleted": slug, "routing": route_res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/services/probe")
async def probe_services():
    results = await service_manager.probe_all()
    return {"ok": True, "count": len(results), "services": results}


@app.get("/api/routing/status")
async def routing_status():
    return router_sync.routing_status()


@app.post("/api/routing/sync/{slug}")
async def sync_routing(slug: str, _actor: str = Depends(require_auth)):
    rows = db_manager.query_all("SELECT * FROM aaron_services WHERE slug = %s", "SELECT * FROM aaron_services WHERE slug = ?", (slug,))
    if not rows:
        raise HTTPException(status_code=404, detail="Service tidak ditemukan.")
    try:
        return router_sync.sync_service_routes(rows[0])
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ------------------------------------------------------------------
# DNS & Cloudflare Tunnel Manager
# ------------------------------------------------------------------
class DnsRouteRequest(BaseModel):
    old_hostname: Optional[str] = None
    hostname: Optional[str] = None
    subdomain: Optional[str] = None
    service: str = Field(..., min_length=4, max_length=255)
    local_domain: str = ""
    note: str = ""
    sync_local: bool = True
    sync_cloudflare: bool = False


@app.get("/api/dns/routes")
async def list_dns_routes():
    return router_sync.list_dns_routes()


@app.post("/api/dns/routes")
async def upsert_dns_route(req: DnsRouteRequest, actor_info: Dict[str, Any] = Depends(require_role("developer"))):
    try:
        return router_sync.upsert_dns_route(req.model_dump(), actor=actor_info["username"])
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/api/dns/routes/{hostname}")
async def update_dns_route(hostname: str, req: DnsRouteRequest, actor_info: Dict[str, Any] = Depends(require_role("developer"))):
    payload = req.model_dump()
    payload["old_hostname"] = hostname
    try:
        return router_sync.upsert_dns_route(payload, actor=actor_info["username"])
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/dns/routes/{hostname}")
async def delete_dns_route(hostname: str, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    try:
        return router_sync.delete_dns_route(hostname, actor=actor_info["username"])
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/dns/cleanup")
async def cleanup_cloudflare_dns(
    dry_run: bool = Query(default=False),
    actor_info: Dict[str, Any] = Depends(require_role("owner")),
):
    try:
        return router_sync.cleanup_stale_cloudflare_dns(dry_run=dry_run, actor=actor_info["username"])
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/dns/sync")
async def sync_cloudflare_dns(
    clean: bool = Query(default=False),
    actor_info: Dict[str, Any] = Depends(require_role("owner")),
):
    try:
        return router_sync.sync_to_cloudflare(actor=actor_info["username"], clean_stale=clean)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ------------------------------------------------------------------
# Docker Container Control & Live Logs (Tahap 2)
# ------------------------------------------------------------------
@app.get("/api/docker/containers")
async def docker_list():
    return await docker_manager.list_containers()


@app.post("/api/docker/containers/{cid}/{action}")
async def docker_action(cid: str, action: str, _actor: str = Depends(require_auth)):
    try:
        return await docker_manager.container_action(cid, action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/api/docker/containers/{cid}/logs")
async def docker_logs(cid: str, tail: int = Query(default=100, ge=10, le=500), _actor: str = Depends(require_auth)):
    try:
        return await docker_manager.container_logs(cid, tail=tail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ------------------------------------------------------------------
# Unified Database Management, SQL Runner, Backup & PSM Migration (Tahap 1 & 2)
# ------------------------------------------------------------------
@app.get("/api/databases")
async def inspect_databases():
    return db_manager.inspect_all_engines()


@app.get("/api/databases/{engine}/{db_name}/tables")
async def list_database_tables(engine: str, db_name: str):
    try:
        tables = db_manager.list_tables(engine, db_name)
        return {"engine": engine, "database": db_name, "tables": tables}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/databases/create")
async def create_database(req: DatabaseCreateRequest, _actor: str = Depends(require_auth)):
    try:
        return db_manager.create_database(req.engine, req.database_name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/databases/query")
async def query_database(req: DatabaseQueryRequest, _actor: str = Depends(require_auth)):
    try:
        return db_manager.run_readonly_query(req.engine, req.database_name, req.sql, max_rows=req.max_rows)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/databases/backup")
async def backup_database(req: DatabaseBackupRequest, _actor: str = Depends(require_auth)):
    res = storage_manager.backup_database_dump(db_manager, engine=req.engine, target_db=req.database_name)
    return res


@app.post("/api/databases/migrate-psm")
async def migrate_psm(_actor: str = Depends(require_auth)):
    return db_manager.migrate_legacy_psm()


# ------------------------------------------------------------------
# Unified Storage Gateway & Notifications (Tahap 1)
# ------------------------------------------------------------------
@app.get("/api/storage")
async def storage_overview():
    return storage_manager.overview()


@app.get("/api/storage/buckets/{bucket}")
async def list_bucket_objects(bucket: str, prefix: str = ""):
    try:
        return {"bucket": bucket, "objects": storage_manager.list_objects(bucket, prefix=prefix)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/storage/upload")
async def upload_object(bucket: str = Form("homelab-storage"), file: UploadFile = File(...), _actor: str = Depends(require_auth)):
    try:
        data = await file.read()
        key = file.filename or "upload.bin"
        res = storage_manager.upload_bytes(bucket, key, data, content_type=file.content_type or "application/octet-stream")
        db_manager.record_event("action", "storage-manager", "object_uploaded", f"Uploaded {key} to {bucket} ({len(data)} bytes)")
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/storage/backup")
async def trigger_backup(_actor: str = Depends(require_auth)):
    return storage_manager.backup_configs_snapshot(db_manager)


@app.get("/api/storage/backups")
async def list_backups(limit: int = 30):
    return {"backups": db_manager.list_backups(limit=limit)}


@app.get("/api/notifications/config")
async def get_notifications_config(_actor: str = Depends(require_auth)):
    cfg = dict(notifier.get_config())
    if cfg.get("discord_webhook_url"):
        cfg["discord_webhook_url"] = _mask_secret(str(cfg["discord_webhook_url"]))
    if cfg.get("telegram_bot_token"):
        cfg["telegram_bot_token"] = _mask_secret(str(cfg["telegram_bot_token"]))
    return cfg


@app.put("/api/notifications/config")
async def update_notifications_config(payload: Dict[str, Any], _actor: str = Depends(require_auth)):
    return {"ok": True, "config": notifier.update_config(payload)}


@app.post("/api/notifications/test")
async def test_notification(_actor: str = Depends(require_auth)):
    return await notifier.send_alert(
        title="Test Notifikasi Aaron Core",
        message="Pesan uji coba dari Aaron Core v2.0 berhasil dikirim!",
        level="info",
        force=True,
    )


# ------------------------------------------------------------------
# MQTT Event Hub, Retention Pruning & Rule Engine (Tahap 3)
# ------------------------------------------------------------------
@app.get("/api/mqtt/status")
async def mqtt_status():
    return {**mqtt_hub.status(), "db_stats": db_manager.mqtt_log_stats()}


@app.get("/api/mqtt/live")
async def mqtt_live(group: Optional[str] = Query(default="all"), limit: int = Query(default=60, ge=1, le=250)):
    return {"status": mqtt_hub.status(), "items": mqtt_hub.recent_live(source_group=group, limit=limit)}


@app.get("/api/mqtt/logs")
async def mqtt_logs(
    group: Optional[str] = Query(default="all"),
    topic: Optional[str] = Query(default=None),
    device: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    rows = db_manager.query_mqtt_logs(source_group=group, topic_filter=topic, device_id=device, limit=limit)
    return {"count": len(rows), "backend": db_manager.backend, "status": mqtt_hub.status(), "logs": rows}


@app.post("/api/mqtt/ingest")
async def mqtt_ingest(req: MQTTIngestRequest):
    raw = req.payload if isinstance(req.payload, str) else json.dumps(req.payload, ensure_ascii=False)
    entry = mqtt_hub.ingest_message(topic=req.topic, payload_raw=raw, qos=req.qos, retained=req.retained)
    return {"ok": True, "entry": entry}


@app.post("/api/mqtt/publish")
async def mqtt_publish(req: MQTTPublishRequest, _actor: str = Depends(require_auth)):
    return mqtt_hub.publish(topic=req.topic, payload=req.payload, qos=req.qos, retain=req.retain)


@app.post("/api/mqtt/prune")
async def mqtt_prune(days: int = Query(default=30, ge=1, le=365), _actor: str = Depends(require_auth)):
    return db_manager.prune_old_mqtt_logs(retention_days=days)


@app.get("/api/rules")
async def list_rules():
    return {"rules": rule_engine.list_rules()}


@app.post("/api/rules")
async def create_rule(req: RuleCreateRequest, _actor: str = Depends(require_auth)):
    try:
        return {"ok": True, "rule": rule_engine.create_rule(req.model_dump())}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/rules/{rule_id}/toggle")
async def toggle_rule(rule_id: int, _actor: str = Depends(require_auth)):
    try:
        return {"ok": True, "rule": rule_engine.toggle_rule(rule_id)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/api/rules/{rule_id}")
async def delete_rule(rule_id: int, _actor: str = Depends(require_auth)):
    rule_engine.delete_rule(rule_id)
    return {"ok": True, "deleted": rule_id}


# ------------------------------------------------------------------
# Projects, Collaboration, Users/RBAC & Scoped API Keys
# ------------------------------------------------------------------
@app.get("/api/projects")
async def list_projects(status: Optional[str] = Query(default="all")):
    return {"projects": project_manager.list_projects(status=status)}


@app.get("/api/projects/{slug}")
async def get_project(slug: str):
    proj = project_manager.get_project(slug)
    if not proj:
        raise HTTPException(status_code=404, detail=f"Project '{slug}' tidak ditemukan.")
    return proj


@app.post("/api/projects")
async def create_project(req: ProjectUpsertRequest, actor_info: Dict[str, Any] = Depends(require_role("developer"))):
    if not check_project_access(actor_info, req.slug, min_role="developer"):
        raise HTTPException(status_code=403, detail=f"Akses ditolak untuk project '{req.slug}'.")
    try:
        proj = project_manager.upsert_project(req.model_dump(), actor=actor_info["username"])
        return {"ok": True, "project": proj}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/api/projects/{slug}")
async def update_project(slug: str, req: ProjectUpsertRequest, actor_info: Dict[str, Any] = Depends(require_role("developer"))):
    if not check_project_access(actor_info, slug, min_role="developer"):
        raise HTTPException(status_code=403, detail=f"Akses ditolak untuk project '{slug}'.")
    payload = req.model_dump()
    payload["slug"] = slug
    try:
        proj = project_manager.upsert_project(payload, actor=actor_info["username"])
        return {"ok": True, "project": proj}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/projects/{slug}")
async def delete_project(slug: str, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    try:
        project_manager.delete_project(slug, actor=actor_info["username"])
        return {"ok": True, "deleted": slug}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/projects/{slug}/members")
async def list_project_members(slug: str):
    return {"project_slug": slug, "members": project_manager.list_members(slug)}


@app.post("/api/projects/{slug}/members")
async def upsert_project_member(slug: str, req: ProjectMemberRequest, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    try:
        member = project_manager.upsert_member(slug, req.username, req.role, actor=actor_info["username"])
        return {"ok": True, "member": member}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/projects/{slug}/members/{username}")
async def remove_project_member(slug: str, username: str, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    project_manager.remove_member(slug, username, actor=actor_info["username"])
    return {"ok": True, "removed": username, "project_slug": slug}


@app.get("/api/projects/{slug}/activity")
async def get_project_activity(slug: str, limit: int = Query(default=50, ge=1, le=200)):
    return {"project_slug": slug, "events": project_manager.get_project_activity(slug, limit=limit)}


@app.get("/api/users")
async def list_users(_actor_info: Dict[str, Any] = Depends(require_auth_info)):
    return {"users": project_manager.list_users()}


@app.post("/api/users")
async def create_user(req: UserCreateRequest, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    try:
        user = project_manager.create_user(req.model_dump(), actor=actor_info["username"])
        return {"ok": True, "user": user}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.put("/api/users/{username}")
async def update_user(username: str, req: UserUpdateRequest, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    payload = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        user = project_manager.update_user(username, payload, actor=actor_info["username"])
        return {"ok": True, "user": user}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/api-keys")
async def list_api_keys(
    project: Optional[str] = Query(default=None),
    _actor_info: Dict[str, Any] = Depends(require_role("owner")),
):
    return {"api_keys": project_manager.list_api_keys(project_slug=project)}


@app.post("/api/api-keys")
async def create_api_key(req: ApiKeyCreateRequest, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    try:
        created = project_manager.create_api_key(req.model_dump(), actor=actor_info["username"])
        return {"ok": True, **created}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/api-keys/{key_id}")
async def revoke_api_key(key_id: int, actor_info: Dict[str, Any] = Depends(require_role("owner"))):
    try:
        project_manager.revoke_api_key(key_id, actor=actor_info["username"])
        return {"ok": True, "revoked": key_id}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/events")
async def list_events(
    limit: int = Query(default=50, ge=1, le=200),
    project: Optional[str] = Query(default=None),
    actor: Optional[str] = Query(default=None),
):
    return {"events": db_manager.get_events(limit=limit, project_slug=project, actor=actor)}


# ------------------------------------------------------------------
# Eternal IoT PostgreSQL Integration (Single Writer API)
# ------------------------------------------------------------------
@app.get("/api/eternal/summary")
async def eternal_summary(
    device_serial: str = Query(default="ETL-ESP32-001"),
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    uid: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
):
    return eternal_manager.get_summary(
        device_serial=device_serial,
        from_date=from_date,
        to_date=to_date,
        uid=uid,
        search=search,
    )


@app.get("/api/eternal/users")
async def eternal_list_users():
    return {"users": eternal_manager.list_users()}


@app.post("/api/eternal/users")
async def eternal_upsert_user(
    req: EternalUserRequest,
    actor_info: Dict[str, Any] = Depends(require_role("developer")),
):
    try:
        user = eternal_manager.upsert_user(req.model_dump(), actor=actor_info["username"])
        return {"ok": True, "user": user}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/eternal/users/{uid}")
async def eternal_delete_user(
    uid: str,
    actor_info: Dict[str, Any] = Depends(require_role("owner")),
):
    eternal_manager.delete_user(uid, actor=actor_info["username"])
    return {"ok": True, "deleted": uid.upper()}


@app.post("/api/eternal/sessions/{session_id}/checkout")
async def eternal_force_checkout(
    session_id: int,
    actor_info: Dict[str, Any] = Depends(require_role("developer")),
):
    try:
        return eternal_manager.force_checkout_session(
            session_id,
            actor=actor_info["username"],
            mqtt_publisher=mqtt_hub.publish,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/api/eternal/sessions/{session_id}")
async def eternal_delete_session(
    session_id: int,
    actor_info: Dict[str, Any] = Depends(require_role("owner")),
):
    try:
        return eternal_manager.delete_session(session_id, actor=actor_info["username"])
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/eternal/sessions/export.csv")
async def eternal_export_sessions_csv(
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    uid: Optional[str] = Query(default=None),
):
    csv_text = eternal_manager.export_sessions_csv(from_date=from_date, to_date=to_date, uid=uid)
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="eternal_sessions.csv"'},
    )


# ------------------------------------------------------------------
# Prometheus Metrics Endpoint
# ------------------------------------------------------------------
@app.get("/metrics", response_class=PlainTextResponse)
async def prometheus_metrics():
    services = service_manager.list_services()
    online = sum(1 for s in services if s.get("status") == "online")
    lines = [
        "# HELP aaron_up Aaron Core availability (1 = up)",
        "# TYPE aaron_up gauge",
        "aaron_up 1",
        "# HELP aaron_services_total Total services registered in Aaron Core",
        "# TYPE aaron_services_total gauge",
        f"aaron_services_total {len(services)}",
        "# HELP aaron_services_online Total services currently online",
        "# TYPE aaron_services_online gauge",
        f"aaron_services_online {online}",
        "# HELP aaron_mqtt_connected Aaron MQTT Hub connection status",
        "# TYPE aaron_mqtt_connected gauge",
        f"aaron_mqtt_connected {1 if mqtt_hub.connected else 0}",
        "# HELP aaron_mqtt_messages_total Total MQTT messages captured by Aaron Core in current session",
        "# TYPE aaron_mqtt_messages_total counter",
        f"aaron_mqtt_messages_total {mqtt_hub.total_received}",
        "# HELP aaron_mqtt_messages_per_min MQTT message rate per minute",
        "# TYPE aaron_mqtt_messages_per_min gauge",
        f"aaron_mqtt_messages_per_min {mqtt_hub.messages_per_minute():.2f}",
        "# HELP aaron_sse_clients Active real-time SSE browser clients",
        "# TYPE aaron_sse_clients gauge",
        f"aaron_sse_clients {realtime_hub.client_count}",
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
