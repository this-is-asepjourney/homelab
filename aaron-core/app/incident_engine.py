import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("aaron.incidents")

_SEVERITY_RANK = {"info": 1, "warn": 2, "warning": 2, "critical": 3, "error": 3}


def _normalize_severity(sev: str) -> str:
    s = (sev or "warn").strip().lower()
    if s in ("critical", "crit", "fatal", "error", "bad"):
        return "critical"
    if s in ("info", "low", "ok"):
        return "info"
    return "warn"


def _parse_iso(ts: Any) -> Optional[datetime]:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    raw = str(ts).strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _linear_slope(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return num / denom


class AaronIncidentEngine:
    """Aaron Brain v4.0 — Incident Lifecycle (Open → Ack → Resolved + MTTR) & Lightweight Predictive Health."""

    def __init__(self, db_manager, realtime_hub=None, notifier=None) -> None:
        self.db = db_manager
        self.realtime_hub = realtime_hub
        self.notifier = notifier

    def _publish(self, event: str, payload: Dict[str, Any]) -> None:
        if self.realtime_hub is None or getattr(self.realtime_hub, "client_count", 0) <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.realtime_hub.publish(event, payload))
        except RuntimeError:
            # Called from worker thread — publish_threadsafe if available
            try:
                if hasattr(self.realtime_hub, "publish_threadsafe"):
                    self.realtime_hub.publish_threadsafe(event, payload)
            except Exception:
                pass
        except Exception:
            pass

    def open_or_bump_incident(
        self,
        fingerprint: str,
        source: str,
        severity: str,
        title: str,
        message: str = "",
        target: str = "",
    ) -> Dict[str, Any]:
        fp = (fingerprint or f"{source}:{title}").strip()[:180]
        src = (source or "system").strip()[:64]
        sev = _normalize_severity(severity)
        ttl = (title or "Incident").strip()[:200]
        msg = str(message or "")[:2000]
        tgt = str(target or "").strip()[:128]
        now_iso = datetime.now(timezone.utc).isoformat()

        existing_rows = self.db.query_all(
            """
            SELECT * FROM aaron_incidents
            WHERE fingerprint = %s AND status IN ('open', 'acknowledged')
            ORDER BY id DESC LIMIT 1
            """,
            """
            SELECT * FROM aaron_incidents
            WHERE fingerprint = ? AND status IN ('open', 'acknowledged')
            ORDER BY id DESC LIMIT 1
            """,
            (fp,),
        )

        if existing_rows:
            cur = existing_rows[0]
            inc_id = int(cur["id"])
            old_sev = _normalize_severity(str(cur.get("severity", "warn")))
            new_sev = sev if _SEVERITY_RANK.get(sev, 2) > _SEVERITY_RANK.get(old_sev, 2) else old_sev
            new_count = int(cur.get("occurrence_count") or 1) + 1
            self.db.execute(
                """
                UPDATE aaron_incidents
                SET occurrence_count = %s, severity = %s, message = %s, updated_at = %s
                WHERE id = %s
                """,
                """
                UPDATE aaron_incidents
                SET occurrence_count = ?, severity = ?, message = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_count, new_sev, msg or str(cur.get("message") or ""), now_iso, inc_id),
            )
            updated = self.get_incident(inc_id) or cur
            self._publish("incident", {"action": "bumped", "incident": updated})
            return updated

        self.db.execute(
            """
            INSERT INTO aaron_incidents
            (fingerprint, source, severity, status, title, message, target, occurrence_count, opened_at, updated_at)
            VALUES (%s,%s,%s,'open',%s,%s,%s,1,%s,%s)
            """,
            """
            INSERT INTO aaron_incidents
            (fingerprint, source, severity, status, title, message, target, occurrence_count, opened_at, updated_at)
            VALUES (?,?,?,'open',?,?,?,1,?,?)
            """,
            (fp, src, sev, ttl, msg, tgt, now_iso, now_iso),
        )
        rows = self.db.query_all(
            "SELECT * FROM aaron_incidents WHERE fingerprint = %s ORDER BY id DESC LIMIT 1",
            "SELECT * FROM aaron_incidents WHERE fingerprint = ? ORDER BY id DESC LIMIT 1",
            (fp,),
        )
        created = rows[0] if rows else {"fingerprint": fp, "title": ttl, "severity": sev, "status": "open"}
        try:
            self.db.record_event(
                "warn" if sev in ("warn", "critical") else "info",
                src,
                "incident_opened",
                f"Incident baru [{sev.upper()}]: {ttl}" + (f" ({tgt})" if tgt else ""),
            )
        except Exception:
            pass
        self._publish("incident", {"action": "opened", "incident": created})
        return created

    def list_incidents(
        self,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(300, int(limit)))
        clauses: List[str] = []
        params_pg: List[Any] = []
        if status and status.strip().lower() not in ("all", ""):
            st = status.strip().lower()
            if st == "active":
                clauses.append("status IN ('open', 'acknowledged')")
            else:
                clauses.append("status = %s")
                params_pg.append(st)
        if severity and severity.strip().lower() not in ("all", ""):
            clauses.append("severity = %s")
            params_pg.append(_normalize_severity(severity))

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql_pg = f"SELECT * FROM aaron_incidents {where} ORDER BY id DESC LIMIT %s"
        sql_sq = sql_pg.replace("%s", "?")
        params = tuple(params_pg + [safe_limit])
        return self.db.query_all(sql_pg, sql_sq, params)

    def get_incident(self, incident_id: int) -> Optional[Dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT * FROM aaron_incidents WHERE id = %s LIMIT 1",
            "SELECT * FROM aaron_incidents WHERE id = ? LIMIT 1",
            (int(incident_id),),
        )
        return rows[0] if rows else None

    def acknowledge_incident(self, incident_id: int, actor: str = "system") -> Dict[str, Any]:
        cur = self.get_incident(incident_id)
        if cur is None:
            raise KeyError(f"Incident #{incident_id} tidak ditemukan.")
        now_iso = datetime.now(timezone.utc).isoformat()
        if str(cur.get("status")) != "resolved":
            self.db.execute(
                """
                UPDATE aaron_incidents
                SET status = 'acknowledged', acknowledged_at = %s, acknowledged_by = %s, updated_at = %s
                WHERE id = %s
                """,
                """
                UPDATE aaron_incidents
                SET status = 'acknowledged', acknowledged_at = ?, acknowledged_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, actor, now_iso, int(incident_id)),
            )
            self.db.record_event("action", "incidents", "incident_ack", f"Incident #{incident_id} di-ack oleh {actor}", actor=actor)
        updated = self.get_incident(incident_id) or cur
        self._publish("incident", {"action": "acknowledged", "incident": updated})
        return updated

    def resolve_incident(self, incident_id: int, actor: str = "system", note: str = "") -> Dict[str, Any]:
        cur = self.get_incident(incident_id)
        if cur is None:
            raise KeyError(f"Incident #{incident_id} tidak ditemukan.")
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        opened_dt = _parse_iso(cur.get("opened_at"))
        mttr_sec = max(0, int((now_dt - opened_dt).total_seconds())) if opened_dt else 0
        res_note = str(note or "").strip()[:1000]
        self.db.execute(
            """
            UPDATE aaron_incidents
            SET status = 'resolved', resolved_at = %s, resolved_by = %s, resolution_note = %s, mttr_sec = %s, updated_at = %s
            WHERE id = %s
            """,
            """
            UPDATE aaron_incidents
            SET status = 'resolved', resolved_at = ?, resolved_by = ?, resolution_note = ?, mttr_sec = ?, updated_at = ?
            WHERE id = ?
            """,
            (now_iso, actor, res_note, mttr_sec, now_iso, int(incident_id)),
        )
        self.db.record_event(
            "action",
            "incidents",
            "incident_resolved",
            f"Incident #{incident_id} diselesaikan oleh {actor} (MTTR {mttr_sec}s)",
            actor=actor,
        )
        updated = self.get_incident(incident_id) or cur
        self._publish("incident", {"action": "resolved", "incident": updated})
        return updated

    def summary_stats(self) -> Dict[str, Any]:
        rows = self.db.query_all(
            "SELECT status, severity, mttr_sec FROM aaron_incidents",
            "SELECT status, severity, mttr_sec FROM aaron_incidents",
        )
        open_cnt = 0
        ack_cnt = 0
        crit_open = 0
        resolved_cnt = 0
        mttrs: List[int] = []
        for r in rows:
            st = str(r.get("status") or "").lower()
            sev = str(r.get("severity") or "").lower()
            if st == "open":
                open_cnt += 1
                if sev == "critical":
                    crit_open += 1
            elif st == "acknowledged":
                ack_cnt += 1
                if sev == "critical":
                    crit_open += 1
            elif st == "resolved":
                resolved_cnt += 1
                if r.get("mttr_sec") is not None:
                    mttrs.append(int(r["mttr_sec"]))
        avg_mttr = round(sum(mttrs) / len(mttrs)) if mttrs else 0
        return {
            "open": open_cnt,
            "acknowledged": ack_cnt,
            "active_total": open_cnt + ack_cnt,
            "critical_open": crit_open,
            "resolved_total": resolved_cnt,
            "avg_mttr_sec": avg_mttr,
        }

    def predict_health(
        self,
        history_points: List[Dict[str, Any]],
        pln_tariff_idr: float = 1444.70,
    ) -> Dict[str, Any]:
        """Pure-Python statistical trend forecasting (EWMA + linear regression slope) with zero ML overhead."""
        pts = list(history_points or [])
        n = len(pts)
        xs_hours: List[float] = []
        disk_vals: List[float] = []
        ram_vals: List[float] = []
        watt_vals: List[float] = []

        t0 = _parse_iso(pts[0].get("recorded_at")) if pts else None
        for idx, p in enumerate(pts):
            dt = _parse_iso(p.get("recorded_at"))
            if t0 is not None and dt is not None:
                h = max(0.0, (dt - t0).total_seconds() / 3600.0)
            else:
                h = float(idx)
            xs_hours.append(h)
            disk_vals.append(float(p.get("disk_pct") or 0.0))
            ram_vals.append(float(p.get("ram_pct") or 0.0))
            watt_vals.append(float(p.get("power_watts") or 0.0))

        # 1. Disk Forecast
        cur_disk = round(disk_vals[-1], 2) if disk_vals else 0.0
        disk_slope_hr = _linear_slope(xs_hours, disk_vals) if n >= 2 else 0.0
        disk_slope_day = round(disk_slope_hr * 24.0, 3)
        days_to_full: Optional[float] = None
        if n >= 2 and disk_slope_day > 0.01:
            days_to_full = round(max(0.0, (100.0 - cur_disk) / disk_slope_day), 1)
        if cur_disk >= 85.0 or (days_to_full is not None and days_to_full <= 14.0):
            disk_status = "warning"
        elif cur_disk >= 75.0 or (days_to_full is not None and days_to_full <= 30.0):
            disk_status = "watch"
        else:
            disk_status = "ok"

        # 2. RAM Leak Trend
        cur_ram = round(ram_vals[-1], 2) if ram_vals else 0.0
        ram_slope_hr = round(_linear_slope(xs_hours, ram_vals), 3) if n >= 2 else 0.0
        leak_suspected = bool(n >= 4 and ram_slope_hr >= 0.8 and cur_ram >= 70.0)
        if leak_suspected or cur_ram >= 88.0:
            ram_status = "warning"
        elif (n >= 4 and ram_slope_hr >= 0.4) or cur_ram >= 78.0:
            ram_status = "watch"
        else:
            ram_status = "ok"

        # 3. Power & PLN Forecast
        latest_watts = round(watt_vals[-1], 2) if watt_vals else 0.0
        avg_watts = round(sum(watt_vals) / len(watt_vals), 2) if watt_vals else 0.0
        monthly_kwh = round((avg_watts * 24.0 * 30.0) / 1000.0, 2)
        monthly_idr = round(monthly_kwh * float(pln_tariff_idr or 1444.70))
        spike_detected = bool(n >= 4 and avg_watts > 0 and latest_watts > avg_watts * 1.35 and latest_watts > 20.0)
        power_status = "warning" if spike_detected else "ok"

        statuses = [disk_status, ram_status, power_status]
        if "warning" in statuses:
            outlook = "warning"
        elif "watch" in statuses:
            outlook = "watch"
        else:
            outlook = "healthy"

        return {
            "sample_count": n,
            "health_outlook": outlook,
            "disk_forecast": {
                "current_pct": cur_disk,
                "slope_pct_per_day": disk_slope_day,
                "days_to_full": days_to_full,
                "status": disk_status,
            },
            "ram_trend": {
                "current_pct": cur_ram,
                "slope_pct_per_hour": ram_slope_hr,
                "leak_suspected": leak_suspected,
                "status": ram_status,
            },
            "power_forecast": {
                "avg_watts": avg_watts,
                "latest_watts": latest_watts,
                "projected_monthly_kwh": monthly_kwh,
                "projected_monthly_idr": monthly_idr,
                "spike_detected": spike_detected,
                "status": power_status,
            },
        }
