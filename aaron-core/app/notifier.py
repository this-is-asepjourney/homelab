import logging
import time
from typing import Any, Dict, Optional

import httpx

from .config import settings
from .realtime import realtime_hub

logger = logging.getLogger("aaron.notifier")


class AaronNotifier:
    """Discord & Telegram Alert Dispatcher powered by storage/config/notification_settings.json."""

    def __init__(self, db_manager) -> None:
        self.db = db_manager
        self._cooldowns: Dict[str, float] = {}

    def get_config(self) -> Dict[str, Any]:
        return settings.read_storage_json(
            "config/notification_settings.json",
            {
                "enabled": True,
                "discord_webhook_url": "",
                "telegram_bot_token": "",
                "telegram_chat_id": "",
                "cpu_threshold": 85.0,
                "memory_threshold": 90.0,
                "disk_threshold": 90.0,
                "notify_server_offline": True,
                "notify_deployments": True,
            },
        )

    def update_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        merged = {**self.get_config(), **payload}
        settings.write_storage_json("config/notification_settings.json", merged)
        self.db.record_event("action", "notifier", "config_updated", "Pengaturan notifikasi Discord/Telegram diperbarui")
        return merged

    def _is_placeholder(self, value: str) -> bool:
        v = (value or "").strip()
        if not v:
            return True
        return any(tok in v for tok in ("/mock/", "123456:ABC-DEF", "-10012345678"))

    async def send_alert(
        self,
        title: str,
        message: str,
        level: str = "warn",
        dedup_key: Optional[str] = None,
        cooldown_sec: int = 180,
        force: bool = False,
    ) -> Dict[str, Any]:
        cfg = self.get_config()
        now = time.time()

        if not force and dedup_key:
            last = self._cooldowns.get(dedup_key, 0.0)
            if now - last < cooldown_sec:
                return {"sent": False, "skipped": "cooldown"}
            self._cooldowns[dedup_key] = now

        # Always record in Aaron events & push over SSE
        self.db.record_event(level, "notifier", "alert", f"{title}: {message}")
        await realtime_hub.publish("alert", {"title": title, "message": message, "level": level})

        if not cfg.get("enabled", True) and not force:
            return {"sent": False, "skipped": "disabled"}

        results: Dict[str, Any] = {"discord": "skipped", "telegram": "skipped"}
        emoji = "🚨" if level == "error" else "⚠️" if level == "warn" else "✅"
        formatted = f"{emoji} **[Aaron Core] {title}**\n{message}"

        async with httpx.AsyncClient(timeout=5.0) as client:
            discord_url = str(cfg.get("discord_webhook_url") or "").strip()
            if not self._is_placeholder(discord_url):
                try:
                    resp = await client.post(discord_url, json={"content": formatted})
                    results["discord"] = f"ok ({resp.status_code})" if resp.status_code < 300 else f"http_{resp.status_code}"
                except Exception as exc:
                    results["discord"] = f"error: {exc}"
            else:
                results["discord"] = "placeholder_or_empty"

            tg_token = str(cfg.get("telegram_bot_token") or "").strip()
            tg_chat = str(cfg.get("telegram_chat_id") or "").strip()
            if not self._is_placeholder(tg_token) and not self._is_placeholder(tg_chat):
                try:
                    tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                    resp = await client.post(
                        tg_url,
                        json={"chat_id": tg_chat, "text": f"{emoji} [Aaron Core] {title}\n{message}"},
                    )
                    results["telegram"] = f"ok ({resp.status_code})" if resp.status_code < 300 else f"http_{resp.status_code}"
                except Exception as exc:
                    results["telegram"] = f"error: {exc}"
            else:
                results["telegram"] = "placeholder_or_empty"

        return {"sent": True, "channels": results}
