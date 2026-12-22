import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .config import settings
from .db_manager import AaronDBManager
from .mqtt_hub import AaronMQTTHub
from .service_manager import AaronServiceManager
from .storage_manager import AaronStorageManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("aaron.main")

db_manager = AaronDBManager()
storage_manager = AaronStorageManager()
mqtt_hub = AaronMQTTHub(db_manager)
service_manager = AaronServiceManager(db_manager, mqtt_hub)

_probe_task: Optional[asyncio.Task] = None


async def _background_health_loop() -> None:
    await asyncio.sleep(3)
    while True:
        try:
            await service_manager.probe_all()
        except Exception as exc:
            logger.debug("Background health probe warning: %s", exc)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _probe_task
    storage_manager.ensure_buckets()
    mqtt_hub.start()
    db_manager.record_event("info", "aaron-core", "startup", f"Aaron Core v{settings.version} online (backend={db_manager.backend})")
    _probe_task = asyncio.create_task(_background_health_loop())
    try:
        yield
    finally:
        if _probe_task is not None:
            _probe_task.cancel()
        mqtt_hub.stop()


app = FastAPI(
    title="Aaron Core — Homelab Central Orchestrator",
    description="Sang Jenius sistem penghubung semua komponen, database, storage, web apps & MQTT IoT homelab.",
    version=settings.version,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_INDEX = Path(__file__).resolve().parents[1] / "static" / "index.html"


# ------------------------------------------------------------------
# Request Models
# ------------------------------------------------------------------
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


class DatabaseCreateRequest(BaseModel):
    engine: str = Field(..., pattern="^(postgresql|mysql)$")
    database_name: str = Field(..., min_length=2, max_length=63)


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


# ------------------------------------------------------------------
# UI & Health
# ------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    if STATIC_INDEX.exists():
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Aaron Core Online</h1><p>UI file not found.</p>")


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "service": "aaron-core",
        "version": settings.version,
        "control_plane_db": db_manager.backend,
        "mqtt_connected": mqtt_hub.connected,
        "mqtt_received_session": mqtt_hub.total_received,
    }


@app.get("/api/overview")
async def overview():
    services = service_manager.list_services()
    online = sum(1 for s in services if s.get("status") == "online")
    web_apps = [s for s in services if s.get("category") == "web-app"]
    return {
        "service": "aaron-core",
        "version": settings.version,
        "control_plane_db": db_manager.backend,
        "summary": {
            "total_services": len(services),
            "online_services": online,
            "web_apps_count": len(web_apps),
            "mqtt_status": mqtt_hub.status(),
            "mqtt_db_stats": db_manager.mqtt_log_stats(),
        },
        "recent_events": db_manager.get_events(limit=25),
    }


# ------------------------------------------------------------------
# Live Flow Topology ("Garis Semut" Data Transfer Map)
# ------------------------------------------------------------------
@app.get("/api/topology")
async def get_topology():
    return service_manager.build_topology()


# ------------------------------------------------------------------
# Web Apps & Services Registry
# ------------------------------------------------------------------
@app.get("/api/services")
async def list_services(category: Optional[str] = Query(default=None)):
    return {"services": service_manager.list_services(category=category)}


@app.post("/api/services")
async def upsert_service(req: ServiceUpsertRequest):
    try:
        item = service_manager.upsert_service(req.model_dump())
        return {"ok": True, "service": item}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/services/{slug}")
async def delete_service(slug: str):
    try:
        service_manager.delete_service(slug)
        return {"ok": True, "deleted": slug}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/services/probe")
async def probe_services():
    results = await service_manager.probe_all()
    return {"ok": True, "count": len(results), "services": results}


# ------------------------------------------------------------------
# Unified Database Management (PostgreSQL, MySQL, Redis, SQLite)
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
async def create_database(req: DatabaseCreateRequest):
    try:
        return db_manager.create_database(req.engine, req.database_name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ------------------------------------------------------------------
# Unified Storage Gateway (MinIO / Silo S3 + Local Storage + Backups)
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
async def upload_object(bucket: str = Form("homelab-storage"), file: UploadFile = File(...)):
    try:
        data = await file.read()
        key = file.filename or "upload.bin"
        res = storage_manager.upload_bytes(bucket, key, data, content_type=file.content_type or "application/octet-stream")
        db_manager.record_event("action", "storage-manager", "object_uploaded", f"Uploaded {key} to {bucket} ({len(data)} bytes)")
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/storage/backup")
async def trigger_backup():
    return storage_manager.backup_configs_snapshot(db_manager)


@app.get("/api/storage/backups")
async def list_backups(limit: int = 30):
    return {"backups": db_manager.list_backups(limit=limit)}


@app.get("/api/storage/config")
async def get_storage_config():
    return storage_manager.get_config_settings()


@app.put("/api/storage/config/notifications")
async def update_notification_config(payload: Dict[str, Any]):
    updated = storage_manager.update_notification_settings(payload)
    db_manager.record_event("action", "storage-manager", "config_updated", "Updated notification_settings.json via Aaron Core")
    return {"ok": True, "notification_settings": updated}


# ------------------------------------------------------------------
# MQTT Event & Persistent History Hub (also used by Node-RED)
# ------------------------------------------------------------------
@app.get("/api/mqtt/status")
async def mqtt_status():
    return {
        **mqtt_hub.status(),
        "db_stats": db_manager.mqtt_log_stats(),
    }


@app.get("/api/mqtt/live")
async def mqtt_live(group: Optional[str] = Query(default="all"), limit: int = Query(default=60, ge=1, le=250)):
    return {
        "status": mqtt_hub.status(),
        "items": mqtt_hub.recent_live(source_group=group, limit=limit),
    }


@app.get("/api/mqtt/logs")
async def mqtt_logs(
    group: Optional[str] = Query(default="all"),
    topic: Optional[str] = Query(default=None),
    device: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    rows = db_manager.query_mqtt_logs(source_group=group, topic_filter=topic, device_id=device, limit=limit)
    return {
        "count": len(rows),
        "backend": db_manager.backend,
        "status": mqtt_hub.status(),
        "logs": rows,
    }


@app.post("/api/mqtt/ingest")
async def mqtt_ingest(req: MQTTIngestRequest):
    raw = req.payload if isinstance(req.payload, str) else __import__("json").dumps(req.payload, ensure_ascii=False)
    entry = mqtt_hub.ingest_message(topic=req.topic, payload_raw=raw, qos=req.qos, retained=req.retained)
    return {"ok": True, "entry": entry}


@app.post("/api/mqtt/publish")
async def mqtt_publish(req: MQTTPublishRequest):
    return mqtt_hub.publish(topic=req.topic, payload=req.payload, qos=req.qos, retain=req.retain)


@app.get("/api/events")
async def list_events(limit: int = Query(default=50, ge=1, le=200)):
    return {"events": db_manager.get_events(limit=limit)}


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
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
