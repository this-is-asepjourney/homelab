import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# Configure isolated temp paths & disable external network calls before importing app
tmp_dir = Path(tempfile.mkdtemp(prefix="aaron_v2_test_"))
os.environ["AARON_FALLBACK_SQLITE"] = str(tmp_dir / "aaron_test.db")
os.environ["AARON_ETERNAL_SQLITE"] = str(tmp_dir / "eternal_test.db")
os.environ["AARON_STORAGE_DIR"] = str(tmp_dir / "storage")
os.environ["AARON_ROUTER_PROJECTS_DIR"] = str(tmp_dir / "router_projects")
os.environ["AARON_DNS_HOSTS_PATH"] = str(tmp_dir / "homelab.hosts")
os.environ["AARON_ROUTES_JSON"] = str(tmp_dir / "routes.json")
os.environ["AARON_MQTT_ENABLED"] = "false"
os.environ["POSTGRES_HOST"] = "127.0.0.1"
os.environ["POSTGRES_PORT"] = "59999"
os.environ["MYSQL_HOST"] = "127.0.0.1"
os.environ["MYSQL_PORT"] = "59998"
os.environ["REDIS_HOST"] = "127.0.0.1"
os.environ["REDIS_PORT"] = "59997"
os.environ["MINIO_ENDPOINT"] = "127.0.0.1:59996"
os.environ["PERBAIKAN_DATABASE_URL"] = f"sqlite:///{(tmp_dir / 'perbaikan_test.db').as_posix()}"
os.environ["PERBAIKAN_PHOTO_STORAGE"] = str(tmp_dir / "repair_photos")
os.environ["PERBAIKAN_ADMIN_USER"] = "admin"
os.environ["PERBAIKAN_ADMIN_PASSWORD"] = "ChangeMe123!"
os.environ["AARON_EMBED_PERBAIKAN_IOT"] = "true"

# Seed temp routing files
(tmp_dir / "homelab.hosts").write_text("192.168.25.105 homelab\n", encoding="utf-8")
(tmp_dir / "routes.json").write_text(json.dumps({"domain": "homelabfa.online", "ingress": []}), encoding="utf-8")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.auth import (  # noqa: E402
    authenticate_user,
    bind_auth_db,
    check_project_access,
    create_session_token,
    hash_password,
    has_role,
    revoke_session_token,
    verify_credentials,
    verify_password,
    verify_session_payload,
    verify_session_token,
)
from app.db_manager import AaronDBManager  # noqa: E402
from app.docker_manager import AaronDockerManager, _extract_dep_hosts, _extract_dep_targets  # noqa: E402
from app.efficiency_engine import AaronEfficiencyEngine, PROTECTED_CONTAINERS  # noqa: E402
from app.eternal_manager import AaronEternalManager  # noqa: E402
from app.mqtt_hub import AaronMQTTHub, classify_mqtt_message  # noqa: E402
from app.notifier import AaronNotifier  # noqa: E402
from app.project_manager import AaronProjectManager  # noqa: E402
from app.redis_store import AaronRedisStore  # noqa: E402
from app.router_sync import AaronRouterSync  # noqa: E402
from app.rule_engine import AaronRuleEngine, is_in_quiet_hours  # noqa: E402
from app.service_manager import AaronServiceManager  # noqa: E402
from app.storage_manager import AaronStorageManager  # noqa: E402
from app.telemetry_manager import AaronTelemetryManager  # noqa: E402


def run_all_tests() -> None:
    # 1. Tahap 1: Auth
    assert verify_credentials("admin", "aaron123") is True
    assert verify_credentials("admin", "wrong") is False
    tok = create_session_token("admin")
    assert verify_session_token(tok) == "admin"
    assert verify_session_token(tok + "tampered") is None
    tok_payload = verify_session_payload(tok)
    assert tok_payload is not None and tok_payload.get("jti")
    assert revoke_session_token(tok) is True
    assert verify_session_token(tok) is None

    # 2. DB Control Plane + Notifier + Rule Engine + MQTT Hub
    db = AaronDBManager()
    assert db.backend == "sqlite"
    notifier = AaronNotifier(db)
    rules = AaronRuleEngine(db, notifier)
    mqtt_hub = AaronMQTTHub(db, rule_engine=rules)
    svc_mgr = AaronServiceManager(db, mqtt_hub, notifier=notifier)

    # Seeded rules exist
    seeded_rules = rules.list_rules()
    assert len(seeded_rules) >= 2

    # 3. Tahap 3: MQTT Ingest triggers Rule Engine ('Eternal Suhu Tinggi (>35C)')
    meta = classify_mqtt_message("Eternal/telemetry", {"device_serial": "ETL-ESP32-001", "temperature_c": 38.5})
    assert meta["source_group"] == "eternal"
    mqtt_hub.ingest_message("Eternal/telemetry", '{"device_serial":"ETL-ESP32-001","temperature_c":38.5,"event":"HOT"}')
    et_logs = db.query_mqtt_logs(source_group="eternal", limit=10)
    assert len(et_logs) == 1
    updated_rules = rules.list_rules()
    hot_rule = next(r for r in updated_rules if "Suhu" in r["name"])
    assert int(hot_rule["trigger_count"]) >= 1, f"Expected rule trigger_count >= 1, got {hot_rule}"

    # 4. Tahap 3: MQTT Retention Pruning
    prune_res = db.prune_old_mqtt_logs(retention_days=30)
    assert prune_res["ok"] is True

    # 5. Tahap 2: Read-Only SQL Query Runner (allows SELECT, blocks DROP/DELETE)
    res_q = db.run_readonly_query("sqlite", "psm.db", "SELECT name FROM sqlite_master WHERE type='table' LIMIT 5")
    assert res_q["row_count"] >= 1
    try:
        db.run_readonly_query("sqlite", "psm.db", "DROP TABLE users")
        raise AssertionError("DROP TABLE should have been blocked!")
    except ValueError:
        pass

    # 6. Tahap 2: Legacy psm.db Migration
    mig = db.migrate_legacy_psm()
    assert mig["ok"] is True

    # 7. Tahap 2: One-Click Auto-Routing (Nginx + DNS + Cloudflare)
    rs = AaronRouterSync(db)
    sync_out = rs.sync_service_routes({
        "slug": "kasir-test",
        "name": "Kasir Test",
        "internal_url": "http://host.docker.internal:3210",
        "local_domain": "kasir-test.homelab",
        "public_domain": "kasir-test.homelabfa.online",
    })
    assert sync_out["nginx"] == "kasir-test.homelab.conf"
    assert (tmp_dir / "router_projects" / "kasir-test.homelab.conf").exists()
    assert "kasir-test.homelab" in (tmp_dir / "homelab.hosts").read_text(encoding="utf-8")
    assert "kasir-test.homelabfa.online" in (tmp_dir / "routes.json").read_text(encoding="utf-8")
    rm_out = rs.remove_service_routes("kasir-test", public_domain="kasir-test.homelabfa.online")
    assert rm_out["nginx_deleted"] is True and rm_out["cloudflare_deleted"] is True

    # 8. Tahap 1: Compressed DB Backup & Notifier Test
    st_mgr = AaronStorageManager()
    bk = st_mgr.backup_database_dump(db, engine="postgresql", target_db="aaron_core")
    assert bk["ok"] is True and bk["size_bytes"] > 0
    alert_res = asyncio.run(notifier.send_alert("Test", "Hello", force=True))
    assert alert_res["sent"] is True

    # 9. Tahap 2: Docker Manager graceful offline check
    dk = AaronDockerManager(db)
    dk_res = asyncio.run(dk.list_containers())
    assert dk_res["status"] in ("online", "unavailable")

    # 10. Topology & updated homelab schema check
    svcs_by_slug = {s["slug"]: s for s in svc_mgr.list_services()}
    assert "atlaspedia" in svcs_by_slug and svcs_by_slug["atlaspedia"]["public_domain"].endswith("homelabfa.online")
    assert "dozzle" in svcs_by_slug and svcs_by_slug["dozzle"]["internal_url"] == "http://dozzle:8080"
    topo = svc_mgr.build_topology()
    assert len(topo["nodes"]) >= 19 and len(topo["edges"]) >= 24
    node_map = {n["id"]: n for n in topo["nodes"]}
    for nid in ("dozzle", "coolify", "cloudflared", "web-apps"):
        assert nid in node_map, f"Missing topology node: {nid}"
    assert any(a["slug"] == "atlaspedia" for a in node_map["web-apps"].get("apps", []))
    assert any(e["from"] == "aaron-core" and e["to"] == "cloudflared" for e in topo["edges"])

    # 11. Collaboration Tahap 1: Multi-user RBAC, Projects, Scoped API Keys & Audit Trail
    bind_auth_db(db)
    pw_h = hash_password("secret123")
    assert verify_password("secret123", pw_h) is True
    assert verify_password("wrong", pw_h) is False

    pm = AaronProjectManager(db)
    seeded_projects = pm.list_projects()
    assert any(p["slug"] == "homelab-core" for p in seeded_projects)

    dev = pm.create_user({"username": "budi", "password": "password123", "display_name": "Budi Dev", "role": "developer"}, actor="admin")
    assert dev["username"] == "budi" and "password_hash" not in dev
    auth_budi = authenticate_user("budi", "password123")
    assert auth_budi is not None and auth_budi["role"] == "developer"
    assert has_role(auth_budi, "developer") is True and has_role(auth_budi, "owner") is False

    proj = pm.upsert_project({
        "slug": "smart-farm",
        "name": "Smart Farm IoT",
        "description": "Kolaborasi sensor kelembaban tanah",
        "mqtt_prefix": "smart-farm/#",
        "service_slugs": ["mosquitto", "nodered"],
    }, actor="budi")
    assert proj["slug"] == "smart-farm" and "mosquitto" in proj["service_slugs"]

    pm.upsert_member("smart-farm", "budi", "developer", actor="admin")
    assert check_project_access(auth_budi, "smart-farm", "developer") is True

    key_res = pm.create_api_key({"name": "smart-farm-ci", "project_slug": "smart-farm", "role": "developer"}, actor="admin")
    assert key_res["api_key"].startswith("aak_")
    key_list = pm.list_api_keys(project_slug="smart-farm")
    assert len(key_list) == 1 and "key_hash" not in key_list[0] and "api_key" not in key_list[0]

    # Audit trail filtered by project and actor
    sf_events = db.get_events(limit=20, project_slug="smart-farm")
    assert len(sf_events) >= 2 and all(e["project_slug"] == "smart-farm" for e in sf_events)
    budi_events = db.get_events(limit=20, actor="budi")
    assert any(e["event_type"] == "project_upserted" for e in budi_events)

    pm.revoke_api_key(key_res["id"], actor="admin")
    revoked_list = pm.list_api_keys(project_slug="smart-farm")
    assert bool(revoked_list[0]["is_active"]) is False

    # Cleanup test project
    pm.delete_project("smart-farm", actor="admin")

    # 12. MQTT_DATA_SPEC.md (VER 3.4.0) compliance checks
    ignored = mqtt_hub.ingest_message("/Eternal/lock", "")
    assert ignored.get("ignored") is True

    m_sys_off = mqtt_hub.ingest_message("/SysCtrl", json.dumps({
        "MCID": "ETL-ESP32-001", "MAC": "88:57:21:8E:59:54", "device": "Eternal",
        "STS": "OFF", "online": 0, "disconnect_reason": "LWT_CONNECTION_LOST",
    }))
    assert m_sys_off["source_group"] == "eternal" and m_sys_off["event_type"] == "LWT_CONNECTION_LOST"

    m_suhu = mqtt_hub.ingest_message("/Eternal/suhu", json.dumps({
        "MCID": "ETL-ESP32-001", "device": "Eternal", "suhu": 36.2, "humidity": 62.0,
    }))
    assert m_suhu["event_type"] == "thermal" and m_suhu["device_id"] == "ETL-ESP32-001"

    m_pt = mqtt_hub.ingest_message("/Eternal/Power_time", json.dumps({
        "MCID": "ETL-ESP32-001", "device": "Eternal", "chip_temp": 72.5, "ram_used_pct": 43.1,
    }))
    assert m_pt["event_type"] == "power_health"

    m_att_st = mqtt_hub.ingest_message("/Eternal/attendance/status", json.dumps({
        "MCID": "ETL-ESP32-001", "device": "Eternal", "work_active": 1, "work_status": "WORKING",
        "active_uid": "A3F72B91", "active_user": "Budi Santoso",
    }))
    assert m_att_st["event_type"] == "WORKING"

    m_att = mqtt_hub.ingest_message("/Eternal/attendance", json.dumps({
        "MCID": "ETL-ESP32-001", "device": "Eternal", "event": "WORK_CHECK_OUT",
        "uid": "A3F72B91", "nama": "Budi Santoso", "work_duration_sec": 29160,
    }))
    assert m_att["event_type"] == "WORK_CHECK_OUT"

    m_rfid = mqtt_hub.ingest_message("/Eternal/rfid", json.dumps({
        "MCID": "ETL-ESP32-001", "device": "Eternal", "uid": "DEADBEEF",
        "status": "denied", "action": "NFC_DENIED",
    }))
    assert m_rfid["event_type"] == "NFC_DENIED"

    rules_after = {r["name"]: int(r["trigger_count"]) for r in rules.list_rules()}
    assert rules_after["Eternal Suhu DHT11 Tinggi (>35C)"] >= 1
    assert rules_after["Eternal Chip Temp Tinggi (>70C)"] >= 1
    assert rules_after["Eternal Offline / LWT Alert"] >= 1
    assert rules_after["Eternal Kartu RFID Ditolak"] >= 1

    # 13. DNS & Cloudflare Route Manager tests
    added = rs.upsert_dns_route({
        "subdomain": "demo",
        "service": "http://host.docker.internal:3999",
        "note": "Demo Project (OTP)",
        "sync_local": True,
        "sync_cloudflare": False,
    }, actor="admin")
    assert added["ok"] is True and added["hostname"].startswith("demo.")
    dns_list = rs.list_dns_routes()
    assert any(r["hostname"] == added["hostname"] and r["otp_recommended"] is True for r in dns_list["public_routes"])
    assert any(h["hostname"] == "demo.homelab" for h in dns_list["local_hosts"])
    renamed = rs.upsert_dns_route({
        "old_hostname": added["hostname"],
        "subdomain": "demo-fixed",
        "service": "http://host.docker.internal:4000",
        "note": "Demo Fixed",
        "sync_local": False,
        "sync_cloudflare": False,
    }, actor="admin")
    assert renamed["ok"] is True and renamed["action"] == "renamed"
    after_rename = {r["hostname"]: r["service"] for r in rs.list_dns_routes()["public_routes"]}
    assert added["hostname"] not in after_rename and after_rename[renamed["hostname"]] == "http://host.docker.internal:4000"
    deleted = rs.delete_dns_route(renamed["hostname"], actor="admin")
    assert deleted["ok"] is True

    # 14. Smart URL/Domain auto-healing on sync_service_routes
    assert rs.normalize_internal_url("192.168.25.105:3105") == "http://192.168.25.105:3105"
    assert rs.normalize_internal_url("localhost:3200") == "http://host.docker.internal:3200"
    assert rs.normalize_public_domain("atlaspedia.homelab.com", "atlaspedia").startswith("atlaspedia.")
    assert not rs.normalize_public_domain("atlaspedia.homelab.com", "atlaspedia").endswith("homelab.com")
    healed = rs.sync_service_routes({
        "slug": "atlaspedia",
        "name": "AtlasPedia",
        "internal_url": "192.168.25.105:3105",
        "public_domain": "atlaspedia.homelab.com",
    }, push_cloudflare=False)
    assert healed["internal_url"] == "http://192.168.25.105:3105"
    assert healed["nginx"] == "atlaspedia.homelab.conf"
    assert "added:" in healed["cloudflare"]
    assert len(healed["auto_healed"]) >= 2

    # 15. Dedicated /login redirect, adaptive cookie, jti revocation & auth routes
    from fastapi.testclient import TestClient
    from app.main import app as fastapi_app

    client = TestClient(fastapi_app)
    r_root = client.get("/", follow_redirects=False)
    assert r_root.status_code == 302 and r_root.headers["location"] == "/login"

    r_login_page = client.get("/login", follow_redirects=False)
    assert r_login_page.status_code == 200
    assert "loginForm" in r_login_page.text and "aaron123" not in r_login_page.text

    r_login = client.post("/api/auth/login", json={"username": "admin", "password": os.environ.get("AARON_ADMIN_PASSWORD", "aaron123")})
    assert r_login.status_code == 200
    assert "aaron_session" in r_login.cookies
    old_cookie_val = r_login.cookies["aaron_session"]
    assert "no-store" in r_login.headers.get("cache-control", "")

    r_status = client.get("/api/auth/status")
    assert r_status.status_code == 200 and r_status.json()["authenticated"] is True
    assert "no-store" in r_status.headers.get("cache-control", "")

    r_dash = client.get("/", follow_redirects=False)
    assert r_dash.status_code == 200

    r_logout = client.post("/api/auth/logout")
    assert r_logout.status_code == 200 and r_logout.json()["redirect"] == "/login"

    # Replaying revoked cookie must be rejected
    client.cookies.set("aaron_session", old_cookie_val)
    r_replay = client.get("/api/auth/status")
    assert r_replay.status_code == 200 and r_replay.json()["authenticated"] is False

    # 16. Real-time Docker Auto-Discovery Topology Engine
    deps = _extract_dep_hosts([
        "POSTGRES_HOST=postgres",
        "POSTGRES_PASSWORD=super_secret_should_not_leak",
        "DATABASE_URL=postgresql://admin:ultra_secret@timescaledb:5432/tio",
        "REDIS_URL=redis://:redis_secret@redis:6379/0",
        "MQTT_BROKER_HOST=mosquitto",
        "RANDOM_SECRET=not_included",
    ])
    assert deps == {"postgres": "sql", "timescaledb": "sql", "redis": "redis", "mosquitto": "mqtt"}
    assert all("secret" not in k and "secret" not in v for k, v in deps.items())

    # Register a temporary route for demo-api on port 3999 so cloudflared edge matching is tested
    rs.upsert_dns_route({"subdomain": "demo-api", "service": "http://host.docker.internal:3999", "note": "Demo API"}, actor="admin")
    mock_containers = [
        {"id": "c1", "name": "cloudflared", "image": "cloudflare/cloudflared", "state": "running", "health": "", "public_ports": [], "ports": "", "networks": ["homelab"], "project": "homelab", "service": "cloudflared", "dep_hosts": {}},
        {"id": "c2", "name": "aaron-core", "image": "homelab-aaron-core", "state": "running", "health": "healthy", "public_ports": [8090], "ports": "8090->8090/tcp", "networks": ["homelab"], "project": "homelab", "service": "aaron-core", "dep_hosts": {"postgres": "sql", "redis": "redis", "mosquitto": "mqtt"}},
        {"id": "c3", "name": "postgres", "image": "postgres:16-alpine", "state": "running", "health": "healthy", "public_ports": [5432], "ports": "5432->5432/tcp", "networks": ["homelab"], "project": "homelab", "service": "postgres", "dep_hosts": {}},
        {"id": "c4", "name": "redis", "image": "redis:7-alpine", "state": "running", "health": "healthy", "public_ports": [], "ports": "6379/tcp", "networks": ["homelab"], "project": "homelab", "service": "redis", "dep_hosts": {}},
        {"id": "c5", "name": "mosquitto", "image": "eclipse-mosquitto", "state": "running", "health": "", "public_ports": [1883], "ports": "1883->1883/tcp", "networks": ["homelab"], "project": "homelab", "service": "mosquitto", "dep_hosts": {}},
        {"id": "c6", "name": "nodered", "image": "nodered/node-red", "state": "running", "health": "healthy", "public_ports": [1880], "ports": "1880->1880/tcp", "networks": ["homelab"], "project": "homelab", "service": "nodered", "dep_hosts": {"mosquitto": "mqtt", "aaron-core": "http"}},
        {"id": "c7", "name": "tio-backend", "image": "tio-backend", "state": "restarting", "health": "", "public_ports": [8010], "ports": "8010->8010/tcp", "networks": ["tio"], "project": "tio", "service": "backend", "dep_hosts": {"postgres": "sql"}},
        {"id": "c8", "name": "demo-api", "image": "demo/api:latest", "state": "running", "health": "healthy", "public_ports": [3999], "ports": "3999->3000/tcp", "networks": ["homelab"], "project": "demo", "service": "demo-api", "dep_hosts": {"postgres": "sql"}},
    ]
    live_topo = svc_mgr.build_topology(mode="live", runtime_snapshot={"available": True, "containers": mock_containers})
    assert live_topo["mode"] == "live" and live_topo["live_docker"] is True
    live_nodes = {n["id"]: n for n in live_topo["nodes"]}
    assert "demo-api" in live_nodes and live_nodes["demo-api"]["status"] == "online"
    assert "tio-backend" in live_nodes and live_nodes["tio-backend"]["status"] == "offline"
    assert any(e["from"] == "demo-api" and e["to"] == "postgres" and e["state"] == "active" for e in live_topo["edges"])
    assert any(e["from"] == "cloudflared" and e["to"] == "demo-api" for e in live_topo["edges"])
    assert any(e["from"] == "tio-backend" and e["to"] == "postgres" and e["state"] == "broken" for e in live_topo["edges"])

    # Removing demo-api from snapshot automatically removes its node and edges
    shrunk_topo = svc_mgr.build_topology(mode="live", runtime_snapshot={"available": True, "containers": mock_containers[:-1]})
    shrunk_ids = {n["id"] for n in shrunk_topo["nodes"]}
    assert "demo-api" not in shrunk_ids
    assert all(e["from"] != "demo-api" and e["to"] != "demo-api" for e in shrunk_topo["edges"])
    rs.delete_dns_route(f"demo-api.{os.environ.get('CLOUDFLARE_DOMAIN', 'homelabfa.online')}", actor="admin")

    # Compact mode still preserves full static overview
    compact_topo = svc_mgr.build_topology(mode="compact")
    assert compact_topo["mode"] == "compact" and len(compact_topo["nodes"]) >= 19

    # 17. Eternal IoT PostgreSQL Single-Writer Integration Tests
    em = AaronEternalManager(db)
    assert em.backend == "sqlite"
    assert em.handle_mqtt_message("/SysCtrl", {
        "MCID": "ETL-ESP32-001", "MAC": "88:57:21:8E:59:54", "device": "Eternal",
        "VER": "3.4.0", "STS": "ON", "online": 1, "MCIP": "192.168.25.104",
        "ssid": "TestNet", "rssi": -58, "signal_quality": "Sangat Kuat",
    })["action"] == "sysctrl_updated"
    assert em.handle_mqtt_message("/Eternal/Power_time", {
        "MCID": "ETL-ESP32-001", "device": "Eternal", "uptime_sec": 3600,
        "free_heap": 186480, "chip_temp": 46.7, "cpu_mhz": 160,
        "ram_used_pct": 43.1, "mem_used_pct": 84.9, "device_health": "OPTIMAL",
    })["action"] == "power_time_updated"

    # Downsampling check: 2 same-temp packets < 60s -> 1 row; >= 0.5 C jump -> 2 rows
    assert em.handle_mqtt_message("/Eternal/suhu", {"MCID": "ETL-ESP32-001", "suhu": 28.0, "humidity": 60.0})["action"] == "telemetry_logged"
    assert em.handle_mqtt_message("/Eternal/suhu", {"MCID": "ETL-ESP32-001", "suhu": 28.2, "humidity": 60.5})["action"] == "telemetry_downsampled"
    assert em.handle_mqtt_message("/Eternal/suhu", {"MCID": "ETL-ESP32-001", "suhu": 28.8, "humidity": 61.0})["action"] == "telemetry_logged"
    tel_rows = em._query("SELECT * FROM iot_telemetry_logs", "SELECT * FROM iot_telemetry_logs")
    assert len(tel_rows) == 2

    # /Eternal/attendance/status updates device_locks ONLY (no session/log rows created)
    assert em.handle_mqtt_message("/Eternal/attendance/status", {
        "MCID": "ETL-ESP32-001", "work_active": 1, "work_status": "WORKING",
        "active_uid": "A3F72B91", "active_user": "Budi Santoso", "work_elapsed_sec": 120,
    })["action"] == "lock_status_updated"
    assert len(em.get_summary()["sessions"]) == 0

    # /Eternal/attendance Check-In -> WORKING, Check-Out -> COMPLETED, replay offline -> deduplicated
    ci_pkt = {
        "MCID": "ETL-ESP32-001", "event": "WORK_CHECK_IN", "session_id": 77,
        "uid": "A3F72B91", "nama": "Budi Santoso", "username": "budi_s", "role": "Operator",
        "work_status": "WORKING", "check_in_time": "Senin, 28 Desember 2026 08:00:00 WIB",
        "suhu_in": 27.5, "humidity_in": 60.0,
    }
    co_pkt = {
        "MCID": "ETL-ESP32-001", "event": "WORK_CHECK_OUT", "session_id": 77,
        "uid": "A3F72B91", "nama": "Budi Santoso", "username": "budi_s", "role": "Operator",
        "work_status": "COMPLETED", "check_in_time": "Senin, 28 Desember 2026 08:00:00 WIB",
        "check_out_time": "Senin, 28 Desember 2026 16:30:00 WIB", "work_duration_sec": 30600,
        "work_duration_hms": "08:30:00", "overtime_sec": 1800, "overtime_hms": "00:30:00",
        "suhu_out": 28.8, "humidity_out": 61.0, "user_total_work_sec": 30600, "user_total_sessions": 1,
    }
    assert em.handle_mqtt_message("/Eternal/attendance", ci_pkt)["action"] == "attendance_working"
    assert em.handle_mqtt_message("/Eternal/attendance", co_pkt)["action"] == "attendance_completed"
    assert em.handle_mqtt_message("/Eternal/attendance", co_pkt)["action"] == "attendance_duplicate_skipped"
    summ = em.get_summary()
    assert summ["totals"]["total_sessions"] == 1 and summ["totals"]["completed_sessions"] == 1
    assert summ["totals"]["total_work_hms"] == "08:30:00"
    assert any(u["uid"] == "A3F72B91" and int(u["total_sessions"]) >= 1 for u in summ["users"])

    # /Eternal/rfid registered + denied
    em.handle_mqtt_message("/Eternal/rfid", {"MCID": "ETL-ESP32-001", "uid": "NEWCARD1", "status": "registered", "action": "REGISTER_USER", "nama": "Siti", "username": "siti", "role": "Admin"})
    em.handle_mqtt_message("/Eternal/rfid", {"MCID": "ETL-ESP32-001", "uid": "DEADBEEF", "status": "denied", "action": "NFC_DENIED"})
    assert any(u["uid"] == "NEWCARD1" for u in em.list_users())

    # Open session -> Force Check-Out -> Delete -> CSV export
    em.handle_mqtt_message("/Eternal/attendance", {
        "MCID": "ETL-ESP32-001", "event": "WORK_CHECK_IN", "session_id": 78,
        "uid": "NEWCARD1", "nama": "Siti", "username": "siti", "role": "Admin",
        "work_status": "WORKING", "check_in_time": "Senin, 28 Desember 2026 09:00:00 WIB",
    })
    open_sess = next(s for s in em.get_summary()["sessions"] if s["status"] == "WORKING")
    fco = em.force_checkout_session(open_sess["id"], actor="admin")
    assert fco["ok"] is True
    csv_out = em.export_sessions_csv()
    assert "Budi Santoso" in csv_out and "08:30:00" in csv_out and "overtime_hms" in csv_out
    assert em.delete_session(open_sess["id"], actor="admin")["ok"] is True

    # Test /api/eternal/* endpoints with X-Aaron-Key
    api_headers = {"X-Aaron-Key": os.environ.get("AARON_API_KEY", "aaron-homelab-key-2026")}
    r_es = client.get("/api/eternal/summary", headers=api_headers)
    assert r_es.status_code == 200 and r_es.json()["ok"] is True
    r_ecsv = client.get("/api/eternal/sessions/export.csv", headers=api_headers)
    assert r_ecsv.status_code == 200 and "text/csv" in r_ecsv.headers.get("content-type", "")

    # 18. Aaron Core v3.0 — Version, RedisStore fallback, Telemetry/PLN, Brain v3, PT Monitor, Restore & RBAC
    r_health = client.get("/api/health")
    assert r_health.status_code == 200 and r_health.json()["version"] == "4.0.0"

    # RedisStore fallback cache, JTI revocation & login rate-limit
    rs_store = AaronRedisStore()
    rs_store.cache_set_json("v3:test", {"ok": True}, ttl_sec=30)
    assert rs_store.cache_get_json("v3:test") == {"ok": True}
    rs_store.revoke_jti("jti-test-1", 9999999999)
    assert rs_store.is_jti_revoked("jti-test-1") is True
    assert rs_store.record_login_fail("10.0.0.99", 60) == 1
    assert rs_store.get_login_fails("10.0.0.99", 60) == 1
    rs_store.clear_login_fails("10.0.0.99")
    assert rs_store.get_login_fails("10.0.0.99", 60) == 0

    # Telemetry & PLN estimator
    tm = AaronTelemetryManager(db)
    pln = tm.compute_pln_estimate(cpu_watts=18.0, base_watts=12.0, tariff_idr=1444.70)
    assert pln["estimated_total_watts"] == 30.0
    assert pln["kwh_per_day"] == 0.72
    assert pln["cost_per_month_idr"] > 30000
    r_tel = client.get("/api/telemetry", headers=api_headers)
    assert r_tel.status_code == 200 and "power" in r_tel.json()

    # Aaron Brain v3.0: metric rule + quiet hours + self-healing guard
    from datetime import datetime, timedelta, timezone as _tz
    wib = _tz(timedelta(hours=7))
    assert is_in_quiet_hours("23:00-06:00", datetime(2026, 12, 29, 2, 30, tzinfo=wib)) is True
    assert is_in_quiet_hours("23:00-06:00", datetime(2026, 12, 29, 14, 0, tzinfo=wib)) is False
    assert rules._can_self_heal("aaron-core") is False
    assert rules._can_self_heal("nodered") is True
    assert rules._can_self_heal("nodered") is True
    assert rules._can_self_heal("nodered") is False  # max 2/hr anti-loop guard

    m_rule = rules.create_rule({
        "name": "Host RAM Kritis v3",
        "trigger_type": "metric",
        "source_group": "host",
        "field_name": "memory_pct",
        "operator": ">=",
        "threshold": "85",
        "action_notify": True,
        "quiet_hours": "23:00-06:00",
        "cooldown_sec": 60,
    })
    assert m_rule["trigger_type"] == "metric"
    fired_m = asyncio.run(rules.evaluate_metrics({"cpu_pct": 20.0, "memory_pct": 91.5, "disk_pct": 40.0}))
    assert any(f["name"] == "Host RAM Kritis v3" for f in fired_m)

    # PT Industrial Collector tracker
    mqtt_hub.ingest_message("company/pt/_collector/status", json.dumps({"status": "online", "queue_depth": 0}))
    mqtt_hub.ingest_message("company/pt/SSE-03A/Event/Cnt", json.dumps({"machine_id": "SSE-03A", "count": 42, "status": "online"}))
    pt_s = mqtt_hub.pt_summary()
    assert pt_s["collector"]["status"] == "online"
    assert pt_s["online_machines"] >= 1
    assert any(m["machine_id"] == "SSE-03A" and m["status"] == "online" for m in pt_s["machines"])
    r_pt = client.get("/api/iot/pt/summary", headers=api_headers)
    assert r_pt.status_code == 200 and r_pt.json()["ok"] is True

    # Verified DB Restore dry-run check
    import gzip as _gzip
    sample_dump = tmp_dir / "storage" / "backups" / "postgresql_aaron_core_test.sql.gz"
    sample_dump.parent.mkdir(parents=True, exist_ok=True)
    sample_dump.write_bytes(_gzip.compress(b"-- Aaron test dump\nSELECT 1;\n"))
    rst_dry = st_mgr.restore_database_dump(db, "postgresql", "aaron_core", sample_dump.name, source="local", dry_run=True)
    assert rst_dry["ok"] is True and rst_dry["dry_run"] is True and "SELECT 1;" in rst_dry["preview"]

    # Strict RBAC Enforcement on API routes (viewer blocked on mutations, developer blocked on owner-only)
    pm.create_user({"username": "viewer1", "password": "password123", "role": "viewer"}, actor="admin")
    v_client = TestClient(fastapi_app)
    assert v_client.post("/api/auth/login", json={"username": "viewer1", "password": "password123"}).status_code == 200
    assert v_client.post("/api/docker/containers/nodered/restart").status_code == 403
    assert v_client.post("/api/databases/create", json={"engine": "postgresql", "database_name": "hack_db"}).status_code == 403
    assert v_client.delete("/api/services/stock-umkm").status_code == 403
    assert v_client.post("/api/rules", json={"name": "v-rule", "field_name": "x", "operator": ">", "threshold": "1"}).status_code == 403
    assert v_client.put("/api/notifications/config", json={"enabled": False}).status_code == 403
    assert v_client.get("/api/telemetry").status_code == 200  # viewer can read

    d_client = TestClient(fastapi_app)
    assert d_client.post("/api/auth/login", json={"username": "budi", "password": "password123"}).status_code == 200
    assert d_client.post("/api/docker/containers/nodered/stop").status_code == 403  # owner-only
    assert d_client.post("/api/databases/restore", json={"engine": "postgresql", "database_name": "aaron_core", "object_key": "x.sql.gz", "dry_run": True}).status_code == 403
    assert d_client.post("/api/rules", json={"name": "dev-rule-v3", "field_name": "suhu", "operator": ">", "threshold": "40"}).status_code == 200

    # Modular static assets served cleanly
    for asset in (
        "/static/css/app.css",
        "/static/js/core.js",
        "/static/js/flow.js",
        "/static/js/ops.js",
        "/static/js/projects.js",
        "/static/js/iot.js",
        "/static/js/telemetry.js",
        "/static/js/efficiency.js",
    ):
        r_asset = client.get(asset)
        assert r_asset.status_code == 200, f"Static asset missing: {asset}"

    # 19. Aaron Core v3.5 — Adaptive Efficiency Engine, MQTT Batching/Noise Dedup, Safe Optimizers & Shared Relay
    from app.realtime import realtime_hub as rt_hub

    eff = AaronEfficiencyEngine(
        db_manager=db,
        docker_manager=dk,
        mqtt_hub=mqtt_hub,
        service_manager=svc_mgr,
        telemetry_manager=tm,
        rule_engine=rules,
        notifier=notifier,
        realtime_hub=rt_hub,
    )
    # Adaptive mode: idle (0 SSE clients) -> eco; high RAM pressure -> eco; manual turbo -> 20s/12s
    m_idle = eff.resolve_effective_mode({"cpu_pct": 10.0, "memory_pct": 40.0})
    assert m_idle["effective_mode"] == "eco" and m_idle["intervals"]["health_sec"] == 180
    m_press = eff.resolve_effective_mode({"cpu_pct": 88.0, "memory_pct": 90.0})
    assert m_press["effective_mode"] == "eco" and "host_pressure" in m_press["reason"]
    eff.update_config({"mode": "turbo", "optional_containers": ["cadvisor", "postgres", "aaron-core", "dozzle"]}, actor="admin")
    cfg_after = eff.get_config()
    assert cfg_after["mode"] == "turbo"
    # Protected core containers must NEVER be allowed inside optional_containers
    assert "postgres" not in cfg_after["optional_containers"] and "aaron-core" not in cfg_after["optional_containers"]
    assert "cadvisor" in cfg_after["optional_containers"]
    assert eff.resolve_effective_mode()["intervals"]["telemetry_sec"] == 12
    eff.update_config({"mode": "auto"}, actor="admin")

    # MQTT Batch DB Writer + Noise Detector & Duplicate Suppression
    mqtt_hub.set_batch_mode(True)
    mqtt_hub.set_dedup_window(30.0)
    before_logs = db.mqtt_log_stats()["total_logs"]
    for _ in range(8):
        mqtt_hub.ingest_message("aaron/spam/sensor", '{"temp":25.0,"status":"ok"}')
    flushed_cnt = mqtt_hub.flush_db_buffer()
    after_logs = db.mqtt_log_stats()["total_logs"]
    assert flushed_cnt == 1 and (after_logs - before_logs) == 1  # 7 duplicate writes saved!
    flow_st = mqtt_hub.flow_efficiency_stats()
    assert flow_st["dedup_suppressed"] >= 7
    assert any(t["topic"] == "aaron/spam/sensor" and t["dup_pct"] >= 60.0 for t in flow_st["noisy_topics"])
    mqtt_hub.set_batch_mode(False)
    mqtt_hub.set_dedup_window(0.0)

    # Full-Server Efficiency Audit & Safe Optimizations
    rep = asyncio.run(eff.analyze(force=True))
    assert rep["ok"] is True and 0 <= rep["score"] <= 100 and rep["grade"] in ("OPTIMAL", "GOOD", "NEEDS_TUNING", "CRITICAL")
    assert any(f["id"] == "mqtt_noisy_flow" for f in rep["findings"])
    vac_res = asyncio.run(eff.run_action("db_vacuum_analyze", actor="admin"))
    assert vac_res["ok"] is True
    opt_all = asyncio.run(eff.run_action("smart_optimize_all", actor="admin"))
    assert opt_all["ok"] is True and opt_all["results"]["db_vacuum"]["ok"] is True

    # v3.5 API Endpoints, Shared Relay Pulse & RBAC Enforcement
    r_eff = client.get("/api/efficiency/report?force=true", headers=api_headers)
    assert r_eff.status_code == 200 and "score" in r_eff.json() and "footprint" in r_eff.json()
    r_pulse = client.get("/api/relay/server-pulse", headers=api_headers)
    assert r_pulse.status_code == 200 and r_pulse.json()["version"] == "4.0.0" and "services" in r_pulse.json()

    # RBAC on v3.5 endpoints: viewer blocked on optimize; developer allowed on eco, blocked on owner-only smart_optimize_all & config
    assert v_client.post("/api/efficiency/optimize/set_eco_mode").status_code == 403
    assert v_client.get("/api/relay/server-pulse").status_code == 200
    assert d_client.post("/api/efficiency/optimize/set_eco_mode").status_code == 200
    assert d_client.post("/api/efficiency/optimize/smart_optimize_all").status_code == 403
    assert d_client.put("/api/efficiency/config", json={"mode": "eco"}).status_code == 403
    assert client.put("/api/efficiency/config", json={"mode": "auto"}, headers=api_headers).status_code == 200

    # Global circuit breaker & anti-loop guard checks (i3-7100 optimization)
    assert rules._can_self_heal("demo-svc-a", min_cooldown_sec=300.0) is True
    assert rules._can_self_heal("demo-svc-a", min_cooldown_sec=300.0) is False  # blocked by 5m cooldown
    assert rules._can_self_heal("demo-svc-b") is True
    assert rules._can_self_heal("demo-svc-c") is False  # global limit 4/hr reached (2 from nodered + a + b)
    assert rules.self_heal_status()["circuit_open"] is True
    fp_info = eff.self_footprint()
    assert fp_info["anti_loop_guard"]["probe_concurrency"] == 4
    assert fp_info["anti_loop_guard"]["docker_event_cooldown_sec"] >= 12.0

    # 20. Real-State Multi-Source Topology Discovery & Live Diff Engine
    rich_targets = _extract_dep_targets(
        [
            "API_URL=http://host.docker.internal:8010",
            "AWS_ENDPOINT=http://silo:9000",
            "POSTGRES_PASSWORD=do_not_leak_me",
            "JWT_SECRET_KEY=top_secret_123",
            "INTERNAL_AUTH_TOKEN=tok_abc",
        ],
        labels={"aaron.connects_to": "redis:redis,nodered:http"},
    )
    assert any(t["is_host_ref"] and t["port"] == 8010 and t["source"] == "env:port" for t in rich_targets)
    assert any(t["host"] == "silo" and t["proto"] == "s3" for t in rich_targets)
    assert any(t["host"] == "redis" and t["source"] == "label" for t in rich_targets)
    assert all("secret" not in str(t).lower() and "leak" not in str(t).lower() for t in rich_targets)

    # Seed Nginx vhost pointing homelab_router -> new-billing-app (:4100) & mock Prometheus target
    (tmp_dir / "router_projects" / "billing.homelab.conf").write_text(
        "server {\n  listen 80;\n  server_name billing.homelab;\n  location / { proxy_pass http://host.docker.internal:4100; }\n}\n",
        encoding="utf-8",
    )
    svc_mgr._prom_targets = [
        {"job": "aaron-core", "instance": "aaron-core:8090", "host": "aaron-core", "port": 8090, "health": "up"},
        {"job": "dead-exp", "instance": "tio-backend:8010", "host": "tio-backend", "port": 8010, "health": "down"},
    ]
    base_containers = [
        {"id": "c1", "name": "homelab_router", "image": "nginx:alpine", "state": "running", "health": "", "public_ports": [8088], "ports": "8088->80/tcp", "networks": ["homelab"], "network_aliases": ["homelab-router"], "project": "homelab", "service": "homelab-router", "dep_hosts": {}, "dep_targets": []},
        {"id": "c2", "name": "aaron-core", "image": "homelab-aaron-core", "state": "running", "health": "healthy", "public_ports": [8090], "ports": "8090->8090/tcp", "networks": ["homelab"], "network_aliases": ["aaron-core"], "project": "homelab", "service": "aaron-core", "dep_hosts": {"postgres": "sql"}, "dep_targets": [{"host": "postgres", "port": 5432, "proto": "sql", "is_host_ref": False, "source": "env"}]},
        {"id": "c3", "name": "postgres", "image": "postgres:16-alpine", "state": "running", "health": "healthy", "public_ports": [5432], "ports": "5432->5432/tcp", "networks": ["homelab"], "network_aliases": ["postgres"], "project": "homelab", "service": "postgres", "dep_hosts": {}, "dep_targets": []},
        {"id": "c4", "name": "minio", "image": "pgsty/silo", "state": "running", "health": "healthy", "public_ports": [9000], "ports": "9000->9000/tcp", "networks": ["homelab"], "network_aliases": ["silo", "homelab_minio"], "project": "homelab", "service": "minio", "dep_hosts": {}, "dep_targets": []},
        {"id": "c5", "name": "prometheus", "image": "prom/prometheus", "state": "running", "health": "", "public_ports": [9090], "ports": "9090->9090/tcp", "networks": ["homelab"], "network_aliases": ["prometheus"], "project": "homelab", "service": "prometheus", "dep_hosts": {}, "dep_targets": []},
        {"id": "c6", "name": "tio-backend", "image": "tio-api", "state": "running", "health": "healthy", "public_ports": [8010], "ports": "8010->8010/tcp", "networks": ["homelab"], "network_aliases": ["tio-api"], "project": "tio", "service": "tio-api", "dep_hosts": {}, "dep_targets": []},
    ]
    t_before = svc_mgr.build_topology(mode="live", runtime_snapshot={"available": True, "containers": base_containers})
    assert any(e["from"] == "aaron-core" and e["to"] == "prometheus" and e["source"] == "prometheus" and e["state"] == "active" for e in t_before["edges"])
    assert any(e["from"] == "tio-backend" and e["to"] == "prometheus" and e["source"] == "prometheus" and e["state"] == "broken" for e in t_before["edges"])

    # Now add a brand new module 'billing-app' connected to alias 'silo' (MinIO), host:8010 (tio-backend), and Nginx vhost (:4100)!
    new_mod = {
        "id": "c9", "name": "billing-app", "image": "billing:v1", "state": "running", "health": "healthy",
        "public_ports": [4100], "ports": "4100->3000/tcp", "networks": ["homelab"], "network_aliases": ["billing"],
        "project": "billing", "service": "billing-app", "dep_hosts": {},
        "dep_targets": [
            {"host": "silo", "port": 9000, "proto": "s3", "is_host_ref": False, "source": "env"},
            {"host": "host.docker.internal", "port": 8010, "proto": "http", "is_host_ref": True, "source": "env:port"},
        ],
    }
    t_after = svc_mgr.build_topology(mode="live", runtime_snapshot={"available": True, "containers": base_containers + [new_mod]})
    assert t_after["diff"]["has_changes"] is True
    assert any(x["id"] == "billing-app" for x in t_after["diff"]["added_nodes"])
    # Resolved via alias 'silo' -> 'minio', via host:8010 -> 'tio-backend', and via Nginx vhost -> 'homelab_router'
    assert any(e["from"] == "billing-app" and e["to"] == "minio" and e.get("is_new") for e in t_after["edges"])
    assert any(e["from"] == "billing-app" and e["to"] == "tio-backend" and e["source"] == "env:port" for e in t_after["edges"])
    assert any(e["from"] == "homelab_router" and e["to"] == "billing-app" and e["source"] == "nginx" for e in t_after["edges"])
    assert any(n["id"] == "billing-app" and n.get("is_new") for n in t_after["nodes"])

    # Aaron Blueprint Auto-Layout & Swimlane invariants (non-overlapping vertical spacing + socket offsets)
    assert t_after["style"] == "aaron-blueprint" and len(t_after["lanes"]) == 5
    by_x = {}
    for n in t_after["nodes"]:
        by_x.setdefault(n["x"], []).append(n["y"])
    for x_col, ys in by_x.items():
        ys_sorted = sorted(ys)
        for i in range(1, len(ys_sorted)):
            assert ys_sorted[i] - ys_sorted[i - 1] >= 80, f"Overlapping nodes in column {x_col}: {ys_sorted}"
    assert all("src_offset" in e and "dst_offset" in e for e in t_after["edges"])

    # Custom Module Link API + Topology Changes API
    r_add_lnk = client.post(
        "/api/topology/links",
        headers=api_headers,
        json={"from_node": "aaron-core", "to_node": "nodered", "label": "Relay Pulse", "protocol": "http"},
    )
    assert r_add_lnk.status_code == 200 and r_add_lnk.json()["ok"] is True
    r_chg = client.get("/api/topology/changes", headers=api_headers)
    assert r_chg.status_code == 200 and "changes" in r_chg.json()
    r_del_lnk = client.delete("/api/topology/links/aaron-core->nodered", headers=api_headers)
    assert r_del_lnk.status_code == 200 and r_del_lnk.json()["ok"] is True

    # 21. Streaming Backup & Maintenance Schedule Guard
    import gzip as _gzip
    import time as _time
    from app.config import settings as _settings
    from app.main import _backup_is_due

    state_file = _settings.storage_dir / "config" / "maintenance_state.json"
    if state_file.exists():
        state_file.unlink()
    assert _backup_is_due(86400) is True
    _settings.write_storage_json("config/maintenance_state.json", {"last_backup_ts": _time.time()})
    assert _backup_is_due(86400) is False

    sm_stream = AaronStorageManager()
    b_res = sm_stream.backup_database_dump(db, "postgresql", "aaron_core")
    assert b_res["ok"] is True and b_res["size_bytes"] > 0
    b_file = _settings.storage_dir / "backups" / b_res["filename"]
    assert b_file.exists()
    with _gzip.open(b_file, "rb") as _gz:
        assert len(_gz.read()) > 0

    tmp_gz = tmp_dir / "stream_test.gz"
    try:
        assert sm_stream._stream_cmd_to_gzip([sys.executable, "-c", "print('hello stream backup' * 1000)"], tmp_gz) is True
        assert tmp_gz.exists() and tmp_gz.stat().st_size > 0
        with _gzip.open(tmp_gz, "rb") as _gz:
            assert b"hello stream backup" in _gz.read()
        tmp_gz.unlink()

        assert sm_stream._stream_cmd_to_gzip([sys.executable, "-c", "import sys; sys.exit(1)"], tmp_gz) is False
        assert not tmp_gz.exists()
    finally:
        if tmp_gz.exists():
            tmp_gz.unlink()

    # 21. Aaron Guardian: audit, scanner auto-ban, global session revoke & /api/security/status
    from app.auth import revoke_all_sessions
    from app.security_guardian import AaronSecurityGuardian

    # Security audit detects default password/keys in test env
    guard = AaronSecurityGuardian(db, redis_store=AaronRedisStore(), docker_manager=None, router_sync=rs, notifier=notifier)
    audit = guard.run_audit()
    assert 0 <= audit["score"] < 100 and len(audit["findings"]) >= 1

    # Scanner probe auto-ban flow via TestClient using CF-Connecting-IP
    scanner_ip = "198.51.100.77"
    for p_path in ("/.env", "/wp-login.php", "/.git/config"):
        r_p = client.get(p_path, headers={"CF-Connecting-IP": scanner_ip})
        assert r_p.status_code == 403
    r_blocked = client.get("/api/health", headers={"CF-Connecting-IP": scanner_ip})
    assert r_blocked.status_code == 200  # /api/health always stays open for uptime monitoring
    r_blocked_login = client.get("/login", headers={"CF-Connecting-IP": scanner_ip})
    assert r_blocked_login.status_code == 403

    # API status check (authenticated with X-Aaron-Key) & unban recovery
    sec_headers = {"X-Aaron-Key": os.environ.get("AARON_API_KEY", "aaron-homelab-key-2026")}
    r_sec = client.get("/api/security/status", headers=sec_headers)
    assert r_sec.status_code == 200
    sec_json = r_sec.json()
    assert "score" in sec_json and "findings" in sec_json and "banned_ips" in sec_json and "lockdown_active" in sec_json
    assert any(b["ip"] == scanner_ip for b in sec_json["banned_ips"])

    r_unban = client.delete(f"/api/security/ban/{scanner_ip}", headers=sec_headers)
    assert r_unban.status_code == 200 and r_unban.json()["ok"] is True
    r_after = client.get("/login", headers={"CF-Connecting-IP": scanner_ip})
    assert r_after.status_code == 200

    # Global session revocation rejects previously minted tokens and accepts newly minted ones
    old_tok = create_session_token("admin", role="owner")
    assert verify_session_token(old_tok) == "admin"
    revoke_all_sessions(now_ts=int(_time.time()))
    assert verify_session_token(old_tok) is None

    # 22. Deploy Guard & Deploy Readiness API
    r_ready = client.get("/api/efficiency/deploy-readiness", headers=sec_headers)
    assert r_ready.status_code == 200
    d_ready = r_ready.json()
    assert d_ready["ok"] is True and d_ready["verdict"] in ("ready", "caution", "blocked")

    r_dg_on = client.post("/api/efficiency/optimize/deploy_guard_on", headers=sec_headers, json={})
    assert r_dg_on.status_code == 200
    d_on = r_dg_on.json()
    assert d_on["ok"] is True and d_on["deploy_guard_active"] is True and d_on["mode"] == "eco"

    r_ready_on = client.get("/api/efficiency/deploy-readiness", headers=sec_headers)
    assert r_ready_on.status_code == 200 and r_ready_on.json()["deploy_guard_active"] is True

    r_dg_off = client.post("/api/efficiency/optimize/deploy_guard_off", headers=sec_headers, json={})
    assert r_dg_off.status_code == 200
    d_off = r_dg_off.json()
    assert d_off["ok"] is True and d_off["deploy_guard_active"] is False and d_off["mode"] == "auto"

    # 22b. Aaron Core v4.0 Smoke Assertions
    r_v4_ov = client.get("/api/v4/overview", headers=sec_headers)
    assert r_v4_ov.status_code == 200
    assert r_v4_ov.json()["version"] == "4.0.0"

    # 23. Unified Single API — Mounted /perbaikan-iot Sub-App
    from app.perbaikan_bridge import perbaikan_bridge as _pb
    assert _pb.is_mounted() is True
    _boot = _pb.bootstrap(db)
    assert _boot["ok"] is True

    r_root_health = client.get("/api/health")
    assert r_root_health.status_code == 200
    assert r_root_health.json()["perbaikan_iot"]["mounted"] is True

    r_pb_health = client.get("/perbaikan-iot/api/health")
    assert r_pb_health.status_code == 200
    pb_h = r_pb_health.json()
    assert pb_h["ok"] is True and pb_h["service"] == "perbaikan-iot"

    r_pb_login = client.post(
        "/perbaikan-iot/api/v1/auth/login",
        json={"username": "admin", "password": "ChangeMe123!"},
    )
    assert r_pb_login.status_code == 200, r_pb_login.text
    pb_token = r_pb_login.json()["access_token"]
    r_pb_dash = client.get(
        "/perbaikan-iot/api/v1/dashboard/summary",
        headers={"Authorization": f"Bearer {pb_token}"},
    )
    assert r_pb_dash.status_code == 200, r_pb_dash.text

    print("ALL AARON CORE v4.0 (+ AARON GUARDIAN) TESTS PASSED!")


if __name__ == "__main__":
    run_all_tests()
