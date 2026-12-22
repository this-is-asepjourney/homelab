import os
import sys
import tempfile
from pathlib import Path

# Configure isolated SQLite fallback & disable live MQTT socket before importing app
tmp_dir = Path(tempfile.mkdtemp(prefix="aaron_test_"))
os.environ["AARON_FALLBACK_SQLITE"] = str(tmp_dir / "aaron_test.db")
os.environ["AARON_MQTT_ENABLED"] = "false"
os.environ["POSTGRES_HOST"] = "127.0.0.1"
os.environ["POSTGRES_PORT"] = "59999"  # force fast SQLite fallback in unit tests
os.environ["MYSQL_HOST"] = "127.0.0.1"
os.environ["MYSQL_PORT"] = "59998"
os.environ["REDIS_HOST"] = "127.0.0.1"
os.environ["REDIS_PORT"] = "59997"
os.environ["MINIO_ENDPOINT"] = "127.0.0.1:59996"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db_manager import AaronDBManager  # noqa: E402
from app.mqtt_hub import AaronMQTTHub, classify_mqtt_message  # noqa: E402
from app.service_manager import AaronServiceManager  # noqa: E402
from app.storage_manager import AaronStorageManager  # noqa: E402


def run_all_tests() -> None:
    db = AaronDBManager()
    assert db.backend == "sqlite", f"Expected sqlite fallback, got {db.backend}"

    # 1. Service Registry & Web Apps CRUD
    mqtt_hub = AaronMQTTHub(db)
    svc_mgr = AaronServiceManager(db, mqtt_hub)
    services = svc_mgr.list_services()
    assert len(services) >= 20, f"Expected >=20 seeded services, got {len(services)}"

    created = svc_mgr.upsert_service({
        "slug": "test-webapp",
        "name": "Test Web App",
        "category": "web-app",
        "internal_url": "http://host.docker.internal:3999",
        "local_domain": "test.homelab",
        "public_domain": "test.homelabfa.com",
        "port": 3999,
    })
    assert created["slug"] == "test-webapp"
    assert svc_mgr.delete_service("test-webapp") is True

    # 2. Topology Graph ("Garis Semut")
    topo = svc_mgr.build_topology()
    assert len(topo["nodes"]) >= 15
    assert len(topo["edges"]) >= 18
    assert any(n["id"] == "aaron-core" and n.get("featured") for n in topo["nodes"])

    # 3. MQTT Classification, Ingest & History Query
    meta = classify_mqtt_message("Eternal/telemetry", {"device_serial": "ETL-ESP32-001", "event": "TEMP_READ"})
    assert meta["source_group"] == "eternal"
    assert meta["device_id"] == "ETL-ESP32-001"

    mqtt_hub.ingest_message("Eternal/telemetry", '{"device_serial":"ETL-ESP32-001","temp":28.4,"event":"TELEMETRY"}')
    mqtt_hub.ingest_message("company/pt/_collector/machine/SSE-03A", '{"machine_id":"SSE-03A","status":"RUN"}')

    et_logs = db.query_mqtt_logs(source_group="eternal", limit=10)
    assert len(et_logs) == 1 and et_logs[0]["device_id"] == "ETL-ESP32-001"
    pt_logs = db.query_mqtt_logs(source_group="pt", limit=10)
    assert len(pt_logs) == 1 and pt_logs[0]["device_id"] == "SSE-03A"

    # 4. Legacy SQLite (psm.db) Inspection via Aaron DB Manager
    engines = db.inspect_all_engines()
    assert engines["sqlite_legacy"]["status"] == "online"
    assert engines["sqlite_legacy"]["table_count"] >= 10

    # 5. Storage Overview
    st_mgr = AaronStorageManager()
    st_ov = st_mgr.overview()
    assert st_ov["local"]["file_count"] >= 2

    print("ALL AARON CORE UNIT TESTS PASSED!")


if __name__ == "__main__":
    run_all_tests()
