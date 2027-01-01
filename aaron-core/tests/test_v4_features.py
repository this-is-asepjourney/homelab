import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Isolated temp environment with zero external network calls
tmp_dir = Path(tempfile.mkdtemp(prefix="aaron_v4_test_"))
os.environ["AARON_FALLBACK_SQLITE"] = str(tmp_dir / "aaron_v4_test.db")
os.environ["AARON_ETERNAL_SQLITE"] = str(tmp_dir / "eternal_v4_test.db")
os.environ["AARON_STORAGE_DIR"] = str(tmp_dir / "storage")
os.environ["AARON_ROUTER_PROJECTS_DIR"] = str(tmp_dir / "router_projects")
os.environ["AARON_DNS_HOSTS_PATH"] = str(tmp_dir / "homelab.hosts")
os.environ["AARON_ROUTES_JSON"] = str(tmp_dir / "routes.json")
os.environ["AARON_MQTT_ENABLED"] = "false"
os.environ["AARON_TELEGRAM_BOT_ENABLED"] = "false"
os.environ["AARON_EMBED_PERBAIKAN_IOT"] = "false"
os.environ["POSTGRES_HOST"] = "127.0.0.1"
os.environ["POSTGRES_PORT"] = "59999"
os.environ["MYSQL_HOST"] = "127.0.0.1"
os.environ["MYSQL_PORT"] = "59998"
os.environ["REDIS_HOST"] = "127.0.0.1"
os.environ["REDIS_PORT"] = "59997"
os.environ["MINIO_ENDPOINT"] = "127.0.0.1:59996"

(tmp_dir / "homelab.hosts").write_text("192.168.25.105 homelab\n", encoding="utf-8")
(tmp_dir / "routes.json").write_text(json.dumps({"domain": "homelabfa.online", "ingress": []}), encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main_mod  # noqa: E402
from app.config import settings  # noqa: E402


def run_v4_tests() -> None:
    client = TestClient(main_mod.app)
    owner_key = os.environ.get("AARON_API_KEY", settings.api_key)
    owner_headers = {"X-Aaron-Key": owner_key}

    # 1. Version & Health check
    assert settings.version == "4.0.0", f"Expected 4.0.0, got {settings.version}"
    r_h = client.get("/api/health")
    assert r_h.status_code == 200
    hj = r_h.json()
    assert hj["version"] == "4.0.0"
    assert "incidents_open" in hj

    # 2. Incident Center: create, dedup + escalate, ack, resolve + MTTR
    r1 = client.post(
        "/api/v4/incidents",
        headers=owner_headers,
        json={
            "fingerprint": "test:disk-warn",
            "source": "test-suite",
            "severity": "warn",
            "title": "Disk hampir penuh",
            "message": "Usage 86%",
            "target": "root-fs",
        },
    )
    assert r1.status_code == 200, r1.text
    inc1 = r1.json()["incident"]
    assert inc1["status"] == "open" and inc1["occurrence_count"] == 1

    # Duplicate fingerprint bumps occurrence_count & escalates severity
    r2 = client.post(
        "/api/v4/incidents",
        headers=owner_headers,
        json={
            "fingerprint": "test:disk-warn",
            "source": "test-suite",
            "severity": "critical",
            "title": "Disk hampir penuh",
            "message": "Usage 92%",
            "target": "root-fs",
        },
    )
    assert r2.status_code == 200
    inc2 = r2.json()["incident"]
    assert inc2["id"] == inc1["id"]
    assert inc2["occurrence_count"] == 2
    assert inc2["severity"] == "critical"

    r_ack = client.post(f"/api/v4/incidents/{inc1['id']}/ack", headers=owner_headers)
    assert r_ack.status_code == 200
    assert r_ack.json()["incident"]["status"] == "acknowledged"

    r_res = client.post(
        f"/api/v4/incidents/{inc1['id']}/resolve",
        headers=owner_headers,
        json={"note": "Cleaned docker build cache"},
    )
    assert r_res.status_code == 200
    resolved = r_res.json()["incident"]
    assert resolved["status"] == "resolved"
    assert resolved["mttr_sec"] is not None and resolved["mttr_sec"] >= 0

    r_list = client.get("/api/v4/incidents", headers=owner_headers)
    assert r_list.status_code == 200
    assert r_list.json()["stats"]["resolved_total"] >= 1

    # 3. Metric History + Predictive Health
    base_time = datetime.now(timezone.utc) - timedelta(hours=6)
    for i in range(6):
        ts = (base_time + timedelta(hours=i)).isoformat()
        rs = client.post(
            "/api/v4/telemetry/snapshot",
            headers=owner_headers,
            json={
                "cpu_pct": 25.0 + i * 2.0,
                "ram_pct": 68.0 + i * 2.5,   # steep ramp -> leak suspected
                "disk_pct": 60.0 + i * 0.5,  # rising disk -> finite days_to_full
                "power_watts": 18.0 if i < 5 else 42.0,  # spike on last sample
                "temp_c": 45.0 + i,
                "mqtt_rate": 12.0,
                "recorded_at": ts,
            },
        )
        assert rs.status_code == 200

    r_hist = client.get("/api/v4/telemetry/history?hours=24", headers=owner_headers)
    assert r_hist.status_code == 200
    hj2 = r_hist.json()
    assert hj2["count"] >= 6
    pred = hj2["predictions"]
    assert pred["disk_forecast"]["days_to_full"] is not None and pred["disk_forecast"]["days_to_full"] > 0
    assert pred["ram_trend"]["leak_suspected"] is True
    assert pred["power_forecast"]["projected_monthly_idr"] > 0
    assert pred["power_forecast"]["spike_detected"] is True
    assert pred["health_outlook"] == "warning"

    # 4. Forward-Auth SSO /api/auth/verify & nginx-snippet
    assert client.get("/api/auth/verify").status_code == 401
    r_ver = client.get("/api/auth/verify?min_role=owner", headers=owner_headers)
    assert r_ver.status_code == 200
    assert r_ver.headers.get("X-Aaron-User")
    assert r_ver.headers.get("X-Aaron-Role") == "owner"

    # Create viewer scoped API key and verify 403 on min_role=owner
    vk_info = main_mod.project_manager.create_api_key(
        {"name": "viewer-sso-test", "project_slug": "", "role": "viewer"},
        actor="admin",
    )
    viewer_key = vk_info["api_key"]
    r_ver_v = client.get("/api/auth/verify?min_role=owner", headers={"X-Aaron-Key": viewer_key})
    assert r_ver_v.status_code == 403

    r_snip = client.get("/api/auth/nginx-snippet?service=adminer&min_role=owner", headers=owner_headers)
    assert r_snip.status_code == 200
    assert "auth_request" in r_snip.json()["snippet"]

    # 5. Deploy Hub (status + dry-run + logs)
    r_dep_st = client.get("/api/v4/deploy/status", headers=owner_headers)
    assert r_dep_st.status_code == 200
    assert len(r_dep_st.json()["targets"]) >= 3

    r_dep = client.post(
        "/api/v4/deploy/trigger",
        headers=owner_headers,
        json={"target": "aaron-core", "dry_run": True},
    )
    assert r_dep.status_code == 200, r_dep.text
    job = r_dep.json()["job"]
    assert job["status"] == "dry_run"

    r_log = client.get(f"/api/v4/deploy/logs/{job['job_id']}", headers=owner_headers)
    assert r_log.status_code == 200
    assert any("DRY-RUN" in line for line in r_log.json()["logs"])

    # 6. Telegram ChatOps (unauthorized check + authorized commands)
    unauth = asyncio.run(main_mod.telegram_chatops.handle_command("/status", chat_id="999999"))
    assert unauth["ok"] is False and unauth["authorized"] is False

    for cmd in ("/help", "/status", "/incidents", "/eco", "/auto", "/twins"):
        rc = client.post("/api/v4/chatops/command", headers=owner_headers, json={"command": cmd})
        assert rc.status_code == 200, rc.text
        assert rc.json()["ok"] is True, f"Command {cmd} failed: {rc.json()}"

    # 7. IoT Device Twins & Watchdog
    now_iso = datetime.now(timezone.utc).isoformat()
    old_iso = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    main_mod.db_manager.execute(
        """
        INSERT INTO aaron_mqtt_logs (topic, source_group, device_id, payload_raw, payload_json, received_at)
        VALUES (%s,%s,%s,%s,%s,%s)
        """,
        """
        INSERT INTO aaron_mqtt_logs (topic, source_group, device_id, payload_raw, payload_json, received_at)
        VALUES (?,?,?,?,?,?)
        """,
        ("Eternal/telemetry", "eternal", "DEV-ONLINE-1", '{"temperature_c":28.5,"rssi":-61,"firmware":"1.4"}', '{"temperature_c":28.5,"rssi":-61,"firmware":"1.4"}', now_iso),
    )
    main_mod.db_manager.execute(
        """
        INSERT INTO aaron_mqtt_logs (topic, source_group, device_id, payload_raw, payload_json, received_at)
        VALUES (%s,%s,%s,%s,%s,%s)
        """,
        """
        INSERT INTO aaron_mqtt_logs (topic, source_group, device_id, payload_raw, payload_json, received_at)
        VALUES (?,?,?,?,?,?)
        """,
        ("Eternal/telemetry", "eternal", "DEV-OFFLINE-1", '{"temperature_c":31.0}', '{"temperature_c":31.0}', old_iso),
    )

    r_tw = client.get("/api/v4/iot/twins", headers=owner_headers)
    assert r_tw.status_code == 200
    tw_data = r_tw.json()
    by_serial = {d["device_serial"]: d for d in tw_data["devices"]}
    assert by_serial["DEV-ONLINE-1"]["connectivity"] == "online"
    assert by_serial["DEV-OFFLINE-1"]["connectivity"] == "offline"

    r_wd = client.post("/api/v4/iot/twins/check-watchdog", headers=owner_headers)
    assert r_wd.status_code == 200
    wd = r_wd.json()
    assert wd["offline_detected"] >= 1
    assert any(t["device_serial"] == "DEV-OFFLINE-1" for t in wd["incidents_triggered"])

    # 8. Static UI sanity check
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    for marker in ("v4.0", 'id="aaronSidebar"', 'id="btnSidebarToggle"', 'id="tab-v4"', "v4.js"):
        assert marker in html, f"Missing UI marker in index.html: {marker}"

    print("ALL AARON CORE v4.0 FEATURE TESTS PASSED!")


if __name__ == "__main__":
    run_v4_tests()
