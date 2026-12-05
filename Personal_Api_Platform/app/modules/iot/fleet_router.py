"""Heatpress IoT Fleet Service & Routers for PAP Main API (/api/v1/iot/fleet/* and /api/devices/*)."""

from datetime import datetime, timezone
import json
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, field_validator
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.permissions import Principal
from app.core.security import generate_device_credential
from app.dependencies import require_any_scope
from app.integrations.prometheus import PrometheusAdapter
from app.modules.iot.models import Device, DeviceCredential
from app.modules.iot.repository import IotRepository
from app.modules.projects.models import Project
from app.modules.projects.repository import ProjectRepository
from app.schemas import success_response
from app.services.bootstrap import HEATPRESS_FLEET_DEVICES_SEED

ALL_MQTT_METRICS = "sysctrl_.+|event_cnt_.+|event_handling_.+|machine_time_.+|heatpress_.+"

_fleet_online_cache: set[str] = set()
_fleet_online_cache_ts: float = 0.0
_FLEET_ONLINE_CACHE_TTL: float = 10.0  # seconds
_fleet_prom_sync_ts: float = 0.0

MODEL_CONFIGS: dict[str, dict[str, Any]] = {
    "HPM 55": {
        "name": "HPM 55",
        "type": "Pneumatic Double Station",
        "status": "active",
        "icon": "bx-flame",
        "badge_color": "primary",
        "description": (
            "Mesin heatpress pneumatik double station bertekanan tinggi untuk transfer sublimasi, "
            "sablon DTF, dan heat seal presisi."
        ),
        "specs": {
            "system": "Pneumatic Dual-Bed Shuttle",
            "pressure": "4 - 8 Bar (Air Compressor)",
            "temp_range": "50°C - 250°C",
            "station": "Dual Platen 40 x 50 cm",
            "target_product": "Jersey, Kaos, Sublimation Garment",
        },
    },
    "AF-450": {
        "name": "AF-450",
        "type": "Automatic Flat Press 450",
        "status": "active",
        "icon": "bx-layer",
        "badge_color": "teal",
        "description": (
            "Mesin flatbed heat press otomatis seri 450 dengan pemanas presisi tinggi, "
            "auto-open elektromagnetik, dan pemantauan suhu real-time."
        ),
        "specs": {
            "system": "Electromagnetic Auto-Open Flatbed",
            "pressure": "Adjustable Mechanical Cam Clamp",
            "temp_range": "50°C - 220°C",
            "station": "Single Flatbed 40 x 50 cm",
            "target_product": "T-Shirt, Hoodies, Flat Fabric Garment",
        },
    },
    "APM-LOGO": {
        "name": "APM-LOGO",
        "type": "Auto Positioning Motion Logo",
        "status": "active",
        "icon": "bx-purchase-tag-alt",
        "badge_color": "amber",
        "description": (
            "Mesin heatpress khusus logo, badge, dan label pakaian dengan penempatan posisi otomatis "
            "(Auto Positioning Motion) dan laser guide."
        ),
        "specs": {
            "system": "Auto Positioning & Micro Press",
            "pressure": "Precision Pneumatic Micro-cylinder",
            "temp_range": "50°C - 230°C",
            "station": "Compact Platen 15 x 15 cm / Laser Pointer",
            "target_product": "Label Kerah, Logo Dada, Pocket, Patch",
        },
    },
    "comingsoon": {
        "name": "Coming Soon",
        "type": "Next-Gen Intelligent Press",
        "status": "coming_soon",
        "icon": "bx-time-five",
        "badge_color": "purple",
        "description": (
            "Slot ekspansi mesin heatpress generasi pintar masa depan dengan sensor tekanan digital "
            "terintegrasi (load cell) dan multi-zone heating."
        ),
        "specs": {
            "system": "Multi-Zone Smart Heat & IoT Load-Cell",
            "pressure": "Digital Real-time Force Feedback",
            "temp_range": "30°C - 300°C Multi-Zone",
            "station": "Smart Modular Platen",
            "target_product": "Next-Gen Expansion Line",
        },
    },
}


class FleetDeviceCreate(BaseModel):
    mac_address: str
    name: str
    mcid: Optional[str] = None
    category: Optional[str] = "Heatpress"
    device_type: Optional[str] = "ESP32"
    model: Optional[str] = "HPM 55"
    location: Optional[str] = None
    description: Optional[str] = None

    @field_validator("mac_address")
    @classmethod
    def normalize_mac(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("mcid")
    @classmethod
    def normalize_mcid(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if v else None


class FleetDeviceUpdate(BaseModel):
    name: Optional[str] = None
    mcid: Optional[str] = None
    category: Optional[str] = None
    device_type: Optional[str] = None
    model: Optional[str] = None
    location: Optional[str] = None
    description: Optional[str] = None


class FleetService:
    """Unified Heatpress IoT Fleet service backed by PAP's core 'devices' table and Prometheus."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.iot_repo = IotRepository(db)
        self.project_repo = ProjectRepository(db)
        self.prometheus = PrometheusAdapter()

    def ensure_iot_project_and_seed(self) -> Project:
        project = self.project_repo.get_by_slug("iot-dashboard")
        if not project:
            project = self.project_repo.create(
                Project(
                    slug="iot-dashboard",
                    name="IoT Dashboard",
                    description="Heatpress IoT Fleet dashboard for ESP32 device registry, status, and telemetry",
                    status="active",
                )
            )
            for dev_seed in HEATPRESS_FLEET_DEVICES_SEED:
                if not self.iot_repo.get_by_uid(dev_seed["device_uid"]):
                    created_dev = self.iot_repo.create_device(
                        Device(
                            project_id=project.id,
                            device_uid=dev_seed["device_uid"],
                            name=dev_seed["name"],
                            device_type=dev_seed["device_type"],
                            status=dev_seed["status"],
                            metadata_json=dev_seed["metadata"],
                        )
                    )
                    _, cred_hash = generate_device_credential()
                    self.iot_repo.create_credential(
                        DeviceCredential(device_id=created_dev.id, credential_hash=cred_hash)
                    )
        return project

    def _device_to_fleet_dict(self, d: Device, online_macs: Optional[set[str]] = None) -> dict[str, Any]:
        meta = d.metadata_json or {}
        mac = str(meta.get("mac_address") or d.device_uid).upper()
        is_online = (
            (mac in online_macs)
            if online_macs is not None
            else (d.status == "online")
        )
        return {
            "id": str(d.id),
            "project_id": str(d.project_id),
            "mac_address": mac,
            "device_uid": d.device_uid,
            "name": d.name or mac,
            "mcid": meta.get("mcid"),
            "category": meta.get("category", "Heatpress"),
            "device_type": d.device_type or meta.get("device_type", "ESP32"),
            "model": meta.get("model", "HPM 55"),
            "location": meta.get("location"),
            "description": meta.get("description"),
            "status": "online" if is_online else d.status,
            "online": is_online,
            "last_seen": d.last_seen_at.isoformat() if d.last_seen_at else None,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "updated_at": d.updated_at.isoformat() if d.updated_at else None,
        }

    def get_online_macs(self, force: bool = False) -> set[str]:
        global _fleet_online_cache, _fleet_online_cache_ts
        now = time.time()
        if not force and _fleet_online_cache and (now - _fleet_online_cache_ts) < _FLEET_ONLINE_CACHE_TTL:
            return _fleet_online_cache

        online: set[str] = set()
        try:
            data = self.prometheus.instant_query(f'count by (MAC) ({{__name__=~"{ALL_MQTT_METRICS}"}})')
            for r in data.get("result", []):
                metric = r.get("metric", {})
                mac = (metric.get("MAC") or metric.get("mac") or "").upper()
                if mac:
                    online.add(mac)
        except Exception:
            pass

        # Also include devices marked online in PAP database
        for d in self.iot_repo.list_devices():
            if d.status == "online":
                meta = d.metadata_json or {}
                mac = str(meta.get("mac_address") or d.device_uid).upper()
                online.add(mac)

        _fleet_online_cache = online
        _fleet_online_cache_ts = now
        return online

    def list_fleet_devices(
        self,
        skip: int = 0,
        limit: int = 100,
        search: Optional[str] = None,
        category: Optional[str] = None,
        model: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        self.ensure_iot_project_and_seed()
        all_devs = self.iot_repo.list_devices()
        online_macs = self.get_online_macs()
        items = [self._device_to_fleet_dict(d, online_macs) for d in all_devs]

        if category:
            cat_l = category.lower().strip()
            items = [i for i in items if (i.get("category") or "").lower() == cat_l]

        if model:
            mod_clean = model.replace("-", " ").lower().strip()
            items = [
                i
                for i in items
                if mod_clean in (i.get("model") or "").replace("-", " ").lower()
            ]

        if search:
            q = search.lower().strip()
            items = [
                i
                for i in items
                if q in (i.get("name") or "").lower()
                or q in (i.get("mac_address") or "").lower()
                or q in (i.get("mcid") or "").lower()
                or q in (i.get("location") or "").lower()
                or q in (i.get("model") or "").lower()
                or q in (i.get("device_type") or "").lower()
            ]

        return items[skip : skip + limit]

    def get_fleet_stats(self) -> dict[str, int]:
        devices = self.list_fleet_devices(limit=500)
        total = len(devices)
        mapped = sum(1 for d in devices if d.get("mcid") and str(d["mcid"]).strip())
        online = sum(1 for d in devices if d.get("online"))
        return {
            "total": total,
            "online": online,
            "offline": max(0, total - online),
            "mapped": mapped,
            "unmapped": max(0, total - mapped),
        }

    def get_fleet_statuses(self) -> dict[str, bool]:
        devices = self.list_fleet_devices(limit=500)
        return {d["mac_address"]: bool(d.get("online")) for d in devices}

    def sync_from_prometheus(self, force: bool = False) -> list[dict[str, Any]]:
        global _fleet_prom_sync_ts
        now = time.time()
        if not force and (now - _fleet_prom_sync_ts) < 60.0:
            return self.list_fleet_devices(limit=500)
        _fleet_prom_sync_ts = now

        project = self.ensure_iot_project_and_seed()
        try:
            data = self.prometheus.instant_query("count by (MAC, model) (sysctrl_STS)")
            results = data.get("result", [])
            for r in results:
                metric = r.get("metric", {})
                mac = (metric.get("MAC") or metric.get("mac") or "").strip().upper()
                if not mac:
                    continue
                raw_model = (metric.get("model") or "Heatpress").strip()
                clean_model = raw_model.replace("-", " ").upper()
                if "AF" in clean_model or "450" in clean_model:
                    canonical_model = "AF-450"
                    default_name = "AF-450 Auto Flat 1"
                    default_loc = "Lini 2 - Flatbed"
                    default_desc = "Automatic Flat Heat Press 450 Series"
                    default_mcid = "AF-450-01"
                elif "APM" in clean_model or "LOGO" in clean_model:
                    canonical_model = "APM-LOGO"
                    default_name = "APM-LOGO Precision 1"
                    default_loc = "Lini 3 - Apparel Logo"
                    default_desc = "Auto Positioning Motion Heat Press for Logo & Label"
                    default_mcid = "APM-01"
                elif "HPM" in clean_model or "55" in clean_model:
                    canonical_model = "HPM 55"
                    default_name = "HPM 55 Press 1"
                    default_loc = "Lini 1 - Sublimasi"
                    default_desc = "Pneumatic Double Station Heat Press"
                    default_mcid = "HP-55-01"
                else:
                    canonical_model = raw_model
                    default_name = f"{canonical_model} Press ({mac[-5:]})"
                    default_loc = "Area Produksi"
                    default_desc = "Auto-discovered from Prometheus MQTT telemetry"
                    default_mcid = f"{canonical_model}-01"

                existing = self.iot_repo.get_by_uid(mac)
                if not existing:
                    created = self.iot_repo.create_device(
                        Device(
                            project_id=project.id,
                            device_uid=mac,
                            name=default_name,
                            device_type="ESP32",
                            status="online",
                            last_seen_at=datetime.now(timezone.utc),
                            metadata_json={
                                "mac_address": mac,
                                "mcid": default_mcid,
                                "category": "Heatpress",
                                "model": canonical_model,
                                "location": default_loc,
                                "description": default_desc,
                            },
                        )
                    )
                    _, cred_hash = generate_device_credential()
                    self.iot_repo.create_credential(
                        DeviceCredential(device_id=created.id, credential_hash=cred_hash)
                    )
        except Exception:
            pass
        return self.list_fleet_devices(limit=500)

    def get_hierarchy(self) -> dict[str, Any]:
        devices = self.list_fleet_devices(limit=500)
        model_devices: dict[str, list[dict[str, Any]]] = {
            "HPM 55": [],
            "AF-450": [],
            "APM-LOGO": [],
            "comingsoon": [],
        }
        other_devices: dict[str, list[dict[str, Any]]] = {}

        for d in devices:
            mod_upper = (d.get("model") or "").upper().replace("-", " ").strip()
            if "HPM" in mod_upper or "55" in mod_upper:
                model_devices["HPM 55"].append(d)
            elif "AF" in mod_upper or "450" in mod_upper:
                model_devices["AF-450"].append(d)
            elif "APM" in mod_upper or "LOGO" in mod_upper:
                model_devices["APM-LOGO"].append(d)
            elif "COMING" in mod_upper:
                model_devices["comingsoon"].append(d)
            else:
                key = d.get("model") or "General"
                other_devices.setdefault(key, []).append(d)

        models_list: list[dict[str, Any]] = []
        for mid, cfg in MODEL_CONFIGS.items():
            devs = model_devices.get(mid, [])
            online_c = sum(1 for x in devs if x.get("online"))
            models_list.append(
                {
                    "id": mid,
                    "name": cfg["name"],
                    "category": "Heatpress",
                    "type": cfg["type"],
                    "status": cfg["status"],
                    "icon": cfg["icon"],
                    "badge_color": cfg["badge_color"],
                    "description": cfg["description"],
                    "specs": cfg["specs"],
                    "devices": devs,
                    "device_count": len(devs),
                    "online_count": online_c,
                    "offline_count": len(devs) - online_c,
                }
            )

        for custom_mod, devs in other_devices.items():
            online_c = sum(1 for x in devs if x.get("online"))
            models_list.append(
                {
                    "id": custom_mod,
                    "name": custom_mod,
                    "category": "Heatpress",
                    "type": "Custom Heatpress",
                    "status": "active",
                    "icon": "bx-chip",
                    "badge_color": "sky",
                    "description": f"Model kustom: {custom_mod}",
                    "specs": {},
                    "devices": devs,
                    "device_count": len(devs),
                    "online_count": online_c,
                    "offline_count": len(devs) - online_c,
                }
            )

        total_units = len(devices)
        total_online = sum(1 for d in devices if d.get("online"))
        return {
            "category": "Heatpress",
            "title": "Heatpress IoT Fleet Monitoring (PAP Main API)",
            "description": "Hirarki armada mesin heatpress: HPM 55, AF-450, APM-LOGO, dan Coming Soon",
            "summary": {
                "total_devices": total_units,
                "online": total_online,
                "offline": total_units - total_online,
                "active_models": 3,
                "total_models": len(models_list),
            },
            "models": models_list,
        }

    def get_single_device(self, mac_address: str) -> dict[str, Any]:
        self.ensure_iot_project_and_seed()
        mac_upper = mac_address.strip().upper()
        dev = self.iot_repo.get_by_uid(mac_upper) or self.iot_repo.get_by_uid(mac_address.strip())
        if not dev:
            for d in self.iot_repo.list_devices():
                meta = d.metadata_json or {}
                if str(meta.get("mac_address", "")).upper() == mac_upper:
                    dev = d
                    break
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        return self._device_to_fleet_dict(dev, self.get_online_macs())

    def create_fleet_device(self, payload: FleetDeviceCreate) -> dict[str, Any]:
        project = self.ensure_iot_project_and_seed()
        mac_upper = payload.mac_address.strip().upper()
        if self.iot_repo.get_by_uid(mac_upper):
            raise HTTPException(
                status_code=400,
                detail=f"Device dengan MAC {mac_upper} sudah terdaftar",
            )
        created = self.iot_repo.create_device(
            Device(
                project_id=project.id,
                device_uid=mac_upper,
                name=payload.name.strip(),
                device_type=payload.device_type or "ESP32",
                status="online",
                last_seen_at=datetime.now(timezone.utc),
                metadata_json={
                    "mac_address": mac_upper,
                    "mcid": payload.mcid,
                    "category": payload.category or "Heatpress",
                    "model": payload.model or "HPM 55",
                    "location": payload.location,
                    "description": payload.description,
                },
            )
        )
        _, cred_hash = generate_device_credential()
        self.iot_repo.create_credential(
            DeviceCredential(device_id=created.id, credential_hash=cred_hash)
        )
        return self._device_to_fleet_dict(created, self.get_online_macs())

    def update_fleet_device(self, mac_address: str, payload: FleetDeviceUpdate) -> dict[str, Any]:
        self.ensure_iot_project_and_seed()
        mac_upper = mac_address.strip().upper()
        dev = self.iot_repo.get_by_uid(mac_upper) or self.iot_repo.get_by_uid(mac_address.strip())
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")

        meta = dict(dev.metadata_json or {})
        meta["mac_address"] = mac_upper
        if payload.name is not None:
            dev.name = payload.name.strip()
        if payload.device_type is not None:
            dev.device_type = payload.device_type.strip()
        if payload.mcid is not None:
            meta["mcid"] = payload.mcid.strip() if payload.mcid else None
        if payload.category is not None:
            meta["category"] = payload.category.strip()
        if payload.model is not None:
            meta["model"] = payload.model.strip()
        if payload.location is not None:
            meta["location"] = payload.location.strip() if payload.location else None
        if payload.description is not None:
            meta["description"] = payload.description.strip() if payload.description else None

        dev.metadata_json = meta
        saved = self.iot_repo.save_device(dev)
        return self._device_to_fleet_dict(saved, self.get_online_macs())

    def delete_fleet_device(self, mac_address: str) -> dict[str, Any]:
        self.ensure_iot_project_and_seed()
        mac_upper = mac_address.strip().upper()
        dev = self.iot_repo.get_by_uid(mac_upper) or self.iot_repo.get_by_uid(mac_address.strip())
        if not dev:
            raise HTTPException(status_code=404, detail="Device not found")
        self.iot_repo.delete_device(dev)
        return {"message": f"Device {mac_upper} berhasil dihapus", "mac_address": mac_upper}

    def get_device_last_seen(self, mac_address: str) -> dict[str, Any]:
        dev_dict = self.get_single_device(mac_address)
        last_seen_iso = dev_dict.get("last_seen")
        seconds_ago: Optional[int] = None
        if last_seen_iso:
            try:
                dt = datetime.fromisoformat(last_seen_iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                seconds_ago = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
            except Exception:
                seconds_ago = None
        return {
            "mac_address": dev_dict["mac_address"],
            "online": dev_dict["online"],
            "last_seen": last_seen_iso,
            "seconds_ago": seconds_ago,
        }


# 1. Versioned PAP v1 Fleet Router (/api/v1/iot/fleet/*)
v1_fleet_router = APIRouter(prefix="/iot/fleet", tags=["IoT Fleet"])


@v1_fleet_router.get("/devices")
def v1_list_fleet_devices(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    search: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    model: Optional[str] = Query(None),
    principal: Principal = Depends(require_any_scope("iot:read", "metrics:read")),
    db: Session = Depends(get_db),
):
    data = FleetService(db).list_fleet_devices(
        skip=skip, limit=limit, search=search, category=category, model=model
    )
    return success_response(data=data, message="IoT fleet devices retrieved successfully")


@v1_fleet_router.get("/stats")
def v1_get_fleet_stats(
    principal: Principal = Depends(require_any_scope("iot:read", "metrics:read")),
    db: Session = Depends(get_db),
):
    return success_response(
        data=FleetService(db).get_fleet_stats(),
        message="IoT fleet statistics retrieved successfully",
    )


@v1_fleet_router.get("/statuses")
def v1_get_fleet_statuses(
    principal: Principal = Depends(require_any_scope("iot:read", "metrics:read")),
    db: Session = Depends(get_db),
):
    return success_response(
        data=FleetService(db).get_fleet_statuses(),
        message="IoT fleet online statuses retrieved successfully",
    )


@v1_fleet_router.get("/hierarchy")
def v1_get_fleet_hierarchy(
    principal: Principal = Depends(require_any_scope("iot:read", "metrics:read")),
    db: Session = Depends(get_db),
):
    return success_response(
        data=FleetService(db).get_hierarchy(),
        message="IoT fleet hierarchy retrieved successfully",
    )


@v1_fleet_router.post("/sync-prometheus")
def v1_sync_fleet_prometheus(
    principal: Principal = Depends(require_any_scope("iot:read", "iot:manage", "metrics:read")),
    db: Session = Depends(get_db),
):
    devices = FleetService(db).sync_from_prometheus(force=True)
    return success_response(
        data={"devices": devices, "count": len(devices)},
        message=f"Synchronized {len(devices)} fleet devices with Prometheus",
    )


# 2. Direct Compatibility Router for IoT Dashboard Web & API (/api/devices/* and /api/health)
compat_devices_router = APIRouter(tags=["IoT Dashboard Compatibility"])


@compat_devices_router.get("/api/health")
def compat_iot_health(db: Session = Depends(get_db)):
    prom = PrometheusAdapter().check_health()
    prom_ok = bool(prom.get("reachable"))
    return {
        "status": "healthy",
        "api": "ok",
        "pap_main_api": "connected",
        "prometheus": "ok" if prom_ok else "standby",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@compat_devices_router.get("/api/devices/stats")
def compat_device_stats(db: Session = Depends(get_db)):
    return FleetService(db).get_fleet_stats()


@compat_devices_router.get("/api/devices/statuses")
def compat_device_statuses(db: Session = Depends(get_db)):
    return FleetService(db).get_fleet_statuses()


@compat_devices_router.get("/api/devices/hierarchy")
def compat_device_hierarchy(db: Session = Depends(get_db)):
    return FleetService(db).get_hierarchy()


@compat_devices_router.post("/api/devices/sync-prometheus")
def compat_sync_prometheus(db: Session = Depends(get_db)):
    devices = FleetService(db).sync_from_prometheus(force=True)
    return {
        "status": "success",
        "source": "personal-api-platform",
        "message": f"Berhasil sinkronisasi {len(devices)} device dari PAP & Prometheus",
        "devices": devices,
    }


@compat_devices_router.get("/api/devices/")
@compat_devices_router.get("/api/devices", include_in_schema=False)
def compat_list_devices(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    search: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    model: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    return FleetService(db).list_fleet_devices(
        skip=skip, limit=limit, search=search, category=category, model=model
    )


@compat_devices_router.post("/api/devices/", status_code=status.HTTP_201_CREATED)
@compat_devices_router.post("/api/devices", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def compat_create_device(payload: FleetDeviceCreate, db: Session = Depends(get_db)):
    return FleetService(db).create_fleet_device(payload)


@compat_devices_router.get("/api/devices/{mac_address}")
def compat_get_device(mac_address: str, db: Session = Depends(get_db)):
    return FleetService(db).get_single_device(mac_address)


@compat_devices_router.put("/api/devices/{mac_address}")
def compat_update_device(
    mac_address: str, payload: FleetDeviceUpdate, db: Session = Depends(get_db)
):
    return FleetService(db).update_fleet_device(mac_address, payload)


@compat_devices_router.delete("/api/devices/{mac_address}")
def compat_delete_device(mac_address: str, db: Session = Depends(get_db)):
    return FleetService(db).delete_fleet_device(mac_address)


@compat_devices_router.get("/api/devices/{mac_address}/status")
def compat_get_device_status(mac_address: str, db: Session = Depends(get_db)):
    dev = FleetService(db).get_single_device(mac_address)
    return {"mac_address": dev["mac_address"], "online": dev["online"]}


@compat_devices_router.get("/api/devices/{mac_address}/last-seen")
def compat_get_device_last_seen(mac_address: str, db: Session = Depends(get_db)):
    return FleetService(db).get_device_last_seen(mac_address)


# ══════════════════════════════════════════════════════════════════════════════
# NFC IDENTITY, ROLES & LIVE TAP EVENT MANAGEMENT (HEATPRESS FLEET HUB)
# ══════════════════════════════════════════════════════════════════════════════

@compat_devices_router.get("/api/nfc/users")
def list_nfc_users():
    """Retrieve all whitelisted NFC users, roles, and status from MySQL eternal_db."""
    from app.modules.iot.nfc_service import NfcService
    try:
        users = NfcService.list_users()
        return {"status": "success", "data": users, "total": len(users)}
    except Exception as e:
        return {"status": "error", "message": str(e), "data": []}


@compat_devices_router.get("/api/nfc/users/{uid}")
def get_nfc_user_by_uid(uid: str):
    """Retrieve single NFC user profile by UID (for live ESP32 query)."""
    from app.modules.iot.nfc_service import NfcService
    try:
        user = NfcService.get_user_by_uid(uid)
        if not user:
            raise HTTPException(status_code=404, detail="Kartu tidak terdaftar")
        return {"status": "success", "data": user}
    except HTTPException:
        raise
    except Exception as e:
        return {"status": "error", "message": str(e), "data": None}


@compat_devices_router.post("/api/nfc/users")
def create_nfc_user(payload: dict):
    """Register or update an NFC user with name, username, and role."""
    from app.modules.iot.nfc_service import NfcService
    try:
        push_hw = bool(payload.get("push_to_hardware", True))
        saved = NfcService.save_user(payload, push_to_hardware=push_hw)
        return {"status": "success", "message": "Pengguna NFC berhasil disimpan!", "data": saved}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.put("/api/nfc/users/{uid}")
def update_nfc_user(uid: str, payload: dict):
    """Update role, identity, active status, or reassign NFC UID for an employee."""
    from app.modules.iot.nfc_service import NfcService
    try:
        push_hw = bool(payload.get("push_to_hardware", True))
        saved = NfcService.update_user(uid, payload, push_to_hardware=push_hw)
        return {"status": "success", "message": "Identitas karyawan & kartu NFC berhasil diperbarui!", "data": saved}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.delete("/api/nfc/users/{uid}")
def delete_nfc_user(uid: str):
    """Revoke and delete an NFC card from whitelist."""
    from app.modules.iot.nfc_service import NfcService
    try:
        ok = NfcService.delete_user(uid)
        return {"status": "success", "message": "Kartu NFC berhasil dihapus dari sistem." if ok else "Kartu tidak ditemukan."}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.get("/api/nfc/logs")
def list_nfc_logs(limit: int = Query(50, ge=1, le=200)):
    """Fetch live audit log of NFC tap events."""
    from app.modules.iot.nfc_service import NfcService
    try:
        logs = NfcService.list_access_logs(limit=limit)
        return {"status": "success", "data": logs, "total": len(logs)}
    except Exception as e:
        return {"status": "error", "message": str(e), "data": []}


@compat_devices_router.get("/api/nfc/latest-tap")
def get_latest_nfc_tap():
    """Get the most recent card tap event (for Quick-Add Card in UI)."""
    from app.modules.iot.nfc_service import NfcService
    try:
        tap = NfcService.get_latest_tap()
        return {"status": "success", "data": tap}
    except Exception as e:
        return {"status": "error", "message": str(e), "data": None}


@compat_devices_router.post("/api/nfc/tap")
@compat_devices_router.post("/api/nfc/access")
@compat_devices_router.post("/nfc/access")
def record_nfc_tap(payload: dict):
    """Record an NFC tap event directly from hardware or simulated tap."""
    from app.modules.iot.nfc_service import NfcService
    try:
        res = NfcService.record_tap_event(payload)
        return {"status": "success", "data": res}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.post("/api/nfc/users/register")
@compat_devices_router.post("/nfc/users/register")
def register_nfc_user_from_device(payload: dict):
    """Handle hardware user registration push (prevents infinite push-back loops)."""
    from app.modules.iot.nfc_service import NfcService
    try:
        saved = NfcService.save_user(payload, push_to_hardware=False)
        return {"status": "success", "message": "User registered from device", "data": saved}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.post("/api/nfc/users/delete")
@compat_devices_router.post("/nfc/users/delete")
def delete_nfc_user_from_device(payload: dict):
    """Handle hardware user deletion push (prevents infinite push-back loops)."""
    from app.modules.iot.nfc_service import NfcService
    uid = str((payload or {}).get("uid") or "").strip()
    if not uid:
        raise HTTPException(status_code=400, detail="UID wajib diisi")
    try:
        ok = NfcService.delete_user(uid, push_to_hardware=False)
        return {"status": "success", "deleted": ok, "uid": uid}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.get("/api/nfc/attendance")
def list_work_attendance(
    limit: int = Query(50, ge=1, le=200),
    device_serial: Optional[str] = Query(None),
):
    """Fetch work attendance check-in/check-out sessions."""
    from app.modules.iot.nfc_service import NfcService
    try:
        sessions = NfcService.list_attendance_sessions(limit=limit, device_serial=device_serial)
        return {"status": "success", "data": sessions, "total": len(sessions)}
    except Exception as e:
        return {"status": "error", "message": str(e), "data": []}


@compat_devices_router.get("/api/eternal/overview")
def eternal_overview(
    device_serial: str = Query("ETL-ESP32-001"),
    db: Session = Depends(get_db),
):
    """Unified Eternal Attendance & Device state synchronized with MQTT, PostgreSQL, Prometheus & Fleet."""
    from app.modules.iot.nfc_service import NfcService
    from app.services.mqtt_influx_consumer import mqtt_influx_consumer

    overview = NfcService.get_eternal_overview(device_serial=device_serial)

    try:
        mqtt_status = mqtt_influx_consumer.get_status()
    except Exception as e:
        mqtt_status = {"running": False, "connected": False, "error": str(e)}

    try:
        prom_health = PrometheusAdapter().check_health()
    except Exception as e:
        prom_health = {"reachable": False, "error": str(e)}

    try:
        fleet_stats = FleetService(db).get_fleet_stats()
    except Exception:
        fleet_stats = {}

    nodered_ok = False
    nodered_dashboards = ["server", "eternal", "pt"]
    try:
        import urllib.request as _nr_req
        nodered_base = (getattr(get_settings(), "NODERED_URL", None) or "http://nodered:1880").rstrip("/")
        with _nr_req.urlopen(f"{nodered_base}/api/dash/health", timeout=0.5) as _nr_resp:
            if 200 <= _nr_resp.status < 300:
                _nr_data = json.loads(_nr_resp.read().decode("utf-8"))
                nodered_ok = bool(_nr_data.get("ok"))
                if isinstance(_nr_data.get("dashboards"), list):
                    nodered_dashboards = _nr_data["dashboards"]
    except Exception:
        nodered_ok = False

    return {
        "status": "success",
        "data": {
            **overview,
            "server_modules": {
                "mqtt_worker": mqtt_status,
                "postgresql": {
                    "connected": True,
                    "database": "eternal_iot",
                    "tables": overview.get("db_counts", {}),
                },
                "prometheus": prom_health,
                "nodered_dashboard": {
                    "reachable": nodered_ok,
                    "status": "healthy" if nodered_ok else "standby",
                    "url_path": "/dashboard/eternal",
                    "port": 1880,
                    "dashboards": nodered_dashboards,
                    "domain": "http://nodered.homelab/dashboard/eternal",
                },
                "fleet_stats": fleet_stats,
            },
        },
    }


@compat_devices_router.get("/api/eternal/recap")
def eternal_work_recap(
    device_serial: Optional[str] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    uid: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
):
    """Employee work-hour recap, daily breakdown, and attendance sessions."""
    from app.modules.iot.nfc_service import NfcService
    try:
        recap = NfcService.get_work_recap(
            device_serial=device_serial,
            from_date=from_date,
            to_date=to_date,
            uid=uid,
            search=search,
        )
        return {"status": "success", "data": recap}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.get("/api/eternal/recap/export.csv")
def export_eternal_recap_csv(
    device_serial: Optional[str] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    uid: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
):
    """Export filtered Eternal work attendance sessions as CSV (UTF-8 BOM)."""
    import csv
    import io
    from app.modules.iot.nfc_service import NfcService

    recap = NfcService.get_work_recap(
        device_serial=device_serial,
        from_date=from_date,
        to_date=to_date,
        uid=uid,
        search=search,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID", "Device", "UID", "Nama", "Username", "Role", "Status",
        "Waktu Masuk", "Waktu Pulang", "Durasi (detik)", "Durasi (HH:MM:SS)",
        "Detail Durasi", "Suhu Masuk (C)", "Kelembapan Masuk (%)",
        "Suhu Pulang (C)", "Kelembapan Pulang (%)", "Trigger Event",
    ])
    for s in recap.get("sessions", []):
        writer.writerow([
            s.get("id"),
            s.get("device_serial"),
            s.get("uid"),
            s.get("nama"),
            s.get("username"),
            s.get("role"),
            s.get("status"),
            s.get("check_in_wib") or s.get("check_in_at"),
            s.get("check_out_wib") or s.get("check_out_at") or "",
            s.get("duration_sec") or 0,
            s.get("duration_hms") or "00:00:00",
            s.get("duration_detail") or "",
            s.get("suhu_in") if s.get("suhu_in") is not None else "",
            s.get("humidity_in") if s.get("humidity_in") is not None else "",
            s.get("suhu_out") if s.get("suhu_out") is not None else "",
            s.get("humidity_out") if s.get("humidity_out") is not None else "",
            s.get("trigger_event") or "",
        ])

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="rekap-absensi-eternal.csv"'},
    )


@compat_devices_router.post("/api/eternal/device/command")
def eternal_device_command(payload: dict):
    """Send remote attendance command (Check-In/Check-Out sync + MQTT) or sync active NFC whitelist."""
    from app.modules.iot.nfc_service import NfcService
    from app.services.mqtt_influx_consumer import mqtt_influx_consumer

    data = payload or {}
    cmd = str(data.get("cmd") or "").strip().lower()
    device_serial = str(data.get("device_serial") or "ETL-ESP32-001").strip()
    if not device_serial or device_serial.upper() == "ALL":
        device_serial = "ETL-ESP32-001"
    uid = str(data.get("uid") or "").strip() or None
    source = str(data.get("source") or "pap-web").strip()

    if cmd == "sync_users":
        res = NfcService.sync_all_users_to_device(device_serial=device_serial)
        return {
            "status": "success",
            "message": f"Sinkronisasi selesai: {res['pushed']}/{res['total']} kartu terkirim ke ESP32 ({res['device_ip']})",
            "data": res,
        }

    allowed_cmds = {"checkin", "checkout", "toggle", "on", "off", "unlock", "lock"}
    if cmd not in allowed_cmds:
        raise HTTPException(status_code=400, detail=f"Command '{cmd}' tidak dikenal")

    att_res = NfcService.remote_attendance_action(
        cmd=cmd,
        device_serial=device_serial,
        uid=uid,
        source=source,
    )

    pub = mqtt_influx_consumer.publish_command(
        "/Eternal/lock/cmd",
        {
            "cmd": att_res.get("effective_cmd") or cmd,
            "device_serial": device_serial,
            "uid": att_res.get("uid"),
            "nama": att_res.get("nama"),
            "role": att_res.get("role"),
            "source": source,
        },
    )
    mqtt_ok = bool(pub.get("ok"))
    msg = att_res.get("message") or f"Perintah '{cmd}' diproses."
    if mqtt_ok:
        msg = f"{msg} (MQTT /Eternal/lock/cmd terkirim)"

    return {
        "status": "success",
        "message": msg,
        "data": {
            **att_res,
            "mqtt_published": mqtt_ok,
            "mqtt": pub,
        },
    }


@compat_devices_router.post("/api/eternal/sessions/{session_id}/checkout")
def eternal_force_checkout(session_id: int):
    """Manually check-out an active WORKING session."""
    from app.modules.iot.nfc_service import NfcService
    try:
        res = NfcService.force_checkout_session(session_id)
        return {"status": "success", "message": f"Sesi #{session_id} berhasil di-checkout.", "data": res}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.delete("/api/eternal/sessions/{session_id}")
def eternal_delete_session(session_id: int):
    """Delete an attendance session record."""
    from app.modules.iot.nfc_service import NfcService
    try:
        ok = NfcService.delete_session(session_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Sesi absensi tidak ditemukan")
        return {"status": "success", "message": f"Sesi #{session_id} berhasil dihapus."}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@compat_devices_router.post("/api/nfc/handshake")
@compat_devices_router.post("/nfc/handshake")
def nfc_hardware_handshake(payload: dict):
    """Device online handshake confirmation."""
    return {"status": "ok", "message": "NFC Hardware Handshake Accepted", "timestamp": "now"}


# ══════════════════════════════════════════════════════════════════════════════
# INFLUXDB TIME-SERIES & IOT TELEMETRY INGESTION ENDPOINTS
# Flow: ESP32 / MQTT -> Central API Gateway (:8000) -> InfluxDB (:8086) -> Grafana (:3001)
# ══════════════════════════════════════════════════════════════════════════════

@compat_devices_router.get("/api/influx/health")
def influxdb_health():
    """Check connectivity and health of InfluxDB v2 time-series database."""
    from app.services.influxdb_service import influx_service
    return influx_service.check_health()


@compat_devices_router.post("/api/influx/write")
@compat_devices_router.post("/api/iot/telemetry/influx")
@compat_devices_router.post("/api/iot/telemetry")
async def ingest_iot_telemetry_influx(request: Request):
    """
    Ingest IoT telemetry point or NFC event into InfluxDB (:8086).
    Accepts JSON body or raw InfluxDB Line Protocol string.
    """
    from app.services.influxdb_service import influx_service

    content_type = request.headers.get("content-type", "")
    body_bytes = await request.body()

    # Case 1: Raw Line Protocol payload
    if "text/plain" in content_type or (b"=" in body_bytes and b"{" not in body_bytes[:10]):
        try:
            line = body_bytes.decode("utf-8").strip()
            ok = influx_service.write_line_protocol(line)
            return {"status": "success" if ok else "warning", "mode": "line_protocol", "written": ok}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Line protocol parse error: {e}")

    # Case 2: JSON payload
    try:
        import json
        payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON or Line Protocol payload")

    serial = payload.get("serial") or payload.get("device_serial") or payload.get("MCID") or "ETL-ESP32-001"
    name = payload.get("device") or payload.get("nama") or "Eternal"
    f = influx_service.parse_telemetry_payload(payload)
    temp, hum, heat_idx, rssi = f["temperature"], f["humidity"], f["heat_index"], f["rssi"]
    is_locked, rem_sec, uptime, heap = f["is_locked"], f["remaining_sec"], f["uptime_sec"], f["free_heap"]

    extra_tags = {}
    if "ip" in payload:
        extra_tags["ip"] = str(payload["ip"])
    if "mac" in payload:
        extra_tags["mac"] = str(payload["mac"])

    ok = influx_service.write_telemetry(
        device_serial=str(serial),
        device_name=str(name),
        temperature=temp,
        humidity=hum,
        heat_index=heat_idx,
        rssi=rssi,
        is_locked=is_locked,
        remaining_sec=rem_sec,
        uptime_sec=uptime,
        free_heap=heap,
        extra_tags=extra_tags,
    )

    # Sync to PostgreSQL eternal_iot for persistent Grafana dashboard telemetry
    try:
        from app.services.mqtt_influx_consumer import mqtt_influx_consumer
        mqtt_influx_consumer._sync_pg_telemetry(
            device_serial=str(serial),
            device_name=str(name),
            model=str(payload.get("model") or "Eternal-ESP32"),
            temp=temp,
            hum=hum,
            heat_idx=heat_idx,
            rssi=rssi,
            is_locked=is_locked,
            rem_sec=rem_sec,
            uptime=uptime,
            heap=heap,
            ip=payload.get("ip") or payload.get("MCIP"),
            mac=payload.get("mac") or payload.get("MAC"),
            ssid=payload.get("ap") or payload.get("ssid"),
            firmware=payload.get("VER"),
        )
    except Exception:
        pass

    # Update Prometheus metrics
    try:
        from app.integrations.prometheus import record_esp32_prometheus_telemetry
        record_esp32_prometheus_telemetry(
            device_serial=str(serial),
            model=str(payload.get("model") or "Eternal-ESP32"),
            temperature=temp,
            humidity=hum,
            heat_index=heat_idx,
            rssi=rssi,
            is_locked=is_locked,
            remaining_sec=rem_sec,
            uptime_sec=uptime,
            free_heap=heap,
        )
    except Exception:
        pass

    # If payload also contains NFC event, record NFC metric and audit log
    if "uid" in payload:
        uid = str(payload["uid"])
        user_name = payload.get("nama") or "Tamu"
        role = payload.get("role") or "Operator"
        action = payload.get("action") or "TAP_ON"
        influx_service.write_nfc_event(
            uid=uid,
            user_name=user_name,
            role=role,
            action=action,
            device_serial=str(serial),
            duration_sec=rem_sec or 7200,
            status=payload.get("status", "granted")
        )
        try:
            from app.integrations.prometheus import record_nfc_tap_prometheus_metric
            record_nfc_tap_prometheus_metric(device_serial=str(serial), role=role)
        except Exception:
            pass
        try:
            from app.modules.iot.nfc_service import NfcService
            NfcService.record_tap_event({
                "uid": uid,
                "nama": user_name,
                "username": payload.get("username") or "-",
                "role": role,
                "action_type": action,
                "lock_duration_sec": rem_sec or 7200,
                "device_serial": str(serial),
                "device_ip": str(payload.get("ip") or "192.168.25.104"),
            })
        except Exception:
            pass

    return {
        "status": "success" if ok else "warning",
        "database": "influxdb",
        "bucket": influx_service.bucket,
        "written": ok,
        "device": str(serial),
        "temperature": temp,
        "humidity": hum,
        "is_locked": is_locked
    }


@compat_devices_router.get("/api/influx/telemetry/latest")
def get_latest_influx_telemetry(serial: str = Query("ETL-ESP32-001")):
    """Retrieve the latest telemetry readings from InfluxDB."""
    from app.services.influxdb_service import influx_service
    res = influx_service.get_latest_telemetry(device_serial=serial)
    if not res:
        return {"status": "nodata", "message": f"No recent telemetry for device {serial}", "data": None}
    return {"status": "success", "data": res}



