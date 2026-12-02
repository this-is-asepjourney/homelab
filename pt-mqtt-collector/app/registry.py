"""Persistent MAC-anchored SQLite machine registry and duplicate/conflict alert manager."""

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Tuple


@dataclass
class RegisteredMachine:
    """Canonical machine identity anchored by unique hardware MAC address."""

    mac: str
    machine_id: str
    iot_model: str = "-"
    mcid: str = "-"
    ip: str = "-"
    firmware: str = "-"
    supplier: str = "-"
    process_id: str = "-"
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    total_messages: int = 0


@dataclass
class MachineAlert:
    """Detected identity conflict or duplicate alert (MAC/Model/MCID)."""

    alert_key: str
    alert_type: str
    severity: int  # 1=WARNING, 2=CRITICAL
    mac: str
    iot_model: str
    machine_id: str
    detail: str
    occurrences: int = 1
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0


@dataclass
class RegistrationResult:
    """Outcome of registering/updating a machine from an incoming MQTT packet."""

    machine: RegisteredMachine
    promoted_from: Optional[str] = None
    alerts: List[MachineAlert] = field(default_factory=list)


class MachineRegistry:
    """SQLite-backed MAC-unique machine registry with automatic duplicate/conflict alerting.

    Guarantees:
    - Hardware MAC address is the PRIMARY KEY (unique anchor per physical ESP32/device).
    - `machine_id` is UNIQUE across all registered devices so Grafana never gets duplicate rows.
    - Persists across collector restarts in SQLite WAL mode.
    - Raises structured alerts when:
      1. `DUPLICATE_MAC_AND_MODEL`: same MAC + same IOT_MODEL seen from a different IP concurrently.
      2. `CONFLICT_MAC_DIFF_MODEL`: same MAC suddenly reports a different IOT_MODEL.
      3. `DUPLICATE_MODEL_NO_MCID`: multiple distinct MACs share the same IOT_MODEL without unique MCIDs.
      4. `DUPLICATE_MCID`: multiple distinct MACs claim the same explicit MCID.
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS machine_registry (
                mac TEXT PRIMARY KEY,
                machine_id TEXT NOT NULL UNIQUE,
                iot_model TEXT NOT NULL DEFAULT '-',
                mcid TEXT NOT NULL DEFAULT '-',
                ip TEXT NOT NULL DEFAULT '-',
                firmware TEXT NOT NULL DEFAULT '-',
                supplier TEXT NOT NULL DEFAULT '-',
                process_id TEXT NOT NULL DEFAULT '-',
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                total_messages INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS machine_alerts (
                alert_key TEXT PRIMARY KEY,
                alert_type TEXT NOT NULL,
                severity INTEGER NOT NULL,
                mac TEXT NOT NULL,
                iot_model TEXT NOT NULL,
                machine_id TEXT NOT NULL,
                detail TEXT NOT NULL,
                occurrences INTEGER NOT NULL DEFAULT 1,
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def _row_to_machine(self, row: Tuple) -> RegisteredMachine:
        return RegisteredMachine(
            mac=str(row[0]),
            machine_id=str(row[1]),
            iot_model=str(row[2]),
            mcid=str(row[3]),
            ip=str(row[4]),
            firmware=str(row[5]),
            supplier=str(row[6]),
            process_id=str(row[7]),
            first_seen_at=float(row[8]),
            last_seen_at=float(row[9]),
            total_messages=int(row[10]),
        )

    def _row_to_alert(self, row: Tuple) -> MachineAlert:
        return MachineAlert(
            alert_key=str(row[0]),
            alert_type=str(row[1]),
            severity=int(row[2]),
            mac=str(row[3]),
            iot_model=str(row[4]),
            machine_id=str(row[5]),
            detail=str(row[6]),
            occurrences=int(row[7]),
            first_seen_at=float(row[8]),
            last_seen_at=float(row[9]),
        )

    def _upsert_alert_locked(
        self,
        alert_key: str,
        alert_type: str,
        severity: int,
        mac: str,
        iot_model: str,
        machine_id: str,
        detail: str,
        now: float,
    ) -> MachineAlert:
        existing = self._conn.execute(
            "SELECT alert_key, alert_type, severity, mac, iot_model, machine_id, detail, occurrences, first_seen_at, last_seen_at "
            "FROM machine_alerts WHERE alert_key = ?",
            (alert_key,),
        ).fetchone()
        if existing:
            occ = int(existing[7]) + 1
            self._conn.execute(
                "UPDATE machine_alerts SET severity=?, iot_model=?, machine_id=?, detail=?, occurrences=?, last_seen_at=? "
                "WHERE alert_key = ?",
                (severity, iot_model, machine_id, detail, occ, now, alert_key),
            )
            return MachineAlert(
                alert_key=alert_key,
                alert_type=alert_type,
                severity=severity,
                mac=mac,
                iot_model=iot_model,
                machine_id=machine_id,
                detail=detail,
                occurrences=occ,
                first_seen_at=float(existing[8]),
                last_seen_at=now,
            )

        self._conn.execute(
            "INSERT INTO machine_alerts (alert_key, alert_type, severity, mac, iot_model, machine_id, detail, occurrences, first_seen_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (alert_key, alert_type, severity, mac, iot_model, machine_id, detail, now, now),
        )
        return MachineAlert(
            alert_key=alert_key,
            alert_type=alert_type,
            severity=severity,
            mac=mac,
            iot_model=iot_model,
            machine_id=machine_id,
            detail=detail,
            occurrences=1,
            first_seen_at=now,
            last_seen_at=now,
        )

    def _machine_id_owner_locked(self, machine_id: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT mac FROM machine_registry WHERE machine_id = ?",
            (machine_id,),
        ).fetchone()
        return str(row[0]) if row else None

    def _allocate_unique_id_locked(self, base_name: str, mac: str) -> Tuple[str, Optional[str]]:
        """Return (unique_machine_id, conflicting_other_mac_or_None)."""
        owner = self._machine_id_owner_locked(base_name)
        if owner is None or owner == mac:
            return base_name, None
        suffix = mac.replace(":", "").replace("-", "")[-4:] or "DUP"
        candidate = f"{base_name}-{suffix}"
        idx = 2
        while True:
            cand_owner = self._machine_id_owner_locked(candidate)
            if cand_owner is None or cand_owner == mac:
                return candidate, owner
            candidate = f"{base_name}-{suffix}-{idx}"
            idx += 1

    def upsert_machine(
        self,
        mac: str,
        explicit_mcid: Optional[str] = None,
        iot_model: Optional[str] = None,
        ip: Optional[str] = None,
        firmware: Optional[str] = None,
        supplier: Optional[str] = None,
        process_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> RegistrationResult:
        """Persistently register or update a machine anchored by its unique MAC address."""
        ts = now if now is not None else time.time()
        norm_mac = mac.strip().upper()
        clean_mcid = explicit_mcid.strip() if explicit_mcid and explicit_mcid.strip() != "-" else None
        clean_model = iot_model.strip() if iot_model and iot_model.strip() != "-" else None
        clean_ip = ip.strip() if ip and ip.strip() != "-" else None
        clean_fw = firmware.strip() if firmware and firmware.strip() != "-" else None
        clean_sup = supplier.strip() if supplier and supplier.strip() != "-" else None
        clean_proc = process_id.strip() if process_id and process_id.strip() != "-" else None

        alerts: List[MachineAlert] = []
        promoted_from: Optional[str] = None

        with self._lock:
            row = self._conn.execute(
                "SELECT mac, machine_id, iot_model, mcid, ip, firmware, supplier, process_id, first_seen_at, last_seen_at, total_messages "
                "FROM machine_registry WHERE mac = ?",
                (norm_mac,),
            ).fetchone()

            if row:
                cur = self._row_to_machine(row)
                # Alert 1: Same MAC + Same IOT_MODEL reporting from a different IP concurrently
                if clean_ip and cur.ip not in ("-", clean_ip) and (ts - cur.last_seen_at) <= 120.0:
                    eff_model = clean_model or cur.iot_model
                    if clean_model and cur.iot_model != "-" and clean_model == cur.iot_model:
                        alerts.append(
                            self._upsert_alert_locked(
                                alert_key=f"dup_mac_model:{norm_mac}",
                                alert_type="DUPLICATE_MAC_AND_MODEL",
                                severity=2,
                                mac=norm_mac,
                                iot_model=eff_model,
                                machine_id=cur.machine_id,
                                detail=f"MAC {norm_mac} & Model {eff_model} terdeteksi dari 2 IP berbeda ({cur.ip} vs {clean_ip})",
                                now=ts,
                            )
                        )
                    else:
                        alerts.append(
                            self._upsert_alert_locked(
                                alert_key=f"dup_mac_ip:{norm_mac}",
                                alert_type="DUPLICATE_MAC_DIFF_IP",
                                severity=2,
                                mac=norm_mac,
                                iot_model=eff_model,
                                machine_id=cur.machine_id,
                                detail=f"MAC {norm_mac} aktif bersamaan dari IP {cur.ip} dan {clean_ip}",
                                now=ts,
                            )
                        )

                # Alert 2: Same MAC suddenly reports a different IOT_MODEL
                if clean_model and cur.iot_model not in ("-", clean_model):
                    alerts.append(
                        self._upsert_alert_locked(
                            alert_key=f"conflict_mac_model:{norm_mac}",
                            alert_type="CONFLICT_MAC_DIFF_MODEL",
                            severity=2,
                            mac=norm_mac,
                            iot_model=clean_model,
                            machine_id=cur.machine_id,
                            detail=f"MAC {norm_mac} berubah IOT_MODEL dari {cur.iot_model} menjadi {clean_model}",
                            now=ts,
                        )
                    )

                new_machine_id = cur.machine_id
                desired_base = clean_mcid or (clean_model if cur.machine_id == norm_mac else None)
                if desired_base and desired_base != cur.machine_id:
                    allocated_id, conflict_mac = self._allocate_unique_id_locked(desired_base, norm_mac)
                    if conflict_mac:
                        if clean_mcid:
                            alerts.append(
                                self._upsert_alert_locked(
                                    alert_key=f"dup_mcid:{clean_mcid}:{norm_mac}",
                                    alert_type="DUPLICATE_MCID",
                                    severity=2,
                                    mac=norm_mac,
                                    iot_model=clean_model or cur.iot_model,
                                    machine_id=allocated_id,
                                    detail=f"MCID {clean_mcid} sudah dipakai MAC {conflict_mac}; dialokasikan sebagai {allocated_id}",
                                    now=ts,
                                )
                            )
                        elif clean_model:
                            alerts.append(
                                self._upsert_alert_locked(
                                    alert_key=f"dup_model:{clean_model}:{norm_mac}",
                                    alert_type="DUPLICATE_MODEL_NO_MCID",
                                    severity=1,
                                    mac=norm_mac,
                                    iot_model=clean_model,
                                    machine_id=allocated_id,
                                    detail=f"IOT_MODEL {clean_model} dipakai lebih dari 1 MAC ({conflict_mac} & {norm_mac}) tanpa MCID unik",
                                    now=ts,
                                )
                            )
                    if allocated_id != cur.machine_id:
                        promoted_from = cur.machine_id
                        new_machine_id = allocated_id

                updated = RegisteredMachine(
                    mac=norm_mac,
                    machine_id=new_machine_id,
                    iot_model=clean_model or cur.iot_model,
                    mcid=clean_mcid or cur.mcid,
                    ip=clean_ip or cur.ip,
                    firmware=clean_fw or cur.firmware,
                    supplier=clean_sup or cur.supplier,
                    process_id=clean_proc or cur.process_id,
                    first_seen_at=cur.first_seen_at,
                    last_seen_at=ts,
                    total_messages=cur.total_messages + 1,
                )
                self._conn.execute(
                    """
                    UPDATE machine_registry
                    SET machine_id=?, iot_model=?, mcid=?, ip=?, firmware=?, supplier=?, process_id=?,
                        last_seen_at=?, total_messages=?
                    WHERE mac=?
                    """,
                    (
                        updated.machine_id,
                        updated.iot_model,
                        updated.mcid,
                        updated.ip,
                        updated.firmware,
                        updated.supplier,
                        updated.process_id,
                        updated.last_seen_at,
                        updated.total_messages,
                        norm_mac,
                    ),
                )
                self._conn.commit()
                return RegistrationResult(machine=updated, promoted_from=promoted_from, alerts=alerts)

            # Brand new MAC -> allocate guaranteed-unique machine_id
            base = clean_mcid or clean_model or norm_mac
            allocated_id, conflict_mac = self._allocate_unique_id_locked(base, norm_mac)
            if conflict_mac:
                if clean_mcid:
                    alerts.append(
                        self._upsert_alert_locked(
                            alert_key=f"dup_mcid:{clean_mcid}:{norm_mac}",
                            alert_type="DUPLICATE_MCID",
                            severity=2,
                            mac=norm_mac,
                            iot_model=clean_model or "-",
                            machine_id=allocated_id,
                            detail=f"MCID {clean_mcid} sudah dipakai MAC {conflict_mac}; dialokasikan sebagai {allocated_id}",
                            now=ts,
                        )
                    )
                elif clean_model:
                    alerts.append(
                        self._upsert_alert_locked(
                            alert_key=f"dup_model:{clean_model}:{norm_mac}",
                            alert_type="DUPLICATE_MODEL_NO_MCID",
                            severity=1,
                            mac=norm_mac,
                            iot_model=clean_model,
                            machine_id=allocated_id,
                            detail=f"IOT_MODEL {clean_model} dipakai lebih dari 1 MAC ({conflict_mac} & {norm_mac}) tanpa MCID unik",
                            now=ts,
                        )
                    )

            created = RegisteredMachine(
                mac=norm_mac,
                machine_id=allocated_id,
                iot_model=clean_model or "-",
                mcid=clean_mcid or "-",
                ip=clean_ip or "-",
                firmware=clean_fw or "-",
                supplier=clean_sup or "-",
                process_id=clean_proc or "-",
                first_seen_at=ts,
                last_seen_at=ts,
                total_messages=1,
            )
            self._conn.execute(
                """
                INSERT INTO machine_registry
                (mac, machine_id, iot_model, mcid, ip, firmware, supplier, process_id, first_seen_at, last_seen_at, total_messages)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created.mac,
                    created.machine_id,
                    created.iot_model,
                    created.mcid,
                    created.ip,
                    created.firmware,
                    created.supplier,
                    created.process_id,
                    created.first_seen_at,
                    created.last_seen_at,
                    created.total_messages,
                ),
            )
            self._conn.commit()
            return RegistrationResult(machine=created, promoted_from=None, alerts=alerts)

    def list_machines(self) -> List[RegisteredMachine]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT mac, machine_id, iot_model, mcid, ip, firmware, supplier, process_id, first_seen_at, last_seen_at, total_messages "
                "FROM machine_registry ORDER BY first_seen_at ASC"
            ).fetchall()
        return [self._row_to_machine(r) for r in rows]

    def list_alerts(self) -> List[MachineAlert]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT alert_key, alert_type, severity, mac, iot_model, machine_id, detail, occurrences, first_seen_at, last_seen_at "
                "FROM machine_alerts ORDER BY last_seen_at DESC"
            ).fetchall()
        return [self._row_to_alert(r) for r in rows]

    def alerts_by_mac(self) -> Dict[str, List[MachineAlert]]:
        grouped: Dict[str, List[MachineAlert]] = {}
        for alert in self.list_alerts():
            grouped.setdefault(alert.mac, []).append(alert)
        return grouped

    def close(self) -> None:
        with self._lock:
            self._conn.close()
