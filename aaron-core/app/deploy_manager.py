import asyncio
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import settings

logger = logging.getLogger("aaron.deploy")

SAFE_TARGET_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
HISTORY_FILE = "config/deploy_history.json"


class AaronDeployManager:
    """Aaron Deploy Hub v4.0 — Safe-Deploy wrapper with Pre-Flight RAM Guard, SSE Log Streaming & Audit History."""

    def __init__(self, db_manager, efficiency_engine, realtime_hub=None, notifier=None) -> None:
        self.db = db_manager
        self.efficiency = efficiency_engine
        self.realtime_hub = realtime_hub
        self.notifier = notifier
        self._lock = asyncio.Lock()
        self._active_job: Optional[Dict[str, Any]] = None
        self._logs: Dict[str, List[str]] = {}

    def _read_history(self) -> List[Dict[str, Any]]:
        data = settings.read_storage_json(HISTORY_FILE, [])
        if isinstance(data, list):
            return data
        return []

    def _save_history_entry(self, entry: Dict[str, Any]) -> None:
        hist = self._read_history()
        hist = [h for h in hist if h.get("job_id") != entry.get("job_id")]
        hist.insert(0, entry)
        settings.write_storage_json(HISTORY_FILE, hist[:30])

    def _append_log(self, job_id: str, line: str) -> None:
        lines = self._logs.setdefault(job_id, [])
        if len(lines) < 500:
            lines.append(line)
        if self.realtime_hub is not None and getattr(self.realtime_hub, "client_count", 0) > 0:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.realtime_hub.publish("deploy_log", {"job_id": job_id, "line": line}))
            except Exception:
                pass

    def _resolve_target_dir(self, target: str) -> Path:
        root = settings.homelab_root
        if target in ("homelab", "aaron-core"):
            return root
        sub = root / target
        if sub.exists():
            return sub
        return root

    def list_targets(self) -> List[Dict[str, Any]]:
        targets: List[Dict[str, Any]] = [
            {
                "id": "aaron-core",
                "label": "Aaron Core v4.0 (Control Plane)",
                "project_dir": str(settings.homelab_root),
                "default_service": "aaron-core",
            },
            {
                "id": "homelab",
                "label": "Homelab Full Stack",
                "project_dir": str(settings.homelab_root),
                "default_service": "",
            },
            {
                "id": "perbaikan-iot",
                "label": "Perbaikan IoT (Frontend)",
                "project_dir": str(settings.homelab_root / "perbaikan-iot"),
                "default_service": "perbaikan-iot",
            },
        ]
        try:
            proj_rows = self.db.query_all(
                "SELECT slug, name FROM aaron_projects ORDER BY slug ASC",
                "SELECT slug, name FROM aaron_projects ORDER BY slug ASC",
            )
            seen = {t["id"] for t in targets}
            for row in proj_rows:
                slug = str(row.get("slug") or "").strip()
                if slug and slug not in seen:
                    seen.add(slug)
                    targets.append(
                        {
                            "id": slug,
                            "label": str(row.get("name") or slug),
                            "project_dir": str(settings.homelab_root / slug),
                            "default_service": slug,
                        }
                    )
        except Exception:
            pass
        return targets

    def get_status(self) -> Dict[str, Any]:
        script_path = settings.deploy_script_path
        readiness: Dict[str, Any] = {}
        try:
            readiness = self.efficiency.deploy_readiness()
        except Exception as exc:
            readiness = {"ok": False, "verdict": "unknown", "error": str(exc)}
        return {
            "deploy_script_exists": script_path.exists(),
            "deploy_script_path": str(script_path),
            "active_job": self._active_job,
            "readiness": readiness,
            "targets": self.list_targets(),
            "history": self._read_history()[:20],
        }

    def get_job_logs(self, job_id: str) -> Dict[str, Any]:
        jid = str(job_id or "").strip()
        job = None
        if self._active_job and self._active_job.get("job_id") == jid:
            job = self._active_job
        else:
            for item in self._read_history():
                if item.get("job_id") == jid:
                    job = item
                    break
        if job is None:
            raise KeyError(f"Deploy job '{jid}' tidak ditemukan.")
        return {
            "job": job,
            "logs": list(self._logs.get(jid, job.get("log_tail", []))),
        }

    async def trigger_deploy(
        self,
        target: str,
        service: str = "",
        actor: str = "system",
        dry_run: bool = False,
        force: bool = False,
    ) -> Dict[str, Any]:
        tgt = (target or "").strip()
        svc = (service or "").strip()
        if not SAFE_TARGET_RE.match(tgt):
            raise ValueError("Nama target deploy tidak valid.")
        if svc and not SAFE_TARGET_RE.match(svc):
            raise ValueError("Nama service deploy tidak valid.")

        readiness = self.efficiency.deploy_readiness()
        if readiness.get("verdict") == "blocked" and not force and not dry_run:
            raise RuntimeError("Server RAM terlalu padat untuk deploy. Aktifkan ECO/Deploy Guard atau gunakan force.")

        project_dir = self._resolve_target_dir(tgt)
        script_path = settings.deploy_script_path
        effective_svc = svc or ("" if tgt == "homelab" else tgt)
        cmd = [str(script_path), str(project_dir)]
        if effective_svc:
            cmd.append(effective_svc)

        job_id = uuid.uuid4().hex[:10]
        now_iso = datetime.now(timezone.utc).isoformat()
        job: Dict[str, Any] = {
            "job_id": job_id,
            "target": tgt,
            "service": effective_svc,
            "command": " ".join(cmd),
            "actor": actor,
            "dry_run": bool(dry_run),
            "status": "dry_run" if dry_run else "running",
            "started_at": now_iso,
            "finished_at": now_iso if dry_run else None,
            "exit_code": 0 if dry_run else None,
            "readiness_verdict": readiness.get("verdict", "unknown"),
        }

        if dry_run:
            self._logs[job_id] = [
                f"[DRY-RUN] Target: {tgt} (service={effective_svc or 'ALL'})",
                f"[DRY-RUN] Command: {' '.join(cmd)}",
                f"[DRY-RUN] Script exists: {script_path.exists()}",
                f"[DRY-RUN] RAM Readiness verdict: {readiness.get('verdict', 'unknown')}",
            ]
            job["log_tail"] = list(self._logs[job_id])
            self._save_history_entry(job)
            self.db.record_event("action", "deploy-hub", "deploy_dry_run", f"Dry-run deploy '{tgt}' oleh {actor}", actor=actor)
            return job

        if self._lock.locked():
            raise RuntimeError("Deploy lain sedang berjalan. Tunggu hingga selesai.")
        if not script_path.exists():
            raise RuntimeError(f"Script deploy tidak ditemukan: {script_path}")

        await self._lock.acquire()
        self._active_job = job
        self._logs[job_id] = [f"[START] Memulai safe-deploy '{tgt}' oleh {actor}"]
        self._save_history_entry(job)
        self.db.record_event("action", "deploy-hub", "deploy_started", f"Deploy '{tgt}' dimulai oleh {actor}", actor=actor)

        asyncio.create_task(self._run_deploy_subprocess(job, cmd, actor))
        return job

    async def _run_deploy_subprocess(self, job: Dict[str, Any], cmd: List[str], actor: str) -> None:
        job_id = job["job_id"]
        guard_enabled = False
        try:
            try:
                await self.efficiency.run_action("deploy_guard_on", actor=actor)
                guard_enabled = True
                self._append_log(job_id, "[GUARD] Deploy Guard aktif (mode ECO sementara).")
            except Exception as exc:
                self._append_log(job_id, f"[GUARD] Peringatan deploy guard: {exc}")

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                self._append_log(job_id, line)
            rc = await proc.wait()
            job["exit_code"] = rc
            job["status"] = "success" if rc == 0 else "failed"
            self._append_log(job_id, f"[DONE] Exit code: {rc} ({job['status'].upper()})")
        except Exception as exc:
            job["exit_code"] = -1
            job["status"] = "failed"
            self._append_log(job_id, f"[ERROR] {exc}")
        finally:
            job["finished_at"] = datetime.now(timezone.utc).isoformat()
            job["log_tail"] = list(self._logs.get(job_id, []))[-80:]
            self._save_history_entry(job)
            self._active_job = None
            if guard_enabled:
                try:
                    await self.efficiency.run_action("deploy_guard_off", actor=actor)
                except Exception:
                    pass
            if self._lock.locked():
                self._lock.release()
            if self.notifier is not None:
                try:
                    await self.notifier.send_alert(
                        title=f"Deploy {job['target']}: {job['status'].upper()}",
                        message=f"Job `{job_id}` oleh {actor} selesai dengan status `{job['status']}` (exit={job['exit_code']}).",
                        level="info" if job["status"] == "success" else "warn",
                        dedup_key=f"deploy:{job_id}",
                        cooldown_sec=30,
                    )
                except Exception:
                    pass
