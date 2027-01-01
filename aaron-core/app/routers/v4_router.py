from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from ..auth import has_role, require_auth_info, require_role
from ..config import settings


class IncidentCreateRequest(BaseModel):
    fingerprint: str = Field(min_length=1, max_length=180)
    source: str = Field(default="manual", max_length=64)
    severity: str = Field(default="warn", max_length=16)
    title: str = Field(min_length=1, max_length=200)
    message: str = Field(default="", max_length=2000)
    target: str = Field(default="", max_length=128)


class IncidentResolveRequest(BaseModel):
    note: str = Field(default="", max_length=1000)


class MetricSnapshotRequest(BaseModel):
    cpu_pct: float = 0.0
    ram_pct: float = 0.0
    disk_pct: float = 0.0
    power_watts: float = 0.0
    temp_c: float = 0.0
    mqtt_rate: float = 0.0
    recorded_at: Optional[str] = None


class DeployTriggerRequest(BaseModel):
    target: str = Field(min_length=1, max_length=64)
    service: str = Field(default="", max_length=64)
    dry_run: bool = False
    force: bool = False


class ChatOpsCommandRequest(BaseModel):
    command: str = Field(min_length=1, max_length=300)


def create_v4_router(deps: Dict[str, Any]) -> APIRouter:
    db_manager = deps["db_manager"]
    telemetry_manager = deps["telemetry_manager"]
    incident_engine = deps["incident_engine"]
    deploy_manager = deps["deploy_manager"]
    device_twin_manager = deps["device_twin_manager"]
    telegram_chatops = deps["telegram_chatops"]

    router = APIRouter()

    # ------------------------------------------------------------------
    # Forward-Auth SSO Gateway (Nginx auth_request)
    # ------------------------------------------------------------------
    @router.get("/api/auth/verify")
    async def auth_verify(
        min_role: str = Query(default="viewer"),
        actor: Dict[str, Any] = Depends(require_auth_info),
    ):
        role = str(actor.get("role") or "viewer")
        if not has_role(actor, min_role):
            raise HTTPException(
                status_code=403,
                detail=f"Akses ditolak: membutuhkan role '{min_role}' (role Anda: '{role}').",
            )
        headers = {
            "X-Aaron-User": str(actor.get("username") or "unknown"),
            "X-Aaron-Role": role,
            "X-Aaron-Auth-Type": str(actor.get("auth_type") or "session"),
        }
        return Response(status_code=200, headers=headers)

    @router.get("/api/auth/nginx-snippet")
    async def auth_nginx_snippet(
        service: str = Query(default="adminer"),
        min_role: str = Query(default="owner"),
        _actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        snippet = f"""# Aaron Core v4.0 Forward-Auth SSO untuk {service}
location = /_aaron_auth {{
    internal;
    proxy_pass http://aaron-core:{settings.port}/api/auth/verify?min_role={min_role};
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header X-Original-URI $request_uri;
    proxy_set_header Cookie $http_cookie;
    proxy_set_header X-Aaron-Key $http_x_aaron_key;
}}

location / {{
    auth_request /_aaron_auth;
    auth_request_set $aaron_user $upstream_http_x_aaron_user;
    auth_request_set $aaron_role $upstream_http_x_aaron_role;
    proxy_set_header X-Aaron-User $aaron_user;
    proxy_set_header X-Aaron-Role $aaron_role;
    error_page 401 = @aaron_login;
    proxy_pass http://{service}:80;
}}

location @aaron_login {{
    return 302 https://aaron.{settings.cloudflare_domain}/login?next=$scheme://$http_host$request_uri;
}}"""
        return {"ok": True, "service": service, "min_role": min_role, "snippet": snippet}

    # ------------------------------------------------------------------
    # v4.0 Overview Hub
    # ------------------------------------------------------------------
    @router.get("/api/v4/overview")
    async def v4_overview():
        points = db_manager.query_metric_history(hours=24, limit=288)
        cfg = telemetry_manager.get_config()
        tariff = float(cfg.get("pln_tariff_idr") or settings.pln_tariff_idr)
        return {
            "version": settings.version,
            "incidents": incident_engine.summary_stats(),
            "predictions": incident_engine.predict_health(points, pln_tariff_idr=tariff),
            "deploy_readiness": deploy_manager.get_status().get("readiness", {}),
            "chatops": telegram_chatops.get_status(),
            "iot_twins": device_twin_manager.list_twins()["summary"],
        }

    # ------------------------------------------------------------------
    # Incident Center (Open -> Ack -> Resolved + MTTR)
    # ------------------------------------------------------------------
    @router.get("/api/v4/incidents")
    async def list_incidents(
        status: Optional[str] = Query(default=None),
        severity: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=300),
    ):
        return {
            "stats": incident_engine.summary_stats(),
            "items": incident_engine.list_incidents(status=status, severity=severity, limit=limit),
        }

    @router.post("/api/v4/incidents")
    async def create_incident(
        payload: IncidentCreateRequest,
        _actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        item = incident_engine.open_or_bump_incident(
            fingerprint=payload.fingerprint,
            source=payload.source,
            severity=payload.severity,
            title=payload.title,
            message=payload.message,
            target=payload.target,
        )
        return {"ok": True, "incident": item}

    @router.post("/api/v4/incidents/{incident_id}/ack")
    async def ack_incident(
        incident_id: int,
        actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        try:
            item = incident_engine.acknowledge_incident(incident_id, actor=str(actor.get("username") or "developer"))
            return {"ok": True, "incident": item}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/v4/incidents/{incident_id}/resolve")
    async def resolve_incident(
        incident_id: int,
        payload: IncidentResolveRequest,
        actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        try:
            item = incident_engine.resolve_incident(
                incident_id,
                actor=str(actor.get("username") or "developer"),
                note=payload.note,
            )
            return {"ok": True, "incident": item}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ------------------------------------------------------------------
    # Historical Metrics & Lightweight Predictive Health
    # ------------------------------------------------------------------
    @router.get("/api/v4/telemetry/history")
    async def telemetry_history(
        hours: int = Query(default=24, ge=1, le=720),
        limit: int = Query(default=288, ge=10, le=1000),
    ):
        points = db_manager.query_metric_history(hours=hours, limit=limit)
        cfg = telemetry_manager.get_config()
        tariff = float(cfg.get("pln_tariff_idr") or settings.pln_tariff_idr)
        predictions = incident_engine.predict_health(points, pln_tariff_idr=tariff)
        return {
            "hours": hours,
            "count": len(points),
            "points": points,
            "predictions": predictions,
        }

    @router.post("/api/v4/telemetry/snapshot")
    async def record_telemetry_snapshot(
        payload: MetricSnapshotRequest,
        _actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        db_manager.insert_metric_point(
            cpu_pct=payload.cpu_pct,
            ram_pct=payload.ram_pct,
            disk_pct=payload.disk_pct,
            power_watts=payload.power_watts,
            temp_c=payload.temp_c,
            mqtt_rate=payload.mqtt_rate,
            recorded_at=payload.recorded_at,
        )
        return {"ok": True}

    # ------------------------------------------------------------------
    # Aaron Deploy Hub
    # ------------------------------------------------------------------
    @router.get("/api/v4/deploy/status")
    async def deploy_status(
        _actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        return deploy_manager.get_status()

    @router.post("/api/v4/deploy/trigger")
    async def deploy_trigger(
        payload: DeployTriggerRequest,
        actor: Dict[str, Any] = Depends(require_role("owner")),
    ):
        try:
            job = await deploy_manager.trigger_deploy(
                target=payload.target,
                service=payload.service,
                actor=str(actor.get("username") or "owner"),
                dry_run=payload.dry_run,
                force=payload.force,
            )
            return {"ok": True, "job": job}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/api/v4/deploy/logs/{job_id}")
    async def deploy_logs(
        job_id: str,
        _actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        try:
            return deploy_manager.get_job_logs(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ------------------------------------------------------------------
    # Two-Way Telegram ChatOps Console
    # ------------------------------------------------------------------
    @router.get("/api/v4/chatops/status")
    async def chatops_status(
        _actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        return telegram_chatops.get_status()

    @router.post("/api/v4/chatops/command")
    async def chatops_command(
        payload: ChatOpsCommandRequest,
        actor: Dict[str, Any] = Depends(require_role("owner")),
    ):
        res = await telegram_chatops.handle_command(
            raw_text=payload.command,
            actor=str(actor.get("username") or "owner"),
            bypass_chat_check=True,
        )
        return res

    # ------------------------------------------------------------------
    # Unified IoT Device Twins & Dead-Device Watchdog
    # ------------------------------------------------------------------
    @router.get("/api/v4/iot/twins")
    async def list_iot_twins(
        stale_minutes: Optional[int] = Query(default=None, ge=1, le=1440),
        offline_minutes: Optional[int] = Query(default=None, ge=2, le=10080),
    ):
        return device_twin_manager.list_twins(
            stale_minutes=stale_minutes,
            offline_minutes=offline_minutes,
        )

    @router.post("/api/v4/iot/twins/check-watchdog")
    async def run_iot_watchdog(
        actor: Dict[str, Any] = Depends(require_role("developer")),
    ):
        return device_twin_manager.check_watchdog(actor=str(actor.get("username") or "developer"))

    return router
