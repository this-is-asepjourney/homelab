import asyncio
import logging
from typing import Any, Dict, List

import httpx

from .config import settings

logger = logging.getLogger("aaron.chatops")

SUPPORTED_COMMANDS = [
    "/help",
    "/status",
    "/incidents",
    "/ack <id>",
    "/resolve <id> [note]",
    "/eco",
    "/balanced",
    "/turbo",
    "/auto",
    "/restart <container>",
    "/twins",
    "/plan",
    "/deploy <target> [dry]",
]


class AaronTelegramChatOps:
    """Two-Way Telegram ChatOps Controller (Owner-gated long polling + API command console)."""

    def __init__(
        self,
        db_manager,
        notifier,
        efficiency_engine,
        telemetry_manager,
        docker_manager,
        incident_engine,
        deploy_manager,
        device_twin_manager,
        perbaikan_bridge=None,
    ) -> None:
        self.db = db_manager
        self.notifier = notifier
        self.efficiency = efficiency_engine
        self.telemetry = telemetry_manager
        self.docker = docker_manager
        self.incidents = incident_engine
        self.deploy = deploy_manager
        self.twins = device_twin_manager
        self.perbaikan = perbaikan_bridge
        self._polling_active = False
        self._last_update_id = 0

    def _allowed_chats(self) -> List[str]:
        cfg = self.notifier.get_config() if self.notifier else {}
        allowed: List[str] = []
        primary = str(cfg.get("telegram_chat_id") or "").strip()
        if primary:
            allowed.append(primary)
        extra = str(cfg.get("telegram_allowed_chat_ids") or "").strip()
        if extra:
            for item in extra.split(","):
                c = item.strip()
                if c and c not in allowed:
                    allowed.append(c)
        return allowed

    def _is_token_configured(self) -> bool:
        cfg = self.notifier.get_config() if self.notifier else {}
        tok = str(cfg.get("telegram_bot_token") or "").strip()
        if not tok:
            return False
        if self.notifier and hasattr(self.notifier, "_is_placeholder"):
            return not self.notifier._is_placeholder(tok)
        return True

    def is_authorized_chat(self, chat_id: str) -> bool:
        cid = str(chat_id or "").strip()
        if not cid:
            return False
        return cid in self._allowed_chats()

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": bool(settings.telegram_bot_enabled),
            "polling_active": self._polling_active,
            "token_configured": self._is_token_configured(),
            "allowed_chat_ids": self._allowed_chats(),
            "supported_commands": SUPPORTED_COMMANDS,
        }

    async def handle_command(
        self,
        raw_text: str,
        chat_id: str = "",
        actor: str = "telegram",
        bypass_chat_check: bool = False,
    ) -> Dict[str, Any]:
        if not bypass_chat_check and not self.is_authorized_chat(chat_id):
            return {
                "ok": False,
                "authorized": False,
                "command": "",
                "reply": "Akses ditolak: Chat ID tidak terdaftar sebagai Owner Aaron Core.",
            }

        parts = (raw_text or "").strip().split()
        if not parts:
            return {"ok": False, "authorized": True, "command": "", "reply": "Perintah kosong. Ketik /help."}

        cmd = parts[0].lower().split("@", 1)[0]
        args = parts[1:]
        reply = ""
        ok = True

        try:
            if cmd == "/help":
                reply = "Aaron Core v4.0 ChatOps Commands:\n" + "\n".join(f"• {c}" for c in SUPPORTED_COMMANDS)

            elif cmd == "/status":
                mode_info = self.efficiency.resolve_effective_mode()
                inc_stats = self.incidents.summary_stats()
                tw_stats = self.twins.list_twins()["summary"]
                snap = self.telemetry._last_snapshot or {}
                host = snap.get("host") or {}
                power = snap.get("power") or {}
                ram_pct = host.get('memory_pct', host.get('ram_pct', 0))
                reply = (
                    f"AARON CORE v4.0 STATUS\n"
                    f"• Mode: {mode_info['effective_mode'].upper()}\n"
                    f"• CPU: {host.get('cpu_pct', 0)}% | RAM: {ram_pct}% | Disk: {host.get('disk_pct', 0)}%\n"
                    f"• Daya: {power.get('estimated_total_watts', 0)} W\n"
                    f"• Incidents: {inc_stats['active_total']} aktif ({inc_stats['critical_open']} critical)\n"
                    f"• IoT Twins: {tw_stats['online']} online / {tw_stats['stale']} stale / {tw_stats['offline']} offline"
                )

            elif cmd == "/incidents":
                active = self.incidents.list_incidents(status="active", limit=5)
                if not active:
                    reply = "Tidak ada incident aktif. Semua sistem sehat!"
                else:
                    lines = ["Active Incidents (Top 5):"]
                    for inc in active:
                        lines.append(f"#{inc['id']} [{inc['severity'].upper()}] {inc['title']} (x{inc['occurrence_count']})")
                    reply = "\n".join(lines)

            elif cmd == "/ack":
                if not args:
                    ok, reply = False, "Gunakan: /ack <incident_id>"
                else:
                    inc = self.incidents.acknowledge_incident(int(args[0]), actor=actor)
                    reply = f"Incident #{inc['id']} di-ack oleh {actor}."

            elif cmd == "/resolve":
                if not args:
                    ok, reply = False, "Gunakan: /resolve <incident_id> [catatan]"
                else:
                    note = " ".join(args[1:])
                    inc = self.incidents.resolve_incident(int(args[0]), actor=actor, note=note)
                    reply = f"Incident #{inc['id']} diselesaikan (MTTR {inc.get('mttr_sec', 0)}s)."

            elif cmd in ("/eco", "/balanced", "/turbo", "/auto"):
                target_mode = cmd.lstrip("/")
                self.efficiency.update_config({"mode": target_mode}, actor=actor)
                reply = f"Mode efisiensi Aaron Core diubah ke {target_mode.upper()}."

            elif cmd == "/restart":
                if not args:
                    ok, reply = False, "Gunakan: /restart <container_name>"
                else:
                    res = await self.docker.container_action(args[0], "restart")
                    reply = f"Restart container '{args[0]}': {res}"

            elif cmd == "/twins":
                tw = self.twins.list_twins()
                s = tw["summary"]
                reply = f"IoT Device Twins: total={s['total']} | online={s['online']} | stale={s['stale']} | offline={s['offline']}"

            elif cmd == "/plan":
                if self.perbaikan is not None and self.perbaikan.is_mounted():
                    reply = "Modul perbaikan-iot aktif di /perbaikan-iot. Buka menu Daily Plan di web untuk detail perangkat hari ini."
                else:
                    reply = "Modul perbaikan-iot belum ter-mount pada instance Aaron Core ini."

            elif cmd == "/deploy":
                if not args:
                    ok, reply = False, "Gunakan: /deploy <target> [dry]"
                else:
                    is_dry = len(args) >= 2 and args[1].lower() in ("dry", "dry-run", "dryrun")
                    job = await self.deploy.trigger_deploy(args[0], actor=actor, dry_run=is_dry)
                    reply = f"Deploy '{args[0]}' [{job['status'].upper()}] job_id={job['job_id']}"

            else:
                ok = False
                reply = f"Perintah tidak dikenal: {cmd}. Ketik /help."
        except Exception as exc:
            ok = False
            reply = f"Error menjalankan {cmd}: {exc}"

        try:
            self.db.record_event("action", "chatops", f"cmd_{cmd.lstrip('/')}", f"ChatOps {raw_text} (ok={ok})", actor=actor)
        except Exception:
            pass
        return {"ok": ok, "authorized": True, "command": cmd, "reply": reply}

    async def run_polling_loop(self) -> None:
        if not settings.telegram_bot_enabled:
            logger.info("Telegram ChatOps polling disabled (AARON_TELEGRAM_BOT_ENABLED=false).")
            return
        if not self._is_token_configured() or not self._allowed_chats():
            logger.info("Telegram ChatOps polling skipped (token/chat_id not configured).")
            return

        self._polling_active = True
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                while True:
                    try:
                        cfg = self.notifier.get_config()
                        tok = str(cfg.get("telegram_bot_token") or "").strip()
                        if not tok:
                            await asyncio.sleep(settings.telegram_poll_interval_sec)
                            continue
                        resp = await client.get(
                            f"https://api.telegram.org/bot{tok}/getUpdates",
                            params={"offset": self._last_update_id + 1, "timeout": 10},
                        )
                        if resp.status_code == 200:
                            updates = resp.json().get("result") or []
                            for upd in updates:
                                uid = int(upd.get("update_id") or 0)
                                if uid > self._last_update_id:
                                    self._last_update_id = uid
                                msg = upd.get("message") or {}
                                text = str(msg.get("text") or "").strip()
                                chat_id = str((msg.get("chat") or {}).get("id") or "")
                                if text.startswith("/") and chat_id:
                                    out = await self.handle_command(text, chat_id=chat_id, actor=f"tg:{chat_id}")
                                    await client.post(
                                        f"https://api.telegram.org/bot{tok}/sendMessage",
                                        json={"chat_id": chat_id, "text": out["reply"]},
                                    )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("Telegram polling tick warning: %s", exc)
                    await asyncio.sleep(settings.telegram_poll_interval_sec)
        finally:
            self._polling_active = False
