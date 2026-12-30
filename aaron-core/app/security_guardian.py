import asyncio
import logging
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

from .auth import revoke_all_sessions
from .config import settings

logger = logging.getLogger("aaron.guardian")

_SUSPICIOUS_PATTERNS = (
    "/.env",
    "/.git",
    "/wp-login",
    "/wp-admin",
    "/xmlrpc.php",
    "/phpmyadmin",
    "/actuator",
    "/.aws",
    "/cgi-bin",
    "/etc/passwd",
    "..",
)
_WEAK_PASSWORDS = {"aaron123", "wokeh123", "admin", "admin123", "password", "123456", "12345678"}
_PLACEHOLDER_SECRETS = {
    "aaron-homelab-key-2026",
    "aaron-core-hmac-secret-2026",
    "api_key_acak_panjang",
    "secret_hmac_acak_panjang",
    "ganti_api_key_aaron",
    "ganti_secret_hmac_aaron",
}
_SENSITIVE_SUBDOMAINS = (
    "adminer",
    "logs",
    "prom",
    "cadvisor",
    "coolify",
    "nodered",
    "syncthing",
    "minio",
    "aaron",
)
_LOCAL_SAFE_IPS = {"127.0.0.1", "::1", "localhost", "testclient"}


class AaronSecurityGuardian:
    """Active homelab security guardian: audit, scanner/brute-force auto-ban, Docker anomaly watchdog & panic lockdown."""

    def __init__(
        self,
        db_manager,
        redis_store,
        docker_manager=None,
        router_sync=None,
        notifier=None,
        realtime_hub=None,
    ) -> None:
        self.db = db_manager
        self.redis = redis_store
        self.docker = docker_manager
        self.router_sync = router_sync
        self.notifier = notifier
        self.realtime_hub = realtime_hub

        self._probe_strikes: Dict[str, Deque[float]] = defaultdict(deque)
        self._login_strikes: Dict[str, Deque[float]] = defaultdict(deque)
        self._repeat_offenders: Dict[str, int] = defaultdict(int)
        self._known_containers: set[str] = set()

    # ------------------------------------------------------------------
    # Persistent Lockdown State
    # ------------------------------------------------------------------
    def _read_state(self) -> Dict[str, Any]:
        return settings.read_storage_json(
            "config/security_state.json",
            {"lockdown_active": False, "lockdown_at": None, "lockdown_by": None, "last_digest_ts": 0},
        )

    def _write_state(self, state: Dict[str, Any]) -> None:
        settings.write_storage_json("config/security_state.json", state)

    def is_lockdown_active(self) -> bool:
        return bool(self._read_state().get("lockdown_active", False))

    # ------------------------------------------------------------------
    # Scanner & Brute-Force Detection + Auto-Ban
    # ------------------------------------------------------------------
    @staticmethod
    def is_suspicious_path(path: str) -> bool:
        raw = (path or "").strip().lower()
        if not raw:
            return False
        # Avoid blocking valid API paths inadvertently unless traversal ".." is present
        if ".." in raw:
            return True
        return any(pat in raw for pat in _SUSPICIOUS_PATTERNS if pat != "..")

    def is_ip_blocked(self, ip: str) -> Optional[Dict[str, Any]]:
        norm = (ip or "").strip()
        if not norm:
            return None
        return self.redis.get_ip_ban(norm)

    def _prune_window(self, dq: Deque[float], window_sec: int, now: float) -> None:
        while dq and (now - dq[0]) > window_sec:
            dq.popleft()

    def _notify_bg(self, title: str, message: str, level: str = "warn", dedup_key: Optional[str] = None, cooldown_sec: int = 120) -> None:
        if self.notifier is None:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self.notifier.send_alert(
                    title=title,
                    message=message,
                    level=level,
                    dedup_key=dedup_key,
                    cooldown_sec=cooldown_sec,
                )
            )
        except RuntimeError:
            pass

    def ban_ip(
        self,
        ip: str,
        duration_sec: int = 900,
        reason: str = "manual_ban",
        actor: str = "admin",
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        norm = (ip or "").strip()
        if not norm:
            raise ValueError("IP wajib diisi.")
        entry = self.redis.ban_ip(norm, duration_sec=duration_sec, reason=reason, meta=meta)
        self.db.record_event(
            "warn",
            "guardian",
            "security_ip_banned",
            f"IP {norm} diblokir selama {entry['duration_sec']}s ({reason})",
            details=entry,
            actor=actor,
        )
        return entry

    def unban_ip(self, ip: str, actor: str = "admin") -> Dict[str, Any]:
        norm = (ip or "").strip()
        removed = self.redis.unban_ip(norm)
        self._probe_strikes.pop(norm, None)
        self._login_strikes.pop(norm, None)
        self.db.record_event(
            "action",
            "guardian",
            "security_ip_unbanned",
            f"Blokir IP {norm} dicabut oleh {actor}",
            actor=actor,
        )
        return {"ok": True, "ip": norm, "removed": removed}

    def list_bans(self) -> List[Dict[str, Any]]:
        return self.redis.list_banned_ips()

    def record_suspicious_request(
        self,
        ip: str,
        path: str,
        country: str = "",
        user_agent: str = "",
    ) -> Dict[str, Any]:
        norm = (ip or "unknown").strip()
        now = time.time()
        dq = self._probe_strikes[norm]
        self._prune_window(dq, 600, now)
        dq.append(now)
        strikes = len(dq)

        self.db.record_event(
            "warn",
            "guardian",
            "security_probe",
            f"Probe mencurigakan {path} dari {norm}{f' ({country})' if country else ''} [strike {strikes}]",
            details={"ip": norm, "path": path[:200], "country": country, "ua": user_agent[:120], "strikes": strikes},
            actor=norm,
        )

        banned_entry = None
        if norm not in _LOCAL_SAFE_IPS and strikes >= 3:
            self._repeat_offenders[norm] += 1
            dur = 86400 if self._repeat_offenders[norm] >= 2 else 900
            banned_entry = self.ban_ip(
                norm,
                duration_sec=dur,
                reason=f"scanner_probe ({path[:60]})",
                actor="guardian",
                meta={"country": country, "strikes": strikes},
            )
            self._notify_bg(
                title=f"Auto-Ban Scanner: {norm}",
                message=f"IP `{norm}` ({country or '-'}) memindai `{path}` ({strikes}x) dan diblokir `{dur // 60} menit`.",
                level="error",
                dedup_key=f"ban_probe:{norm}",
                cooldown_sec=300,
            )
        return {"ip": norm, "strikes": strikes, "banned": banned_entry}

    async def record_login_failure(
        self,
        ip: str,
        username: str,
        country: str = "",
        user_agent: str = "",
    ) -> Dict[str, Any]:
        norm = (ip or "unknown").strip()
        now = time.time()
        dq = self._login_strikes[norm]
        self._prune_window(dq, 900, now)
        dq.append(now)
        strikes = len(dq)

        banned_entry = None
        if norm not in _LOCAL_SAFE_IPS and strikes >= 5:
            dur = 86400 if strikes >= 10 else 900
            banned_entry = self.ban_ip(
                norm,
                duration_sec=dur,
                reason=f"login_bruteforce ({strikes}x gagal, user={username[:32]})",
                actor="guardian",
                meta={"country": country, "strikes": strikes, "user": username[:32]},
            )
            if self.notifier is not None:
                await self.notifier.send_alert(
                    title=f"Auto-Ban Brute-Force: {norm}",
                    message=f"IP `{norm}` ({country or '-'}) gagal login `{strikes}x` (user: `{username}`). Diblokir `{dur // 60} menit`.",
                    level="error",
                    dedup_key=f"ban_login:{norm}",
                    cooldown_sec=300,
                )
        return {"ip": norm, "strikes": strikes, "banned": banned_entry}

    # ------------------------------------------------------------------
    # Security Posture Audit (0 - 100)
    # ------------------------------------------------------------------
    def run_audit(self) -> Dict[str, Any]:
        score = 100
        findings: List[Dict[str, str]] = []

        if not settings.auth_enabled:
            score -= 40
            findings.append({
                "severity": "critical",
                "title": "Autentikasi Aaron Core Nonaktif",
                "recommendation": "Set AARON_AUTH_ENABLED=true di .env dan restart aaron-core.",
            })

        admin_pw = str(settings.admin_password or "")
        if admin_pw.lower() in _WEAK_PASSWORDS or len(admin_pw) < 8:
            score -= 20
            findings.append({
                "severity": "critical",
                "title": "Password Admin Lemah / Default",
                "recommendation": "Ganti AARON_ADMIN_PASSWORD minimal 12 karakter unik (atau ubah lewat menu Password).",
            })

        if settings.api_key in _PLACEHOLDER_SECRETS or len(settings.api_key) < 20:
            score -= 10
            findings.append({
                "severity": "warn",
                "title": "AARON_API_KEY Masih Default / Pendek",
                "recommendation": "Generate key baru dengan `openssl rand -hex 32` di .env.",
            })

        if settings.secret_key in _PLACEHOLDER_SECRETS or len(settings.secret_key) < 24:
            score -= 5
            findings.append({
                "severity": "warn",
                "title": "AARON_SECRET_KEY Masih Default / Pendek",
                "recommendation": "Generate HMAC secret baru dengan `openssl rand -hex 32` di .env.",
            })

        if getattr(settings, "cookie_secure_mode", "auto") == "false":
            score -= 10
            findings.append({
                "severity": "warn",
                "title": "Cookie Secure Dinonaktifkan",
                "recommendation": "Set AARON_COOKIE_SECURE=auto (atau always) agar cookie sesi selalu terenkripsi di HTTPS.",
            })

        # Inspect exposed sensitive routes from cloudflared/routes.json
        otp_checklist: List[str] = []
        if self.router_sync is not None:
            try:
                dns_info = self.router_sync.list_dns_routes()
                for r in dns_info.get("public_routes", []):
                    host = str(r.get("hostname") or "").lower()
                    sub = host.split(".", 1)[0]
                    if sub in _SENSITIVE_SUBDOMAINS:
                        otp_checklist.append(host)
            except Exception:
                pass
        if otp_checklist:
            findings.append({
                "severity": "info",
                "title": f"{len(otp_checklist)} Subdomain Admin Publik Perlu Cloudflare Access OTP",
                "recommendation": f"Pastikan dilindungi Zero Trust Email OTP: {', '.join(sorted(otp_checklist))}",
            })

        score = max(0, min(100, score))
        grade = "A" if score >= 90 else ("B" if score >= 75 else ("C" if score >= 60 else "D"))
        state = self._read_state()
        return {
            "score": score,
            "grade": grade,
            "findings": findings,
            "otp_checklist": sorted(otp_checklist),
            "lockdown_active": bool(state.get("lockdown_active", False)),
            "lockdown_at": state.get("lockdown_at"),
            "lockdown_by": state.get("lockdown_by"),
            "banned_count": len(self.list_bans()),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    def get_status(self) -> Dict[str, Any]:
        audit = self.run_audit()
        all_events = self.db.get_events(limit=120)
        sec_events = [
            e for e in all_events
            if str(e.get("source") or "") == "guardian"
            or str(e.get("event_type") or "").startswith("security_")
            or str(e.get("event_type") or "") in ("login_failed", "login", "logout", "password_changed")
        ][:40]
        return {
            "ok": True,
            **audit,
            "banned_ips": self.list_bans(),
            "security_events": sec_events,
        }

    # ------------------------------------------------------------------
    # Docker Anomaly Watchdog
    # ------------------------------------------------------------------
    async def inspect_docker_change(self, summary: str, snapshot: Dict[str, Any]) -> None:
        if not snapshot or not snapshot.get("available"):
            return
        low_sum = (summary or "").lower()
        # Alert on unexpected crash / die / oom events
        if any(tok in low_sum for tok in (":die", ":oom")):
            cname = summary.split(":", 1)[0]
            self.db.record_event(
                "warn",
                "guardian",
                "security_docker_anomaly",
                f"Container event kritis terdeteksi: {summary}",
                details={"summary": summary},
                actor="guardian",
            )
            if self.notifier is not None:
                await self.notifier.send_alert(
                    title=f"Docker Anomali: {cname}",
                    message=f"Event `{summary}` terdeteksi oleh Aaron Guardian.",
                    level="warn",
                    dedup_key=f"docker_anom:{cname}",
                    cooldown_sec=300,
                )

        # Detect newly appeared unknown containers
        try:
            known_svc = {
                str(s.get("container_name") or "").lower()
                for s in self.db.query_all("SELECT container_name FROM aaron_services", "SELECT container_name FROM aaron_services")
                if s.get("container_name")
            }
            known_svc.update({
                str(s.get("slug") or "").lower()
                for s in self.db.query_all("SELECT slug FROM aaron_services", "SELECT slug FROM aaron_services")
                if s.get("slug")
            })
        except Exception:
            known_svc = set()

        current_names = {str(c.get("name") or "") for c in snapshot.get("containers", []) if c.get("name")}
        if not self._known_containers:
            self._known_containers = set(current_names)
            return

        new_names = current_names - self._known_containers
        self._known_containers = set(current_names)
        for cname in sorted(new_names):
            norm = cname.lower()
            if norm in known_svc or norm.replace("_", "-") in known_svc:
                continue
            self.db.record_event(
                "warn",
                "guardian",
                "security_docker_anomaly",
                f"Container baru tidak terdaftar di katalog muncul: '{cname}'",
                details={"container": cname},
                actor="guardian",
            )
            if self.notifier is not None:
                await self.notifier.send_alert(
                    title=f"Container Baru Terdeteksi: {cname}",
                    message=f"Container `{cname}` berjalan tetapi belum terdaftar di `aaron_services`. Pastikan deployment ini sah.",
                    level="warn",
                    dedup_key=f"docker_new:{cname}",
                    cooldown_sec=600,
                )

    # ------------------------------------------------------------------
    # Panic Button Lockdown (1-Click Public Shutdown)
    # ------------------------------------------------------------------
    async def activate_lockdown(self, actor: str = "admin") -> Dict[str, Any]:
        revoked_after = revoke_all_sessions()
        cf_result: Dict[str, Any] = {"stopped": False, "detail": "docker_unavailable"}
        if self.docker is not None:
            try:
                res = await self.docker.container_action("cloudflared", "stop")
                cf_result = {"stopped": True, "detail": res}
            except Exception as exc:
                cf_result = {"stopped": False, "detail": str(exc)}

        now_iso = datetime.now(timezone.utc).isoformat()
        state = self._read_state()
        state.update({"lockdown_active": True, "lockdown_at": now_iso, "lockdown_by": actor})
        self._write_state(state)

        self.db.record_event(
            "error",
            "guardian",
            "security_lockdown_activated",
            f"PANIC LOCKDOWN diaktifkan oleh {actor} — semua sesi dicabut & cloudflared dihentikan ({cf_result['stopped']})",
            details={"revoke_after": revoked_after, "cloudflared": cf_result},
            actor=actor,
        )
        if self.realtime_hub is not None:
            await self.realtime_hub.publish("alert", {
                "title": "PANIC LOCKDOWN AKTIF",
                "message": f"Diaktifkan oleh {actor}. Akses publik cloudflared dihentikan & seluruh sesi dicabut.",
                "level": "error",
            })
        if self.notifier is not None:
            await self.notifier.send_alert(
                title="PANIC LOCKDOWN DIAKTIFKAN",
                message=f"Aktor: `{actor}`\nAkses publik (`cloudflared`): `{'STOPPED' if cf_result['stopped'] else cf_result['detail']}`\nSeluruh sesi aktif telah dicabut.",
                level="error",
                force=True,
            )
        return {"ok": True, "lockdown_active": True, "revoke_after": revoked_after, "cloudflared": cf_result}

    async def release_lockdown(self, actor: str = "admin") -> Dict[str, Any]:
        cf_result: Dict[str, Any] = {"started": False, "detail": "docker_unavailable"}
        if self.docker is not None:
            try:
                res = await self.docker.container_action("cloudflared", "start")
                cf_result = {"started": True, "detail": res}
            except Exception as exc:
                cf_result = {"started": False, "detail": str(exc)}

        state = self._read_state()
        state.update({"lockdown_active": False, "lockdown_at": None, "lockdown_by": None})
        self._write_state(state)

        self.db.record_event(
            "action",
            "guardian",
            "security_lockdown_released",
            f"Lockdown dibuka kembali oleh {actor} — cloudflared started ({cf_result['started']})",
            details={"cloudflared": cf_result},
            actor=actor,
        )
        if self.notifier is not None:
            await self.notifier.send_alert(
                title="Lockdown Dibuka Kembali",
                message=f"Aktor: `{actor}`\nTunnel publik (`cloudflared`): `{'STARTED' if cf_result['started'] else cf_result['detail']}`",
                level="info",
                force=True,
            )
        return {"ok": True, "lockdown_active": False, "cloudflared": cf_result}

    # ------------------------------------------------------------------
    # Daily Security Digest
    # ------------------------------------------------------------------
    async def send_daily_digest(self) -> Dict[str, Any]:
        audit = self.run_audit()
        events = self.db.get_events(limit=200)
        failed_logins = sum(1 for e in events if e.get("event_type") == "login_failed")
        probes = sum(1 for e in events if e.get("event_type") == "security_probe")
        anomalies = sum(1 for e in events if e.get("event_type") == "security_docker_anomaly")
        msg = (
            f"Skor Keamanan: **{audit['score']}/100 ({audit['grade']})**\n"
            f"Lockdown: `{'AKTIF' if audit['lockdown_active'] else 'NORMAL'}`\n"
            f"IP Diblokir: `{audit['banned_count']}`\n"
            f"Login Gagal: `{failed_logins}` | Scanner Probe: `{probes}` | Docker Anomali: `{anomalies}`\n"
            f"Temuan Audit: `{len(audit['findings'])}`"
        )
        state = self._read_state()
        state["last_digest_ts"] = time.time()
        self._write_state(state)
        if self.notifier is not None:
            return await self.notifier.send_alert(
                title="Daily Security Digest — Aaron Guardian",
                message=msg,
                level="info" if audit["score"] >= 75 else "warn",
                dedup_key="daily_security_digest",
                cooldown_sec=3600,
            )
        return {"sent": False, "summary": msg}
