import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional

import httpx

from .realtime import realtime_hub

logger = logging.getLogger("aaron.rules")

_WIB_TZ = timezone(timedelta(hours=7))


def _extract_field(payload: Any, field_path: str) -> Any:
    if not isinstance(payload, dict) or not field_path:
        return None
    cur: Any = payload
    for part in field_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _compare(actual: Any, op: str, threshold_str: str) -> bool:
    if actual is None:
        return False
    if op == "contains":
        return threshold_str.lower() in str(actual).lower()
    if op in (">", ">=", "<", "<="):
        try:
            a_num = float(actual)
            t_num = float(threshold_str)
            if op == ">":
                return a_num > t_num
            if op == ">=":
                return a_num >= t_num
            if op == "<":
                return a_num < t_num
            if op == "<=":
                return a_num <= t_num
        except (ValueError, TypeError):
            return False
    if op == "==":
        return str(actual).strip().lower() == threshold_str.strip().lower()
    if op == "!=":
        return str(actual).strip().lower() != threshold_str.strip().lower()
    return False


def is_in_quiet_hours(quiet_hours: str, now_dt: Optional[datetime] = None) -> bool:
    """Check if current WIB time falls inside 'HH:MM-HH:MM' quiet window (supports overnight e.g. 23:00-06:00)."""
    spec = (quiet_hours or "").strip()
    if not spec or "-" not in spec:
        return False
    try:
        start_s, end_s = spec.split("-", 1)
        sh, sm = [int(x) for x in start_s.strip().split(":", 1)]
        eh, em = [int(x) for x in end_s.strip().split(":", 1)]
        now = now_dt or datetime.now(_WIB_TZ)
        cur_m = now.hour * 60 + now.minute
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m == end_m:
            return False
        if start_m < end_m:
            return start_m <= cur_m < end_m
        return cur_m >= start_m or cur_m < end_m
    except Exception:
        return False


class AaronRuleEngine:
    """Aaron Brain v3.0 — Multi-source Rule Engine (MQTT, Prometheus Metrics, Self-Healing Restart & Webhooks)."""

    def __init__(self, db_manager, notifier) -> None:
        self.db = db_manager
        self.notifier = notifier
        self._last_fired: Dict[int, float] = {}
        self._restart_history: Dict[str, Deque[float]] = {}
        self._global_restart_history: Deque[float] = deque()
        self._mqtt_publisher = None
        self._docker_manager = None
        self._incident_engine = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def bind(
        self,
        mqtt_publisher,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        docker_manager=None,
        incident_engine=None,
    ) -> None:
        self._mqtt_publisher = mqtt_publisher
        self._loop = loop
        if docker_manager is not None:
            self._docker_manager = docker_manager
        if incident_engine is not None:
            self._incident_engine = incident_engine

    def list_rules(self) -> List[Dict[str, Any]]:
        return self.db.query_all(
            "SELECT * FROM aaron_rules ORDER BY id ASC",
            "SELECT * FROM aaron_rules ORDER BY id ASC",
        )

    def create_rule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        name = str(payload["name"]).strip()
        trigger_type = str(payload.get("trigger_type", "mqtt")).strip().lower()
        if trigger_type not in ("mqtt", "metric", "service"):
            trigger_type = "mqtt"
        source_group = str(payload.get("source_group", "all")).strip()
        topic_contains = str(payload.get("topic_contains", "")).strip()
        field_name = str(payload["field_name"]).strip()
        operator = str(payload.get("operator", ">")).strip()
        threshold = str(payload.get("threshold", "")).strip()
        action_notify = bool(payload.get("action_notify", True))
        action_mqtt_topic = str(payload.get("action_mqtt_topic", "")).strip()
        action_mqtt_payload = str(payload.get("action_mqtt_payload", "")).strip()
        action_webhook_url = str(payload.get("action_webhook_url", "")).strip()
        action_restart_container = str(payload.get("action_restart_container", "")).strip()
        if action_restart_container == "aaron-core":
            raise ValueError("Self-healing restart tidak diizinkan untuk container 'aaron-core'.")
        quiet_hours = str(payload.get("quiet_hours", "")).strip()
        cooldown_sec = max(5, int(payload.get("cooldown_sec", 300)))
        is_enabled = bool(payload.get("is_enabled", True))

        is_sq = self.db.backend == "sqlite"
        self.db.execute(
            """
            INSERT INTO aaron_rules
            (name, trigger_type, source_group, topic_contains, field_name, operator, threshold,
             action_notify, action_mqtt_topic, action_mqtt_payload, action_webhook_url, action_restart_container,
             quiet_hours, cooldown_sec, is_enabled)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (name) DO UPDATE SET
                trigger_type = EXCLUDED.trigger_type,
                source_group = EXCLUDED.source_group,
                topic_contains = EXCLUDED.topic_contains,
                field_name = EXCLUDED.field_name,
                operator = EXCLUDED.operator,
                threshold = EXCLUDED.threshold,
                action_notify = EXCLUDED.action_notify,
                action_mqtt_topic = EXCLUDED.action_mqtt_topic,
                action_mqtt_payload = EXCLUDED.action_mqtt_payload,
                action_webhook_url = EXCLUDED.action_webhook_url,
                action_restart_container = EXCLUDED.action_restart_container,
                quiet_hours = EXCLUDED.quiet_hours,
                cooldown_sec = EXCLUDED.cooldown_sec,
                is_enabled = EXCLUDED.is_enabled
            """,
            """
            INSERT INTO aaron_rules
            (name, trigger_type, source_group, topic_contains, field_name, operator, threshold,
             action_notify, action_mqtt_topic, action_mqtt_payload, action_webhook_url, action_restart_container,
             quiet_hours, cooldown_sec, is_enabled)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (name) DO UPDATE SET
                trigger_type = excluded.trigger_type,
                source_group = excluded.source_group,
                topic_contains = excluded.topic_contains,
                field_name = excluded.field_name,
                operator = excluded.operator,
                threshold = excluded.threshold,
                action_notify = excluded.action_notify,
                action_mqtt_topic = excluded.action_mqtt_topic,
                action_mqtt_payload = excluded.action_mqtt_payload,
                action_webhook_url = excluded.action_webhook_url,
                action_restart_container = excluded.action_restart_container,
                quiet_hours = excluded.quiet_hours,
                cooldown_sec = excluded.cooldown_sec,
                is_enabled = excluded.is_enabled
            """,
            (
                name, trigger_type, source_group, topic_contains, field_name, operator, threshold,
                int(action_notify) if is_sq else action_notify,
                action_mqtt_topic, action_mqtt_payload, action_webhook_url, action_restart_container,
                quiet_hours, cooldown_sec,
                int(is_enabled) if is_sq else is_enabled,
            ),
        )
        self.db.record_event(
            "action",
            "rule-engine",
            "rule_saved",
            f"Rule [{trigger_type}] '{name}' disimpan ({field_name} {operator} {threshold})",
        )
        rows = self.db.query_all(
            "SELECT * FROM aaron_rules WHERE name = %s",
            "SELECT * FROM aaron_rules WHERE name = ?",
            (name,),
        )
        return rows[0] if rows else {"name": name}

    def toggle_rule(self, rule_id: int) -> Dict[str, Any]:
        rows = self.db.query_all(
            "SELECT * FROM aaron_rules WHERE id = %s",
            "SELECT * FROM aaron_rules WHERE id = ?",
            (rule_id,),
        )
        if not rows:
            raise ValueError("Rule tidak ditemukan")
        new_val = not bool(rows[0].get("is_enabled", True))
        is_sq = self.db.backend == "sqlite"
        self.db.execute(
            "UPDATE aaron_rules SET is_enabled = %s WHERE id = %s",
            "UPDATE aaron_rules SET is_enabled = ? WHERE id = ?",
            (int(new_val) if is_sq else new_val, rule_id),
        )
        rows[0]["is_enabled"] = new_val
        return rows[0]

    def delete_rule(self, rule_id: int) -> bool:
        self.db.execute(
            "DELETE FROM aaron_rules WHERE id = %s",
            "DELETE FROM aaron_rules WHERE id = ?",
            (rule_id,),
        )
        return True

    def _can_self_heal(self, container: str, min_cooldown_sec: float = 0.0) -> bool:
        """Anti-loop guard + global circuit breaker: max 2/hr per container, max 4/hr globally, never aaron-core."""
        if not container or container == "aaron-core":
            return False
        now = time.time()
        # Global circuit breaker (max 4 automated restarts/hour across entire server)
        while self._global_restart_history and now - self._global_restart_history[0] > 3600.0:
            self._global_restart_history.popleft()
        if len(self._global_restart_history) >= 4:
            return False

        q = self._restart_history.setdefault(container, deque())
        while q and now - q[0] > 3600.0:
            q.popleft()
        if len(q) >= 2:
            return False
        if min_cooldown_sec > 0 and q and (now - q[-1]) < min_cooldown_sec:
            return False
        q.append(now)
        self._global_restart_history.append(now)
        return True

    def self_heal_status(self) -> Dict[str, Any]:
        now = time.time()
        while self._global_restart_history and now - self._global_restart_history[0] > 3600.0:
            self._global_restart_history.popleft()
        return {
            "global_restarts_last_hour": len(self._global_restart_history),
            "global_limit_per_hour": 4,
            "circuit_open": len(self._global_restart_history) >= 4,
        }

    async def _run_async_actions(self, rule: Dict[str, Any], title: str, msg: str, context: Dict[str, Any]) -> None:
        cd = int(rule.get("cooldown_sec") or 300)
        rid = int(rule["id"])

        # 1. Self-Healing Container Restart
        target_cid = str(rule.get("action_restart_container") or "").strip()
        if target_cid and self._docker_manager is not None:
            if self._can_self_heal(target_cid):
                try:
                    await self._docker_manager.container_action(target_cid, "restart")
                    self.db.record_event(
                        "action",
                        "self-healing",
                        "container_restarted",
                        f"Self-Healing: Container '{target_cid}' di-restart otomatis oleh rule '{rule['name']}'",
                        details=context,
                    )
                    msg += f" | Self-Healing: container `{target_cid}` di-restart."
                except Exception as exc:
                    logger.warning("Self-healing restart failed for %s: %s", target_cid, exc)
            else:
                msg += f" | Self-Healing ditahan (maks 2x/jam untuk `{target_cid}`)."

        # 2. HTTP Webhook Dispatch (Node-RED, Coolify, n8n, custom)
        webhook_url = str(rule.get("action_webhook_url") or "").strip()
        if webhook_url.startswith(("http://", "https://")):
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post(
                        webhook_url,
                        json={
                            "source": "aaron-brain-v3",
                            "rule_id": rid,
                            "rule_name": rule["name"],
                            "message": msg,
                            "context": context,
                            "ts": datetime.now(timezone.utc).isoformat(),
                        },
                    )
            except Exception as exc:
                logger.warning("Rule webhook failed (%s): %s", webhook_url, exc)

        # 3. Discord/Telegram Alert (respecting quiet_hours)
        if bool(rule.get("action_notify", True)):
            qh = str(rule.get("quiet_hours") or "").strip()
            if qh and is_in_quiet_hours(qh):
                logger.info("Notification suppressed for rule '%s' due to quiet_hours (%s)", rule["name"], qh)
                return
            await self.notifier.send_alert(
                title=title,
                message=msg,
                level="warn",
                dedup_key=f"rule:{rid}",
                cooldown_sec=cd,
            )

    def _fire_rule(self, rule: Dict[str, Any], title: str, msg: str, context: Dict[str, Any]) -> Dict[str, Any]:
        rid = int(rule["id"])
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            self.db.execute(
                "UPDATE aaron_rules SET trigger_count = trigger_count + 1, last_triggered_at = NOW() WHERE id = %s",
                "UPDATE aaron_rules SET trigger_count = trigger_count + 1, last_triggered_at = ? WHERE id = ?",
                (rid,) if self.db.backend == "postgresql" else (now_iso, rid),
            )
        except Exception:
            pass

        self.db.record_event("warn", "rule-engine", "rule_triggered", msg, {"rule_id": rid, **context})
        realtime_hub.publish_threadsafe("rule_triggered", {"rule_id": rid, "name": rule["name"], "message": msg, **context})

        if self._incident_engine is not None:
            try:
                tgt = str(context.get("device_serial") or context.get("topic") or rule.get("source_group") or "")
                self._incident_engine.open_or_bump_incident(
                    fingerprint=f"rule:{rid}:{tgt}" if tgt else f"rule:{rid}",
                    source="rule_engine",
                    severity="warn",
                    title=str(rule.get("name") or title),
                    message=msg,
                    target=tgt,
                )
            except Exception as exc:
                logger.debug("Rule incident creation skipped: %s", exc)

        # Optional MQTT automation action
        act_topic = str(rule.get("action_mqtt_topic") or "").strip()
        if act_topic and self._mqtt_publisher is not None:
            act_payload = str(rule.get("action_mqtt_payload") or json.dumps({"rule": rule["name"], **context}))
            try:
                self._mqtt_publisher(act_topic, act_payload)
            except Exception as exc:
                logger.warning("Rule MQTT action failed: %s", exc)

        # Async actions (Self-Healing, Webhook, Discord/Telegram)
        if self._loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._run_async_actions(rule, title, msg, context), self._loop)
            except Exception:
                pass

        return {"rule_id": rid, "name": rule["name"], "message": msg}

    def evaluate_mqtt(self, entry: Dict[str, Any]) -> List[Dict[str, Any]]:
        payload = entry.get("payload_json")
        if not isinstance(payload, dict):
            return []

        triggered: List[Dict[str, Any]] = []
        try:
            rules = self.list_rules()
        except Exception:
            return []

        now = time.time()
        group = str(entry.get("source_group", "general")).lower()
        topic = str(entry.get("topic", ""))
        device = str(entry.get("device_id", "-"))

        for rule in rules:
            if not bool(rule.get("is_enabled", True)):
                continue
            if str(rule.get("trigger_type") or "mqtt").lower() != "mqtt":
                continue
            rg = str(rule.get("source_group", "all")).lower()
            if rg != "all" and rg != group:
                continue
            tc = str(rule.get("topic_contains") or "").strip().lower()
            if tc and tc not in topic.lower():
                continue

            val = _extract_field(payload, str(rule.get("field_name") or ""))
            if not _compare(val, str(rule.get("operator") or "=="), str(rule.get("threshold") or "")):
                continue

            rid = int(rule["id"])
            cd = int(rule.get("cooldown_sec") or 300)
            if now - self._last_fired.get(rid, 0.0) < cd:
                continue
            self._last_fired[rid] = now

            msg = f"Rule '{rule['name']}' aktif! Device={device}, Topic={topic}, {rule['field_name']}={val} ({rule['operator']} {rule['threshold']})"
            triggered.append(
                self._fire_rule(rule, f"IoT Rule: {rule['name']}", msg, {"device": device, "topic": topic, "value": val})
            )

        return triggered

    async def evaluate_metrics(self, flat_metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Evaluate 'metric' rules AND built-in notification_settings thresholds (CPU/RAM/Disk)."""
        if not flat_metrics:
            return []

        triggered: List[Dict[str, Any]] = []
        now = time.time()

        # 1. Built-in Host Resource Thresholds from notification_settings.json
        try:
            ncfg = self.notifier.get_config()
            checks = [
                ("cpu_pct", float(ncfg.get("cpu_threshold", 85.0)), "CPU Host Tinggi", "host_cpu"),
                ("memory_pct", float(ncfg.get("memory_threshold", 90.0)), "RAM Host Tinggi", "host_mem"),
                ("disk_pct", float(ncfg.get("disk_threshold", 90.0)), "Disk Host Hampir Penuh", "host_disk"),
            ]
            for key, thresh, title, dedup in checks:
                val = flat_metrics.get(key)
                if val is not None and float(val) >= thresh:
                    await self.notifier.send_alert(
                        title=title,
                        message=f"Metrik `{key}` mencapai **{val}%** (ambang batas: {thresh}%).",
                        level="warn",
                        dedup_key=f"threshold:{dedup}",
                        cooldown_sec=600,
                    )
        except Exception as exc:
            logger.debug("Built-in threshold eval skipped: %s", exc)

        # 2. Custom metric rules in aaron_rules
        try:
            rules = self.list_rules()
        except Exception:
            return triggered

        for rule in rules:
            if not bool(rule.get("is_enabled", True)):
                continue
            if str(rule.get("trigger_type") or "mqtt").lower() != "metric":
                continue
            field = str(rule.get("field_name") or "").strip()
            val = _extract_field(flat_metrics, field)
            if not _compare(val, str(rule.get("operator") or ">"), str(rule.get("threshold") or "")):
                continue

            rid = int(rule["id"])
            cd = int(rule.get("cooldown_sec") or 300)
            if now - self._last_fired.get(rid, 0.0) < cd:
                continue
            self._last_fired[rid] = now

            msg = f"Metric Rule '{rule['name']}' aktif! {field}={val} ({rule['operator']} {rule['threshold']})"
            res = self._fire_rule(rule, f"Metric Alert: {rule['name']}", msg, {"metric": field, "value": val})
            # If evaluate_metrics is called directly without _loop bound (e.g. unit tests), run async actions directly
            if self._loop is None:
                await self._run_async_actions(rule, f"Metric Alert: {rule['name']}", msg, {"metric": field, "value": val})
            triggered.append(res)

        return triggered
