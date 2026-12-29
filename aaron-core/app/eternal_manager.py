import csv
import io
import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import settings

logger = logging.getLogger("aaron.eternal")

try:
    import psycopg2
    import psycopg2.extras
    from psycopg2.pool import ThreadedConnectionPool
except ImportError:
    psycopg2 = None  # type: ignore
    ThreadedConnectionPool = None  # type: ignore

_MONTHS_ID = {
    "januari": "01", "februari": "02", "maret": "03", "april": "04",
    "mei": "05", "juni": "06", "juli": "07", "agustus": "08",
    "september": "09", "oktober": "10", "november": "11", "desember": "12",
}
_WIB_TZ = timezone(timedelta(hours=7))


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _to_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _fmt_hms(seconds: int) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _parse_wib_date(raw: Optional[str]) -> Tuple[str, str]:
    """Return (date_wib YYYY-MM-DD, display YYYY-MM-DD HH:MM:SS) from Indonesian WIB or ISO timestamp."""
    s = str(raw or "").strip()
    m_id = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\s+(\d{2}:\d{2}:\d{2})", s)
    if m_id and m_id.group(2).lower() in _MONTHS_ID:
        d = m_id.group(1).zfill(2)
        mo = _MONTHS_ID[m_id.group(2).lower()]
        date_wib = f"{m_id.group(3)}-{mo}-{d}"
        return date_wib, f"{date_wib} {m_id.group(4)}"
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})[T\s](\d{2}:\d{2}:\d{2})", s)
    if m_iso:
        return m_iso.group(1), f"{m_iso.group(1)} {m_iso.group(2)}"
    now_wib = datetime.now(_WIB_TZ)
    return now_wib.strftime("%Y-%m-%d"), now_wib.strftime("%Y-%m-%d %H:%M:%S")


class AaronEternalManager:
    """Single-Writer PostgreSQL manager for Eternal IoT (ESP32 v3.4.0) with SQLite fallback."""

    def __init__(self, control_db=None) -> None:
        self.control_db = control_db
        self.backend: str = "sqlite"
        self.pg_ready: bool = False
        self._pg_pool = None
        self._last_telemetry: Dict[str, Tuple[float, Optional[float]]] = {}  # serial -> (monotonic_ts, temp_c)
        self._init_db()

    # ------------------------------------------------------------------
    # Connection & schema bootstrap (PostgreSQL primary with pool, SQLite fallback)
    # ------------------------------------------------------------------
    def _pg_connect(self, dbname: Optional[str] = None, autocommit: bool = False):
        if psycopg2 is None:
            raise RuntimeError("psycopg2 is not installed")
        conn = psycopg2.connect(
            host=settings.pg_host,
            port=settings.pg_port,
            user=settings.pg_user,
            password=settings.pg_password,
            dbname=dbname or settings.eternal_pg_db,
            connect_timeout=4,
        )
        conn.autocommit = autocommit
        return conn

    def _init_pg_pool(self) -> None:
        if ThreadedConnectionPool is None:
            return
        try:
            self._pg_pool = ThreadedConnectionPool(
                minconn=1,
                maxconn=max(2, min(6, settings.pg_pool_max)),
                host=settings.pg_host,
                port=settings.pg_port,
                user=settings.pg_user,
                password=settings.pg_password,
                dbname=settings.eternal_pg_db,
                connect_timeout=4,
            )
        except Exception:
            self._pg_pool = None

    @contextmanager
    def _pg_conn(self, autocommit: bool = False):
        if self._pg_pool is not None:
            conn = self._pg_pool.getconn()
            broken = False
            try:
                if not conn.closed and getattr(conn.info, "transaction_status", 0) != 0:
                    conn.rollback()
                conn.autocommit = autocommit
                yield conn
            except Exception as exc:
                if psycopg2 is not None and isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
                    broken = True
                elif not autocommit:
                    try:
                        conn.rollback()
                    except Exception:
                        broken = True
                raise
            finally:
                try:
                    self._pg_pool.putconn(conn, close=broken or bool(conn.closed))
                except Exception:
                    pass
            return
        conn = self._pg_connect(autocommit=autocommit)
        try:
            yield conn
        finally:
            conn.close()

    def _sqlite_connect(self) -> sqlite3.Connection:
        settings.eternal_fallback_sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(settings.eternal_fallback_sqlite_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        if psycopg2 is not None:
            try:
                admin_conn = self._pg_connect(dbname="postgres", autocommit=True)
                try:
                    with admin_conn.cursor() as cur:
                        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (settings.eternal_pg_db,))
                        if not cur.fetchone():
                            cur.execute(f'CREATE DATABASE "{settings.eternal_pg_db}" OWNER "{settings.pg_user}"')
                finally:
                    admin_conn.close()

                conn = self._pg_connect(dbname=settings.eternal_pg_db, autocommit=True)
                try:
                    self._bootstrap_pg_schema(conn)
                finally:
                    conn.close()
                self._init_pg_pool()
                self.backend = "postgresql"
                self.pg_ready = True
                logger.info("Eternal IoT manager connected to PostgreSQL (%s/%s)", settings.pg_host, settings.eternal_pg_db)
                return
            except Exception as exc:
                logger.warning("Eternal PostgreSQL unavailable (%s); using local SQLite fallback.", exc)

        conn = self._sqlite_connect()
        try:
            self._bootstrap_sqlite_schema(conn)
        finally:
            conn.close()
        self.backend = "sqlite"
        self.pg_ready = False

    def _bootstrap_pg_schema(self, conn) -> None:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS nfc_users (
                    id SERIAL PRIMARY KEY,
                    uid VARCHAR(32) NOT NULL UNIQUE,
                    nama VARCHAR(100) NOT NULL,
                    username VARCHAR(64) NOT NULL,
                    role VARCHAR(32) DEFAULT 'Operator',
                    pin VARCHAR(16) DEFAULT '',
                    is_active SMALLINT DEFAULT 1,
                    device_serial VARCHAR(32) DEFAULT 'ETL-ESP32-001',
                    total_taps INT DEFAULT 0,
                    total_work_sec BIGINT DEFAULT 0,
                    total_sessions INT DEFAULT 0,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    last_login_at TIMESTAMP WITH TIME ZONE DEFAULT NULL
                );
                CREATE TABLE IF NOT EXISTS nfc_access_logs (
                    id SERIAL PRIMARY KEY,
                    uid VARCHAR(32) NOT NULL,
                    nama VARCHAR(100) DEFAULT '-',
                    username VARCHAR(64) DEFAULT '-',
                    role VARCHAR(32) DEFAULT 'Operator',
                    action_type VARCHAR(64) NOT NULL,
                    lock_duration_sec INT DEFAULT 0,
                    work_duration_sec INT DEFAULT 0,
                    work_duration_hms VARCHAR(16) DEFAULT '00:00:00',
                    check_in_time VARCHAR(64) DEFAULT NULL,
                    check_out_time VARCHAR(64) DEFAULT NULL,
                    device_serial VARCHAR(32) DEFAULT 'ETL-ESP32-001',
                    device_ip VARCHAR(64) DEFAULT '0.0.0.0',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS device_locks (
                    device_serial VARCHAR(32) PRIMARY KEY,
                    device_name VARCHAR(64) DEFAULT 'Eternal Absensi Kerja',
                    is_locked SMALLINT DEFAULT 1,
                    lock_status VARCHAR(24) DEFAULT 'STANDBY',
                    work_status VARCHAR(24) DEFAULT 'STANDBY',
                    work_elapsed_sec INT DEFAULT 0,
                    last_work_duration_sec INT DEFAULT 0,
                    last_work_duration_str VARCHAR(16) DEFAULT '00:00:00',
                    total_work_sec BIGINT DEFAULT 0,
                    total_work_sessions INT DEFAULT 0,
                    check_in_time VARCHAR(64) DEFAULT NULL,
                    unlocked_by_uid VARCHAR(32) DEFAULT NULL,
                    unlocked_by_name VARCHAR(100) DEFAULT NULL,
                    unlocked_by_username VARCHAR(64) DEFAULT NULL,
                    unlocked_by_role VARCHAR(32) DEFAULT NULL,
                    unlock_duration_sec INT DEFAULT 0,
                    unlocked_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    unlock_expires_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    last_toggle_action VARCHAR(64) DEFAULT 'WORK_CHECK_OUT',
                    overtime_sec INT DEFAULT 0,
                    overtime_hms VARCHAR(16) DEFAULT '00:00:00',
                    offline_queue_count INT DEFAULT 0,
                    work_progress_pct SMALLINT DEFAULT 0,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS iot_devices (
                    id SERIAL PRIMARY KEY,
                    device_serial VARCHAR(32) NOT NULL UNIQUE,
                    device_name VARCHAR(64) NOT NULL,
                    mac_address VARCHAR(32) DEFAULT NULL,
                    model VARCHAR(32) DEFAULT 'Eternal-ESP32',
                    ip_address VARCHAR(64) DEFAULT '0.0.0.0',
                    ssid VARCHAR(64) DEFAULT NULL,
                    rssi INT DEFAULT 0,
                    wifi_rssi INT DEFAULT 0,
                    temperature_c REAL DEFAULT 0,
                    humidity_pct REAL DEFAULT 0,
                    heat_index_c REAL DEFAULT 0,
                    firmware_version VARCHAR(32) DEFAULT '3.4.0',
                    mqtt_broker VARCHAR(64) DEFAULT '192.168.25.105',
                    status VARCHAR(16) DEFAULT 'online',
                    uptime_sec BIGINT DEFAULT 0,
                    free_heap BIGINT DEFAULT 0,
                    air_quality VARCHAR(32) DEFAULT NULL,
                    chip_temp_c REAL DEFAULT NULL,
                    cpu_mhz INT DEFAULT NULL,
                    ram_used_pct REAL DEFAULT NULL,
                    mem_used_pct REAL DEFAULT NULL,
                    device_health VARCHAR(32) DEFAULT NULL,
                    signal_quality VARCHAR(32) DEFAULT NULL,
                    disconnect_reason VARCHAR(64) DEFAULT 'NONE',
                    disconnect_count INT DEFAULT 0,
                    last_seen_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS iot_telemetry_logs (
                    id BIGSERIAL PRIMARY KEY,
                    device_serial VARCHAR(32) NOT NULL,
                    temperature_c REAL DEFAULT 0,
                    humidity_pct REAL DEFAULT 0,
                    heat_index_c REAL DEFAULT 0,
                    wifi_rssi INT DEFAULT 0,
                    is_locked SMALLINT DEFAULT 1,
                    work_active SMALLINT DEFAULT 0,
                    work_elapsed_sec INT DEFAULT 0,
                    remaining_sec INT DEFAULT 0,
                    uptime_sec BIGINT DEFAULT 0,
                    free_heap BIGINT DEFAULT 0,
                    discomfort_index REAL DEFAULT NULL,
                    dew_point REAL DEFAULT NULL,
                    air_quality_code SMALLINT DEFAULT NULL,
                    chip_temp_c REAL DEFAULT NULL,
                    recorded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS work_attendance_sessions (
                    id SERIAL PRIMARY KEY,
                    device_serial VARCHAR(32) DEFAULT 'ETL-ESP32-001',
                    session_id INT DEFAULT 0,
                    uid VARCHAR(32) NOT NULL,
                    nama VARCHAR(100) DEFAULT '-',
                    username VARCHAR(64) DEFAULT '-',
                    role VARCHAR(32) DEFAULT 'Operator',
                    status VARCHAR(24) DEFAULT 'WORKING',
                    check_in_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    check_out_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    check_in_wib VARCHAR(64) DEFAULT NULL,
                    check_out_wib VARCHAR(64) DEFAULT NULL,
                    duration_sec INT DEFAULT 0,
                    duration_hms VARCHAR(16) DEFAULT '00:00:00',
                    duration_detail VARCHAR(64) DEFAULT NULL,
                    suhu_in REAL DEFAULT NULL,
                    humidity_in REAL DEFAULT NULL,
                    suhu_out REAL DEFAULT NULL,
                    humidity_out REAL DEFAULT NULL,
                    trigger_event VARCHAR(64) DEFAULT 'WORK_CHECK_IN',
                    overtime_sec INT DEFAULT 0,
                    overtime_hms VARCHAR(16) DEFAULT '00:00:00',
                    offline_duration_sec INT DEFAULT 0,
                    shift_target_sec INT DEFAULT 28800,
                    recovered_session SMALLINT DEFAULT 0,
                    synced_from_offline SMALLINT DEFAULT 0,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                ALTER TABLE work_attendance_sessions ADD COLUMN IF NOT EXISTS overtime_sec INT DEFAULT 0;
                ALTER TABLE work_attendance_sessions ADD COLUMN IF NOT EXISTS overtime_hms VARCHAR(16) DEFAULT '00:00:00';
                ALTER TABLE work_attendance_sessions ADD COLUMN IF NOT EXISTS offline_duration_sec INT DEFAULT 0;
                ALTER TABLE work_attendance_sessions ADD COLUMN IF NOT EXISTS shift_target_sec INT DEFAULT 28800;
                ALTER TABLE work_attendance_sessions ADD COLUMN IF NOT EXISTS recovered_session SMALLINT DEFAULT 0;
                ALTER TABLE work_attendance_sessions ADD COLUMN IF NOT EXISTS synced_from_offline SMALLINT DEFAULT 0;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS chip_temp_c REAL DEFAULT NULL;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS cpu_mhz INT DEFAULT NULL;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS ram_used_pct REAL DEFAULT NULL;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS mem_used_pct REAL DEFAULT NULL;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS device_health VARCHAR(32) DEFAULT NULL;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS signal_quality VARCHAR(32) DEFAULT NULL;
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS disconnect_reason VARCHAR(64) DEFAULT 'NONE';
                ALTER TABLE iot_devices ADD COLUMN IF NOT EXISTS disconnect_count INT DEFAULT 0;
                ALTER TABLE iot_telemetry_logs ADD COLUMN IF NOT EXISTS discomfort_index REAL DEFAULT NULL;
                ALTER TABLE iot_telemetry_logs ADD COLUMN IF NOT EXISTS dew_point REAL DEFAULT NULL;
                ALTER TABLE iot_telemetry_logs ADD COLUMN IF NOT EXISTS air_quality_code SMALLINT DEFAULT NULL;
                ALTER TABLE iot_telemetry_logs ADD COLUMN IF NOT EXISTS chip_temp_c REAL DEFAULT NULL;
                ALTER TABLE device_locks ADD COLUMN IF NOT EXISTS overtime_sec INT DEFAULT 0;
                ALTER TABLE device_locks ADD COLUMN IF NOT EXISTS overtime_hms VARCHAR(16) DEFAULT '00:00:00';
                ALTER TABLE device_locks ADD COLUMN IF NOT EXISTS offline_queue_count INT DEFAULT 0;
                ALTER TABLE device_locks ADD COLUMN IF NOT EXISTS work_progress_pct SMALLINT DEFAULT 0;
                CREATE INDEX IF NOT EXISTS idx_work_attendance_serial_time ON work_attendance_sessions(device_serial, check_in_at DESC);
                CREATE INDEX IF NOT EXISTS idx_iot_telemetry_logs_serial ON iot_telemetry_logs(device_serial, recorded_at);
            """)

    def _bootstrap_sqlite_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS nfc_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL UNIQUE,
                nama TEXT NOT NULL,
                username TEXT NOT NULL,
                role TEXT DEFAULT 'Operator',
                pin TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1,
                device_serial TEXT DEFAULT 'ETL-ESP32-001',
                total_taps INTEGER DEFAULT 0,
                total_work_sec INTEGER DEFAULT 0,
                total_sessions INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                last_login_at TEXT DEFAULT NULL
            );
            CREATE TABLE IF NOT EXISTS nfc_access_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uid TEXT NOT NULL,
                nama TEXT DEFAULT '-',
                username TEXT DEFAULT '-',
                role TEXT DEFAULT 'Operator',
                action_type TEXT NOT NULL,
                lock_duration_sec INTEGER DEFAULT 0,
                work_duration_sec INTEGER DEFAULT 0,
                work_duration_hms TEXT DEFAULT '00:00:00',
                check_in_time TEXT DEFAULT NULL,
                check_out_time TEXT DEFAULT NULL,
                device_serial TEXT DEFAULT 'ETL-ESP32-001',
                device_ip TEXT DEFAULT '0.0.0.0',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS device_locks (
                device_serial TEXT PRIMARY KEY,
                device_name TEXT DEFAULT 'Eternal Absensi Kerja',
                is_locked INTEGER DEFAULT 1,
                lock_status TEXT DEFAULT 'STANDBY',
                work_status TEXT DEFAULT 'STANDBY',
                work_elapsed_sec INTEGER DEFAULT 0,
                last_work_duration_sec INTEGER DEFAULT 0,
                last_work_duration_str TEXT DEFAULT '00:00:00',
                total_work_sec INTEGER DEFAULT 0,
                total_work_sessions INTEGER DEFAULT 0,
                check_in_time TEXT DEFAULT NULL,
                unlocked_by_uid TEXT DEFAULT NULL,
                unlocked_by_name TEXT DEFAULT NULL,
                unlocked_by_username TEXT DEFAULT NULL,
                unlocked_by_role TEXT DEFAULT NULL,
                unlock_duration_sec INTEGER DEFAULT 0,
                unlocked_at TEXT DEFAULT NULL,
                unlock_expires_at TEXT DEFAULT NULL,
                last_toggle_action TEXT DEFAULT 'WORK_CHECK_OUT',
                overtime_sec INTEGER DEFAULT 0,
                overtime_hms TEXT DEFAULT '00:00:00',
                offline_queue_count INTEGER DEFAULT 0,
                work_progress_pct INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS iot_devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_serial TEXT NOT NULL UNIQUE,
                device_name TEXT NOT NULL,
                mac_address TEXT DEFAULT NULL,
                model TEXT DEFAULT 'Eternal-ESP32',
                ip_address TEXT DEFAULT '0.0.0.0',
                ssid TEXT DEFAULT NULL,
                rssi INTEGER DEFAULT 0,
                wifi_rssi INTEGER DEFAULT 0,
                temperature_c REAL DEFAULT 0,
                humidity_pct REAL DEFAULT 0,
                heat_index_c REAL DEFAULT 0,
                firmware_version TEXT DEFAULT '3.4.0',
                mqtt_broker TEXT DEFAULT '192.168.25.105',
                status TEXT DEFAULT 'online',
                uptime_sec INTEGER DEFAULT 0,
                free_heap INTEGER DEFAULT 0,
                air_quality TEXT DEFAULT NULL,
                chip_temp_c REAL DEFAULT NULL,
                cpu_mhz INTEGER DEFAULT NULL,
                ram_used_pct REAL DEFAULT NULL,
                mem_used_pct REAL DEFAULT NULL,
                device_health TEXT DEFAULT NULL,
                signal_quality TEXT DEFAULT NULL,
                disconnect_reason TEXT DEFAULT 'NONE',
                disconnect_count INTEGER DEFAULT 0,
                last_seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS iot_telemetry_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_serial TEXT NOT NULL,
                temperature_c REAL DEFAULT 0,
                humidity_pct REAL DEFAULT 0,
                heat_index_c REAL DEFAULT 0,
                wifi_rssi INTEGER DEFAULT 0,
                is_locked INTEGER DEFAULT 1,
                work_active INTEGER DEFAULT 0,
                work_elapsed_sec INTEGER DEFAULT 0,
                remaining_sec INTEGER DEFAULT 0,
                uptime_sec INTEGER DEFAULT 0,
                free_heap INTEGER DEFAULT 0,
                discomfort_index REAL DEFAULT NULL,
                dew_point REAL DEFAULT NULL,
                air_quality_code INTEGER DEFAULT NULL,
                chip_temp_c REAL DEFAULT NULL,
                recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS work_attendance_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_serial TEXT DEFAULT 'ETL-ESP32-001',
                session_id INTEGER DEFAULT 0,
                uid TEXT NOT NULL,
                nama TEXT DEFAULT '-',
                username TEXT DEFAULT '-',
                role TEXT DEFAULT 'Operator',
                status TEXT DEFAULT 'WORKING',
                check_in_at TEXT DEFAULT CURRENT_TIMESTAMP,
                check_out_at TEXT DEFAULT NULL,
                check_in_wib TEXT DEFAULT NULL,
                check_out_wib TEXT DEFAULT NULL,
                duration_sec INTEGER DEFAULT 0,
                duration_hms TEXT DEFAULT '00:00:00',
                duration_detail TEXT DEFAULT NULL,
                suhu_in REAL DEFAULT NULL,
                humidity_in REAL DEFAULT NULL,
                suhu_out REAL DEFAULT NULL,
                humidity_out REAL DEFAULT NULL,
                trigger_event TEXT DEFAULT 'WORK_CHECK_IN',
                overtime_sec INTEGER DEFAULT 0,
                overtime_hms TEXT DEFAULT '00:00:00',
                offline_duration_sec INTEGER DEFAULT 0,
                shift_target_sec INTEGER DEFAULT 28800,
                recovered_session INTEGER DEFAULT 0,
                synced_from_offline INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
        """)
        conn.commit()

    # ------------------------------------------------------------------
    # Low-level dual-backend helpers
    # ------------------------------------------------------------------
    def _serialize(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}

    def _query(self, sql_pg: str, sql_sq: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
        if self.backend == "postgresql":
            with self._pg_conn(autocommit=True) as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(sql_pg, params)
                    return [self._serialize(dict(r)) for r in cur.fetchall()]
        conn = self._sqlite_connect()
        try:
            rows = conn.execute(sql_sq, params).fetchall()
            return [self._serialize(dict(r)) for r in rows]
        finally:
            conn.close()

    def _execute(self, sql_pg: str, sql_sq: str, params: Tuple[Any, ...] = ()) -> int:
        if self.backend == "postgresql":
            with self._pg_conn(autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql_pg, params)
                    return cur.rowcount
        conn = self._sqlite_connect()
        try:
            cur = conn.execute(sql_sq, params)
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def _audit(self, level: str, event_type: str, message: str, actor: str = "mqtt", details: Optional[Dict[str, Any]] = None) -> None:
        if self.control_db is None:
            return
        try:
            self.control_db.record_event(level, "eternal-iot", event_type, message, details=details, actor=actor, project_slug="eternal-iot")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # MQTT Single-Writer Ingestion (MQTT_DATA_SPEC.md VER 3.4.0)
    # ------------------------------------------------------------------
    def _ensure_device_row(self, serial: str, name: str = "Eternal Absensi Kerja") -> None:
        self._execute(
            """
            INSERT INTO iot_devices (device_serial, device_name, last_seen_at, updated_at)
            VALUES (%s, %s, NOW(), NOW())
            ON CONFLICT (device_serial) DO UPDATE SET last_seen_at = NOW(), updated_at = NOW()
            """,
            """
            INSERT INTO iot_devices (device_serial, device_name, last_seen_at, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT (device_serial) DO UPDATE SET last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            """,
            (serial, name),
        )

    def handle_mqtt_message(self, topic: str, payload_obj: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload_obj, dict):
            return {"handled": False, "reason": "non_dict_payload"}
        t_low = (topic or "").strip().lower()
        serial = str(payload_obj.get("MCID") or payload_obj.get("device_serial") or "ETL-ESP32-001").strip() or "ETL-ESP32-001"
        dev_name = str(payload_obj.get("device") or payload_obj.get("device_name") or "Eternal").strip()

        # Only process /SysCtrl belonging to Eternal devices
        if t_low.endswith("/sysctrl") or t_low == "sysctrl":
            if dev_name.lower() != "eternal" and not serial.upper().startswith("ETL-"):
                return {"handled": False, "reason": "not_eternal_sysctrl"}
            sts = str(payload_obj.get("STS") or "").upper()
            online = 1 if (sts == "ON" or _to_int(payload_obj.get("online"), 0) == 1) else 0
            status = "online" if online else "offline"
            rssi = _to_int(payload_obj.get("rssi"), 0)
            self._ensure_device_row(serial, dev_name)
            self._execute(
                """
                UPDATE iot_devices SET
                    device_name = %s,
                    mac_address = COALESCE(NULLIF(%s,''), mac_address),
                    model = COALESCE(NULLIF(%s,''), model),
                    ip_address = COALESCE(NULLIF(%s,''), ip_address),
                    ssid = COALESCE(NULLIF(%s,''), ssid),
                    firmware_version = COALESCE(NULLIF(%s,''), firmware_version),
                    rssi = %s, wifi_rssi = %s, status = %s,
                    signal_quality = COALESCE(NULLIF(%s,''), signal_quality),
                    disconnect_reason = COALESCE(NULLIF(%s,''), disconnect_reason),
                    disconnect_count = COALESCE(%s, disconnect_count),
                    last_seen_at = NOW(), updated_at = NOW()
                WHERE device_serial = %s
                """,
                """
                UPDATE iot_devices SET
                    device_name = ?,
                    mac_address = COALESCE(NULLIF(?,''), mac_address),
                    model = COALESCE(NULLIF(?,''), model),
                    ip_address = COALESCE(NULLIF(?,''), ip_address),
                    ssid = COALESCE(NULLIF(?,''), ssid),
                    firmware_version = COALESCE(NULLIF(?,''), firmware_version),
                    rssi = ?, wifi_rssi = ?, status = ?,
                    signal_quality = COALESCE(NULLIF(?,''), signal_quality),
                    disconnect_reason = COALESCE(NULLIF(?,''), disconnect_reason),
                    disconnect_count = COALESCE(?, disconnect_count),
                    last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE device_serial = ?
                """,
                (
                    dev_name,
                    str(payload_obj.get("MAC") or ""),
                    str(payload_obj.get("model") or ""),
                    str(payload_obj.get("MCIP") or ""),
                    str(payload_obj.get("ssid") or ""),
                    str(payload_obj.get("VER") or ""),
                    rssi, rssi, status,
                    str(payload_obj.get("signal_quality") or ""),
                    str(payload_obj.get("disconnect_reason") or ""),
                    _to_int(payload_obj.get("disconnect_count"), 0) if "disconnect_count" in payload_obj else None,
                    serial,
                ),
            )
            return {"handled": True, "action": "sysctrl_updated", "status": status}

        if t_low.endswith("/power_time"):
            self._ensure_device_row(serial, dev_name)
            self._execute(
                """
                UPDATE iot_devices SET
                    uptime_sec = COALESCE(%s, uptime_sec),
                    free_heap = COALESCE(%s, free_heap),
                    chip_temp_c = COALESCE(%s, chip_temp_c),
                    cpu_mhz = COALESCE(%s, cpu_mhz),
                    ram_used_pct = COALESCE(%s, ram_used_pct),
                    mem_used_pct = COALESCE(%s, mem_used_pct),
                    device_health = COALESCE(NULLIF(%s,''), device_health),
                    status = 'online', last_seen_at = NOW(), updated_at = NOW()
                WHERE device_serial = %s
                """,
                """
                UPDATE iot_devices SET
                    uptime_sec = COALESCE(?, uptime_sec),
                    free_heap = COALESCE(?, free_heap),
                    chip_temp_c = COALESCE(?, chip_temp_c),
                    cpu_mhz = COALESCE(?, cpu_mhz),
                    ram_used_pct = COALESCE(?, ram_used_pct),
                    mem_used_pct = COALESCE(?, mem_used_pct),
                    device_health = COALESCE(NULLIF(?,''), device_health),
                    status = 'online', last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE device_serial = ?
                """,
                (
                    _to_int(payload_obj.get("uptime_sec"), 0) if "uptime_sec" in payload_obj else None,
                    _to_int(payload_obj.get("free_heap"), 0) if "free_heap" in payload_obj else None,
                    _to_float(payload_obj.get("chip_temp")),
                    _to_int(payload_obj.get("cpu_mhz"), 0) if "cpu_mhz" in payload_obj else None,
                    _to_float(payload_obj.get("ram_used_pct")),
                    _to_float(payload_obj.get("mem_used_pct")),
                    str(payload_obj.get("device_health") or ""),
                    serial,
                ),
            )
            return {"handled": True, "action": "power_time_updated"}

        if t_low.endswith("/suhu"):
            temp_c = _to_float(payload_obj.get("suhu") if "suhu" in payload_obj else payload_obj.get("temperature_c"))
            hum = _to_float(payload_obj.get("humidity"))
            hi = _to_float(payload_obj.get("heat_index"))
            di = _to_float(payload_obj.get("discomfort_index"))
            dp = _to_float(payload_obj.get("dew_point"))
            aq = str(payload_obj.get("air_quality") or "")
            aq_code = _to_int(payload_obj.get("air_quality_code"), 0) if "air_quality_code" in payload_obj else None
            self._ensure_device_row(serial, dev_name)
            self._execute(
                """
                UPDATE iot_devices SET
                    temperature_c = COALESCE(%s, temperature_c),
                    humidity_pct = COALESCE(%s, humidity_pct),
                    heat_index_c = COALESCE(%s, heat_index_c),
                    air_quality = COALESCE(NULLIF(%s,''), air_quality),
                    last_seen_at = NOW(), updated_at = NOW()
                WHERE device_serial = %s
                """,
                """
                UPDATE iot_devices SET
                    temperature_c = COALESCE(?, temperature_c),
                    humidity_pct = COALESCE(?, humidity_pct),
                    heat_index_c = COALESCE(?, heat_index_c),
                    air_quality = COALESCE(NULLIF(?,''), air_quality),
                    last_seen_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE device_serial = ?
                """,
                (temp_c, hum, hi, aq, serial),
            )
            # Downsampling: insert at most once per 60s unless temperature shifted >= 0.5 C
            now_mono = time.monotonic()
            last_ts, last_temp = self._last_telemetry.get(serial, (0.0, None))
            temp_changed = temp_c is not None and (last_temp is None or abs(temp_c - last_temp) >= 0.5)
            should_insert = (now_mono - last_ts) >= 60.0 or temp_changed or last_ts == 0.0
            if should_insert and (temp_c is not None or hum is not None):
                self._last_telemetry[serial] = (now_mono, temp_c)
                self._execute(
                    """
                    INSERT INTO iot_telemetry_logs
                    (device_serial, temperature_c, humidity_pct, heat_index_c, discomfort_index, dew_point, air_quality_code)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    """
                    INSERT INTO iot_telemetry_logs
                    (device_serial, temperature_c, humidity_pct, heat_index_c, discomfort_index, dew_point, air_quality_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (serial, temp_c or 0.0, hum or 0.0, hi or 0.0, di, dp, aq_code),
                )
                return {"handled": True, "action": "telemetry_logged"}
            return {"handled": True, "action": "telemetry_downsampled"}

        if t_low.endswith("/attendance/status"):
            # Update ONLY device_locks live state — NEVER insert fake attendance rows!
            work_active = _to_int(payload_obj.get("work_active"), 0)
            work_status = str(payload_obj.get("work_status") or ("WORKING" if work_active else "STANDBY")).upper()
            is_locked = 0 if work_active else 1
            self._execute(
                """
                INSERT INTO device_locks (
                    device_serial, device_name, is_locked, lock_status, work_status,
                    work_elapsed_sec, last_work_duration_sec, last_work_duration_str,
                    total_work_sec, total_work_sessions, check_in_time,
                    unlocked_by_uid, unlocked_by_name, unlocked_by_username, unlocked_by_role,
                    overtime_sec, overtime_hms, offline_queue_count, work_progress_pct, updated_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                ON CONFLICT (device_serial) DO UPDATE SET
                    is_locked = EXCLUDED.is_locked,
                    lock_status = EXCLUDED.lock_status,
                    work_status = EXCLUDED.work_status,
                    work_elapsed_sec = EXCLUDED.work_elapsed_sec,
                    last_work_duration_sec = EXCLUDED.last_work_duration_sec,
                    last_work_duration_str = EXCLUDED.last_work_duration_str,
                    total_work_sec = EXCLUDED.total_work_sec,
                    total_work_sessions = EXCLUDED.total_work_sessions,
                    check_in_time = EXCLUDED.check_in_time,
                    unlocked_by_uid = EXCLUDED.unlocked_by_uid,
                    unlocked_by_name = EXCLUDED.unlocked_by_name,
                    unlocked_by_username = EXCLUDED.unlocked_by_username,
                    unlocked_by_role = EXCLUDED.unlocked_by_role,
                    overtime_sec = EXCLUDED.overtime_sec,
                    overtime_hms = EXCLUDED.overtime_hms,
                    offline_queue_count = EXCLUDED.offline_queue_count,
                    work_progress_pct = EXCLUDED.work_progress_pct,
                    updated_at = NOW()
                """,
                """
                INSERT INTO device_locks (
                    device_serial, device_name, is_locked, lock_status, work_status,
                    work_elapsed_sec, last_work_duration_sec, last_work_duration_str,
                    total_work_sec, total_work_sessions, check_in_time,
                    unlocked_by_uid, unlocked_by_name, unlocked_by_username, unlocked_by_role,
                    overtime_sec, overtime_hms, offline_queue_count, work_progress_pct, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT (device_serial) DO UPDATE SET
                    is_locked = excluded.is_locked,
                    lock_status = excluded.lock_status,
                    work_status = excluded.work_status,
                    work_elapsed_sec = excluded.work_elapsed_sec,
                    last_work_duration_sec = excluded.last_work_duration_sec,
                    last_work_duration_str = excluded.last_work_duration_str,
                    total_work_sec = excluded.total_work_sec,
                    total_work_sessions = excluded.total_work_sessions,
                    check_in_time = excluded.check_in_time,
                    unlocked_by_uid = excluded.unlocked_by_uid,
                    unlocked_by_name = excluded.unlocked_by_name,
                    unlocked_by_username = excluded.unlocked_by_username,
                    unlocked_by_role = excluded.unlocked_by_role,
                    overtime_sec = excluded.overtime_sec,
                    overtime_hms = excluded.overtime_hms,
                    offline_queue_count = excluded.offline_queue_count,
                    work_progress_pct = excluded.work_progress_pct,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    serial, dev_name, is_locked, work_status, work_status,
                    _to_int(payload_obj.get("work_elapsed_sec"), 0),
                    _to_int(payload_obj.get("last_work_duration_sec"), 0),
                    str(payload_obj.get("last_work_duration_str") or "00:00:00"),
                    _to_int(payload_obj.get("total_work_sec"), 0),
                    _to_int(payload_obj.get("total_work_sessions"), 0),
                    str(payload_obj.get("check_in_time") or ""),
                    str(payload_obj.get("active_uid") or "-"),
                    str(payload_obj.get("active_user") or "Standby"),
                    str(payload_obj.get("active_username") or "-"),
                    str(payload_obj.get("active_role") or "-"),
                    _to_int(payload_obj.get("overtime_sec"), 0),
                    str(payload_obj.get("overtime_hms") or "00:00:00"),
                    _to_int(payload_obj.get("offline_queue_count"), 0),
                    _to_int(payload_obj.get("work_progress_pct"), 0),
                ),
            )
            return {"handled": True, "action": "lock_status_updated", "work_status": work_status}

        if t_low.endswith("/attendance"):
            return self._handle_attendance_event(serial, payload_obj)

        if t_low.endswith("/rfid"):
            return self._handle_rfid_event(serial, payload_obj)

        return {"handled": False, "reason": "unmapped_topic"}

    def _handle_attendance_event(self, serial: str, p: Dict[str, Any]) -> Dict[str, Any]:
        event = str(p.get("event") or "ATTENDANCE").strip().upper()
        session_id = _to_int(p.get("session_id"), 0)
        uid = str(p.get("uid") or "-").strip()
        nama = str(p.get("nama") or "Tidak dikenal").strip()
        username = str(p.get("username") or "-").strip()
        role = str(p.get("role") or "Operator").strip()
        work_status = str(p.get("work_status") or "").strip().upper()
        is_checkout = (work_status == "COMPLETED") or ("CHECK_OUT" in event) or ("CHECKOUT" in event)
        status = "COMPLETED" if is_checkout else "WORKING"

        ci_raw = str(p.get("check_in_time") or p.get("time") or "").strip()
        co_raw = str(p.get("check_out_time") or "").strip()
        _, ci_wib = _parse_wib_date(ci_raw)
        _, co_wib = _parse_wib_date(co_raw) if (is_checkout and co_raw and co_raw.upper() != "SEDANG BEKERJA") else ("", "")

        dur_sec = _to_int(p.get("work_duration_sec"), 0)
        dur_hms = str(p.get("work_duration_hms") or _fmt_hms(dur_sec))
        dur_detail = str(p.get("work_duration_detail") or "")
        suhu_in = _to_float(p.get("suhu_in"))
        hum_in = _to_float(p.get("humidity_in"))
        suhu_out = _to_float(p.get("suhu_out"))
        hum_out = _to_float(p.get("humidity_out"))
        ot_sec = _to_int(p.get("overtime_sec"), 0)
        ot_hms = str(p.get("overtime_hms") or _fmt_hms(ot_sec))
        off_sec = _to_int(p.get("offline_duration_sec"), 0)
        shift_sec = _to_int(p.get("shift_target_sec"), 28800)
        recov = _to_int(p.get("recovered_session"), 0)
        synced = _to_int(p.get("synced_from_offline"), 0)

        # Upsert user profile (skip REMOTE placeholder unless named)
        if uid and uid not in ("-", "REMOTE"):
            self._upsert_user_internal(uid=uid, nama=nama, username=username, role=role, device_serial=serial)

        # Idempotent check against (device_serial, session_id, check_in_wib)
        existing = self._query(
            "SELECT id, status FROM work_attendance_sessions WHERE device_serial = %s AND session_id = %s AND check_in_wib = %s LIMIT 1",
            "SELECT id, status FROM work_attendance_sessions WHERE device_serial = ? AND session_id = ? AND check_in_wib = ? LIMIT 1",
            (serial, session_id, ci_wib),
        )
        if existing:
            row = existing[0]
            if row["status"] == status and (not is_checkout or status == "COMPLETED"):
                return {"handled": True, "action": "attendance_duplicate_skipped", "session_db_id": row["id"]}
            if is_checkout:
                self._execute(
                    """
                    UPDATE work_attendance_sessions SET
                        status = 'COMPLETED', check_out_at = NOW(), check_out_wib = %s,
                        duration_sec = %s, duration_hms = %s, duration_detail = %s,
                        suhu_out = COALESCE(%s, suhu_out), humidity_out = COALESCE(%s, humidity_out),
                        overtime_sec = %s, overtime_hms = %s, offline_duration_sec = %s,
                        synced_from_offline = %s, trigger_event = %s, updated_at = NOW()
                    WHERE id = %s
                    """,
                    """
                    UPDATE work_attendance_sessions SET
                        status = 'COMPLETED', check_out_at = CURRENT_TIMESTAMP, check_out_wib = ?,
                        duration_sec = ?, duration_hms = ?, duration_detail = ?,
                        suhu_out = COALESCE(?, suhu_out), humidity_out = COALESCE(?, humidity_out),
                        overtime_sec = ?, overtime_hms = ?, offline_duration_sec = ?,
                        synced_from_offline = ?, trigger_event = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (co_wib, dur_sec, dur_hms, dur_detail, suhu_out, hum_out, ot_sec, ot_hms, off_sec, synced, event, row["id"]),
                )
        else:
            if is_checkout:
                # Try closing matching open WORKING session first
                open_rows = self._query(
                    "SELECT id FROM work_attendance_sessions WHERE device_serial = %s AND uid = %s AND status = 'WORKING' ORDER BY id DESC LIMIT 1",
                    "SELECT id FROM work_attendance_sessions WHERE device_serial = ? AND uid = ? AND status = 'WORKING' ORDER BY id DESC LIMIT 1",
                    (serial, uid),
                )
                if open_rows:
                    self._execute(
                        """
                        UPDATE work_attendance_sessions SET
                            status = 'COMPLETED', session_id = %s, check_out_at = NOW(), check_out_wib = %s,
                            duration_sec = %s, duration_hms = %s, duration_detail = %s,
                            suhu_out = COALESCE(%s, suhu_out), humidity_out = COALESCE(%s, humidity_out),
                            overtime_sec = %s, overtime_hms = %s, offline_duration_sec = %s,
                            synced_from_offline = %s, trigger_event = %s, updated_at = NOW()
                        WHERE id = %s
                        """,
                        """
                        UPDATE work_attendance_sessions SET
                            status = 'COMPLETED', session_id = ?, check_out_at = CURRENT_TIMESTAMP, check_out_wib = ?,
                            duration_sec = ?, duration_hms = ?, duration_detail = ?,
                            suhu_out = COALESCE(?, suhu_out), humidity_out = COALESCE(?, humidity_out),
                            overtime_sec = ?, overtime_hms = ?, offline_duration_sec = ?,
                            synced_from_offline = ?, trigger_event = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (session_id, co_wib, dur_sec, dur_hms, dur_detail, suhu_out, hum_out, ot_sec, ot_hms, off_sec, synced, event, open_rows[0]["id"]),
                    )
                else:
                    self._execute(
                        """
                        INSERT INTO work_attendance_sessions (
                            device_serial, session_id, uid, nama, username, role, status,
                            check_in_wib, check_out_at, check_out_wib, duration_sec, duration_hms, duration_detail,
                            suhu_in, humidity_in, suhu_out, humidity_out, trigger_event,
                            overtime_sec, overtime_hms, offline_duration_sec, shift_target_sec, recovered_session, synced_from_offline
                        ) VALUES (%s,%s,%s,%s,%s,%s,'COMPLETED',%s,NOW(),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        """
                        INSERT INTO work_attendance_sessions (
                            device_serial, session_id, uid, nama, username, role, status,
                            check_in_wib, check_out_at, check_out_wib, duration_sec, duration_hms, duration_detail,
                            suhu_in, humidity_in, suhu_out, humidity_out, trigger_event,
                            overtime_sec, overtime_hms, offline_duration_sec, shift_target_sec, recovered_session, synced_from_offline
                        ) VALUES (?,?,?,?,?,?,'COMPLETED',?,CURRENT_TIMESTAMP,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            serial, session_id, uid, nama, username, role,
                            ci_wib, co_wib, dur_sec, dur_hms, dur_detail,
                            suhu_in, hum_in, suhu_out, hum_out, event,
                            ot_sec, ot_hms, off_sec, shift_sec, recov, synced,
                        ),
                    )
            else:
                self._execute(
                    """
                    INSERT INTO work_attendance_sessions (
                        device_serial, session_id, uid, nama, username, role, status,
                        check_in_wib, duration_sec, duration_hms, suhu_in, humidity_in,
                        trigger_event, shift_target_sec, recovered_session, synced_from_offline
                    ) VALUES (%s,%s,%s,%s,%s,%s,'WORKING',%s,0,'00:00:00',%s,%s,%s,%s,%s,%s)
                    """,
                    """
                    INSERT INTO work_attendance_sessions (
                        device_serial, session_id, uid, nama, username, role, status,
                        check_in_wib, duration_sec, duration_hms, suhu_in, humidity_in,
                        trigger_event, shift_target_sec, recovered_session, synced_from_offline
                    ) VALUES (?,?,?,?,?,?,'WORKING',?,0,'00:00:00',?,?,?,?,?,?)
                    """,
                    (serial, session_id, uid, nama, username, role, ci_wib, suhu_in, hum_in, event, shift_sec, recov, synced),
                )

        # Log into nfc_access_logs & update user cumulative stats
        self._execute(
            """
            INSERT INTO nfc_access_logs (uid, nama, username, role, action_type, work_duration_sec, work_duration_hms, check_in_time, check_out_time, device_serial)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            """
            INSERT INTO nfc_access_logs (uid, nama, username, role, action_type, work_duration_sec, work_duration_hms, check_in_time, check_out_time, device_serial)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (uid, nama, username, role, event, dur_sec, dur_hms, ci_wib, co_wib if is_checkout else "SEDANG BEKERJA", serial),
        )
        if uid and uid not in ("-", "REMOTE"):
            if is_checkout:
                u_total_sec = _to_int(p.get("user_total_work_sec"), 0)
                u_total_sess = _to_int(p.get("user_total_sessions"), 0)
                self._execute(
                    """
                    UPDATE nfc_users SET
                        total_taps = total_taps + 1,
                        total_work_sec = GREATEST(total_work_sec + %s, %s),
                        total_sessions = GREATEST(total_sessions + 1, %s),
                        last_login_at = NOW()
                    WHERE uid = %s
                    """,
                    """
                    UPDATE nfc_users SET
                        total_taps = total_taps + 1,
                        total_work_sec = MAX(total_work_sec + ?, ?),
                        total_sessions = MAX(total_sessions + 1, ?),
                        last_login_at = CURRENT_TIMESTAMP
                    WHERE uid = ?
                    """,
                    (dur_sec, u_total_sec, u_total_sess, uid),
                )
            else:
                self._execute(
                    "UPDATE nfc_users SET total_taps = total_taps + 1, last_login_at = NOW() WHERE uid = %s",
                    "UPDATE nfc_users SET total_taps = total_taps + 1, last_login_at = CURRENT_TIMESTAMP WHERE uid = ?",
                    (uid,),
                )

        return {"handled": True, "action": f"attendance_{status.lower()}", "session_id": session_id}

    def _handle_rfid_event(self, serial: str, p: Dict[str, Any]) -> Dict[str, Any]:
        uid = str(p.get("uid") or "-").strip()
        nama = str(p.get("nama") or "Belum Terdaftar").strip()
        username = str(p.get("username") or "-").strip()
        role = str(p.get("role") or "Guest").strip()
        rfid_status = str(p.get("status") or "").strip().lower()
        action = str(p.get("action") or f"RFID_{rfid_status.upper() or 'EVENT'}").strip()

        self._execute(
            """
            INSERT INTO nfc_access_logs (uid, nama, username, role, action_type, device_serial)
            VALUES (%s,%s,%s,%s,%s,%s)
            """,
            """
            INSERT INTO nfc_access_logs (uid, nama, username, role, action_type, device_serial)
            VALUES (?,?,?,?,?,?)
            """,
            (uid, nama, username, role, action, serial),
        )
        if rfid_status == "registered" and uid and uid != "-":
            self._upsert_user_internal(uid=uid, nama=nama, username=username, role=role, device_serial=serial)
        return {"handled": True, "action": f"rfid_{rfid_status or 'event'}"}

    def _upsert_user_internal(self, uid: str, nama: str, username: str, role: str, device_serial: str, is_active: int = 1) -> None:
        safe_name = nama if nama and nama != "Belum Terdaftar" else uid
        safe_user = username if username and username != "-" else uid.lower()
        safe_role = role if role and role != "Guest" else "Operator"
        self._execute(
            """
            INSERT INTO nfc_users (uid, nama, username, role, is_active, device_serial)
            VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT (uid) DO UPDATE SET
                nama = EXCLUDED.nama,
                username = EXCLUDED.username,
                role = EXCLUDED.role,
                is_active = EXCLUDED.is_active,
                device_serial = EXCLUDED.device_serial
            """,
            """
            INSERT INTO nfc_users (uid, nama, username, role, is_active, device_serial)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT (uid) DO UPDATE SET
                nama = excluded.nama,
                username = excluded.username,
                role = excluded.role,
                is_active = excluded.is_active,
                device_serial = excluded.device_serial
            """,
            (uid.upper(), safe_name, safe_user, safe_role, int(is_active), device_serial),
        )

    # ------------------------------------------------------------------
    # Public Query & Management API Helpers
    # ------------------------------------------------------------------
    def list_users(self) -> List[Dict[str, Any]]:
        return self._query(
            "SELECT * FROM nfc_users ORDER BY is_active DESC, nama ASC",
            "SELECT * FROM nfc_users ORDER BY is_active DESC, nama ASC",
        )

    def upsert_user(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        uid = str(payload.get("uid") or "").strip().upper()
        if not uid:
            raise ValueError("UID kartu NFC wajib diisi.")
        nama = str(payload.get("nama") or uid).strip()
        username = str(payload.get("username") or uid.lower()).strip()
        role = str(payload.get("role") or "Operator").strip()
        device_serial = str(payload.get("device_serial") or "ETL-ESP32-001").strip()
        is_active = 1 if bool(payload.get("is_active", True)) else 0
        self._upsert_user_internal(uid, nama, username, role, device_serial, is_active=is_active)
        self._audit("action", "eternal_user_upserted", f"User NFC '{nama}' ({uid}) disimpan", actor=actor)
        rows = self._query(
            "SELECT * FROM nfc_users WHERE uid = %s",
            "SELECT * FROM nfc_users WHERE uid = ?",
            (uid,),
        )
        return rows[0] if rows else {"uid": uid, "nama": nama}

    def delete_user(self, uid: str, actor: str = "system") -> bool:
        norm = (uid or "").strip().upper()
        self._execute("DELETE FROM nfc_users WHERE uid = %s", "DELETE FROM nfc_users WHERE uid = ?", (norm,))
        self._audit("action", "eternal_user_deleted", f"User NFC '{norm}' dihapus", actor=actor)
        return True

    def _list_sessions(
        self,
        device_serial: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        uid: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        rows = self._query(
            "SELECT * FROM work_attendance_sessions ORDER BY id DESC LIMIT %s",
            "SELECT * FROM work_attendance_sessions ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        out: List[Dict[str, Any]] = []
        s_low = (search or "").strip().lower()
        u_low = (uid or "").strip().lower()
        for r in rows:
            if device_serial and r.get("device_serial") and r["device_serial"] != device_serial:
                continue
            d_wib, disp_ci = _parse_wib_date(r.get("check_in_wib") or r.get("check_in_at"))
            r["date_wib"] = d_wib
            r["check_in_wib"] = disp_ci
            if r.get("check_out_wib"):
                _, r["check_out_wib"] = _parse_wib_date(r["check_out_wib"])
            if from_date and from_date != "all" and d_wib < from_date:
                continue
            if to_date and d_wib > to_date:
                continue
            if u_low and str(r.get("uid") or "").lower() != u_low:
                continue
            if s_low and s_low not in str(r.get("nama") or "").lower() and s_low not in str(r.get("uid") or "").lower():
                continue
            out.append(r)
        return out

    def get_summary(
        self,
        device_serial: str = "ETL-ESP32-001",
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        uid: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Dict[str, Any]:
        devices = self._query(
            "SELECT * FROM iot_devices WHERE device_serial = %s",
            "SELECT * FROM iot_devices WHERE device_serial = ?",
            (device_serial,),
        )
        locks = self._query(
            "SELECT * FROM device_locks WHERE device_serial = %s",
            "SELECT * FROM device_locks WHERE device_serial = ?",
            (device_serial,),
        )
        users = self.list_users()
        sessions = self._list_sessions(device_serial=device_serial, from_date=from_date, to_date=to_date, uid=uid, search=search, limit=250)
        logs = self._query(
            "SELECT * FROM nfc_access_logs ORDER BY id DESC LIMIT 100",
            "SELECT * FROM nfc_access_logs ORDER BY id DESC LIMIT 100",
        )
        if uid:
            u_low = uid.strip().lower()
            logs = [l for l in logs if str(l.get("uid") or "").lower() == u_low]
        if search:
            s_low = search.strip().lower()
            logs = [l for l in logs if s_low in str(l.get("nama") or "").lower() or s_low in str(l.get("uid") or "").lower()]

        today_wib = datetime.now(_WIB_TZ).strftime("%Y-%m-%d")
        daily_map: Dict[str, Dict[str, Any]] = {}
        emp_map: Dict[str, Dict[str, Any]] = {}
        completed_count = 0
        working_count = 0
        total_dur_sec = 0
        today_sessions = 0
        today_completed = 0
        today_work_sec = 0

        for s in sessions:
            is_w = str(s.get("status") or "").upper() == "WORKING"
            dur = _to_int(s.get("duration_sec"), 0)
            if is_w:
                working_count += 1
            else:
                completed_count += 1
            total_dur_sec += dur
            dk = s.get("date_wib") or today_wib
            if dk == today_wib:
                today_sessions += 1
                if not is_w:
                    today_completed += 1
                today_work_sec += dur
            dm = daily_map.setdefault(dk, {"date_wib": dk, "sessions": 0, "completed": 0, "work_sec": 0})
            dm["sessions"] += 1
            if not is_w:
                dm["completed"] += 1
            dm["work_sec"] += dur

            ek = str(s.get("uid") or s.get("nama") or "-")
            em = emp_map.setdefault(ek, {
                "nama": s.get("nama") or "-",
                "role": s.get("role") or "Operator",
                "is_working_now": False,
                "period_sessions": 0,
                "period_work_sec": 0,
                "all_time_sessions": 0,
                "all_time_work_sec": 0,
                "last_login_at": s.get("check_in_wib") or "",
            })
            if is_w:
                em["is_working_now"] = True
            em["period_sessions"] += 1
            em["period_work_sec"] += dur
            em["all_time_sessions"] += 1
            em["all_time_work_sec"] += dur
            if s.get("check_in_wib") and str(s["check_in_wib"]) > str(em["last_login_at"]):
                em["last_login_at"] = s["check_in_wib"]

        users_by_uid = {str(u.get("uid") or ""): u for u in users}
        by_employee = []
        for ek, em in emp_map.items():
            u_row = users_by_uid.get(ek) or {}
            at_sess = max(em["all_time_sessions"], _to_int(u_row.get("total_sessions"), 0))
            at_sec = max(em["all_time_work_sec"], _to_int(u_row.get("total_work_sec"), 0))
            by_employee.append({
                "nama": em["nama"],
                "role": em["role"],
                "is_working_now": em["is_working_now"],
                "period_sessions": em["period_sessions"],
                "period_work_hms": _fmt_hms(em["period_work_sec"]),
                "all_time_sessions": at_sess,
                "all_time_work_hms": _fmt_hms(at_sec),
                "last_login_at": em["last_login_at"],
            })
        by_employee.sort(key=lambda x: (not x["is_working_now"], -x["period_sessions"]))

        daily_breakdown = sorted(daily_map.values(), key=lambda x: x["date_wib"])
        denied_today = 0
        formatted_logs = []
        for l in logs:
            d_l, disp_l = _parse_wib_date(l.get("created_at"))
            if "DENIED" in str(l.get("action_type") or "").upper() and d_l == today_wib:
                denied_today += 1
            item = dict(l)
            item["created_at"] = disp_l
            formatted_logs.append(item)

        avg_sec = (total_dur_sec // len(sessions)) if sessions else 0
        active_users = sum(1 for u in users if _to_int(u.get("is_active"), 1) == 1)

        return {
            "ok": True,
            "backend": self.backend,
            "device_serial": device_serial,
            "device": devices[0] if devices else None,
            "lock": locks[0] if locks else None,
            "users": users,
            "sessions": sessions,
            "daily_breakdown": daily_breakdown,
            "by_employee": by_employee,
            "access_logs": formatted_logs,
            "totals": {
                "total_sessions": len(sessions),
                "completed_sessions": completed_count,
                "working_sessions": working_count,
                "total_work_hms": _fmt_hms(total_dur_sec),
                "avg_session_hms": _fmt_hms(avg_sec),
            },
            "summary": {
                "today_sessions": today_sessions,
                "today_completed": today_completed,
                "today_work_hms": _fmt_hms(today_work_sec),
                "working_now": working_count,
                "denied_taps_today": denied_today,
                "active_employees": active_users,
                "total_employees": len(users),
            },
        }

    def force_checkout_session(
        self,
        session_id: int,
        actor: str = "admin",
        mqtt_publisher: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        rows = self._query(
            "SELECT * FROM work_attendance_sessions WHERE id = %s",
            "SELECT * FROM work_attendance_sessions WHERE id = ?",
            (session_id,),
        )
        if not rows:
            raise ValueError(f"Sesi #{session_id} tidak ditemukan.")
        sess = rows[0]
        if str(sess.get("status") or "").upper() == "COMPLETED":
            return {"ok": True, "already_completed": True, "session": sess}

        now_wib = datetime.now(_WIB_TZ)
        co_wib = now_wib.strftime("%Y-%m-%d %H:%M:%S")
        dur_sec = _to_int(sess.get("duration_sec"), 0)
        if dur_sec <= 0 and sess.get("check_in_wib"):
            try:
                _, ci_str = _parse_wib_date(sess["check_in_wib"])
                ci_dt = datetime.strptime(ci_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_WIB_TZ)
                dur_sec = max(0, int((now_wib - ci_dt).total_seconds()))
            except Exception:
                dur_sec = 0
        shift_target = _to_int(sess.get("shift_target_sec"), 28800)
        ot_sec = max(0, dur_sec - shift_target)
        dur_hms = _fmt_hms(dur_sec)
        ot_hms = _fmt_hms(ot_sec)

        self._execute(
            """
            UPDATE work_attendance_sessions SET
                status = 'COMPLETED', check_out_at = NOW(), check_out_wib = %s,
                duration_sec = %s, duration_hms = %s, overtime_sec = %s, overtime_hms = %s,
                trigger_event = 'FORCE_CHECK_OUT', updated_at = NOW()
            WHERE id = %s
            """,
            """
            UPDATE work_attendance_sessions SET
                status = 'COMPLETED', check_out_at = CURRENT_TIMESTAMP, check_out_wib = ?,
                duration_sec = ?, duration_hms = ?, overtime_sec = ?, overtime_hms = ?,
                trigger_event = 'FORCE_CHECK_OUT', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (co_wib, dur_sec, dur_hms, ot_sec, ot_hms, session_id),
        )
        serial = str(sess.get("device_serial") or "ETL-ESP32-001")
        self._execute(
            """
            UPDATE device_locks SET
                is_locked = 1, lock_status = 'STANDBY', work_status = 'STANDBY',
                work_elapsed_sec = 0, last_work_duration_sec = %s, last_work_duration_str = %s,
                unlocked_by_uid = '-', unlocked_by_name = 'Standby', updated_at = NOW()
            WHERE device_serial = %s
            """,
            """
            UPDATE device_locks SET
                is_locked = 1, lock_status = 'STANDBY', work_status = 'STANDBY',
                work_elapsed_sec = 0, last_work_duration_sec = ?, last_work_duration_str = ?,
                unlocked_by_uid = '-', unlocked_by_name = 'Standby', updated_at = CURRENT_TIMESTAMP
            WHERE device_serial = ?
            """,
            (dur_sec, dur_hms, serial),
        )
        self._execute(
            """
            INSERT INTO nfc_access_logs (uid, nama, username, role, action_type, work_duration_sec, work_duration_hms, check_in_time, check_out_time, device_serial)
            VALUES (%s,%s,%s,%s,'FORCE_CHECK_OUT',%s,%s,%s,%s,%s)
            """,
            """
            INSERT INTO nfc_access_logs (uid, nama, username, role, action_type, work_duration_sec, work_duration_hms, check_in_time, check_out_time, device_serial)
            VALUES (?,?,?,?,'FORCE_CHECK_OUT',?,?,?,?,?)
            """,
            (sess.get("uid") or "-", sess.get("nama") or "-", sess.get("username") or "-", sess.get("role") or "Operator", dur_sec, dur_hms, sess.get("check_in_wib") or "", co_wib, serial),
        )
        mqtt_res = None
        if mqtt_publisher is not None:
            try:
                mqtt_res = mqtt_publisher("/Eternal/attendance/cmd", {"cmd": "off"})
            except Exception as exc:
                mqtt_res = {"published": False, "error": str(exc)}
        self._audit("action", "eternal_force_checkout", f"Force Check-Out sesi #{session_id} ({sess.get('nama')}, {dur_hms})", actor=actor)
        return {"ok": True, "session_id": session_id, "duration_sec": dur_sec, "duration_hms": dur_hms, "mqtt": mqtt_res}

    def delete_session(self, session_id: int, actor: str = "admin") -> Dict[str, Any]:
        rows = self._query(
            "SELECT id, nama, uid FROM work_attendance_sessions WHERE id = %s",
            "SELECT id, nama, uid FROM work_attendance_sessions WHERE id = ?",
            (session_id,),
        )
        if not rows:
            raise ValueError(f"Sesi #{session_id} tidak ditemukan.")
        self._execute(
            "DELETE FROM work_attendance_sessions WHERE id = %s",
            "DELETE FROM work_attendance_sessions WHERE id = ?",
            (session_id,),
        )
        self._audit("action", "eternal_session_deleted", f"Sesi #{session_id} ({rows[0].get('nama')}) dihapus", actor=actor)
        return {"ok": True, "deleted": session_id}

    def export_sessions_csv(
        self,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        uid: Optional[str] = None,
    ) -> str:
        sessions = self._list_sessions(from_date=from_date, to_date=to_date, uid=uid, limit=2000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id", "device_serial", "session_id", "uid", "nama", "username", "role",
            "status", "check_in_wib", "check_out_wib", "duration_hms", "overtime_hms",
            "suhu_in", "suhu_out", "trigger_event", "synced_from_offline",
        ])
        for s in sessions:
            writer.writerow([
                s.get("id", ""), s.get("device_serial", ""), s.get("session_id", ""),
                s.get("uid", ""), s.get("nama", ""), s.get("username", ""), s.get("role", ""),
                s.get("status", ""), s.get("check_in_wib", ""), s.get("check_out_wib", ""),
                s.get("duration_hms", "00:00:00"), s.get("overtime_hms", "00:00:00"),
                s.get("suhu_in", ""), s.get("suhu_out", ""),
                s.get("trigger_event", ""), s.get("synced_from_offline", 0),
            ])
        return buf.getvalue()

    def prune_old_telemetry(self, retention_days: Optional[int] = None) -> Dict[str, Any]:
        days = max(1, int(retention_days if retention_days is not None else settings.eternal_telemetry_retention_days))
        if self.backend == "postgresql":
            deleted = self._execute(
                "DELETE FROM iot_telemetry_logs WHERE recorded_at < NOW() - (%s || ' days')::interval",
                "DELETE FROM iot_telemetry_logs WHERE 1=0",
                (days,),
            )
        else:
            deleted = self._execute(
                "DELETE FROM iot_telemetry_logs WHERE 1=0",
                "DELETE FROM iot_telemetry_logs WHERE recorded_at < datetime('now', ?)",
                (f"-{days} days",),
            )
        return {"ok": True, "retention_days": days, "deleted_rows": deleted}
