import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .realtime import realtime_hub

logger = logging.getLogger("aaron.rules")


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


class AaronRuleEngine:
    """Lightweight If-This-Then-That Rule Engine ('Aaron Brain') for IoT & Homelab events."""

    def __init__(self, db_manager, notifier) -> None:
        self.db = db_manager
        self.notifier = notifier
        self._last_fired: Dict[int, float] = {}
        self._mqtt_publisher = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def bind(self, mqtt_publisher, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self._mqtt_publisher = mqtt_publisher
        self._loop = loop

    def list_rules(self) -> List[Dict[str, Any]]:
        return self.db.query_all(
            "SELECT * FROM aaron_rules ORDER BY id ASC",
            "SELECT * FROM aaron_rules ORDER BY id ASC",
        )

    def create_rule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        name = str(payload["name"]).strip()
        source_group = str(payload.get("source_group", "all")).strip()
        topic_contains = str(payload.get("topic_contains", "")).strip()
        field_name = str(payload["field_name"]).strip()
        operator = str(payload.get("operator", ">")).strip()
        threshold = str(payload.get("threshold", "")).strip()
        action_notify = bool(payload.get("action_notify", True))
        action_mqtt_topic = str(payload.get("action_mqtt_topic", "")).strip()
        action_mqtt_payload = str(payload.get("action_mqtt_payload", "")).strip()
        cooldown_sec = max(5, int(payload.get("cooldown_sec", 300)))
        is_enabled = bool(payload.get("is_enabled", True))

        is_sq = self.db.backend == "sqlite"
        self.db.execute(
            """
            INSERT INTO aaron_rules
            (name, source_group, topic_contains, field_name, operator, threshold, action_notify, action_mqtt_topic, action_mqtt_payload, cooldown_sec, is_enabled)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (name) DO UPDATE SET
                source_group = EXCLUDED.source_group,
                topic_contains = EXCLUDED.topic_contains,
                field_name = EXCLUDED.field_name,
                operator = EXCLUDED.operator,
                threshold = EXCLUDED.threshold,
                action_notify = EXCLUDED.action_notify,
                action_mqtt_topic = EXCLUDED.action_mqtt_topic,
                action_mqtt_payload = EXCLUDED.action_mqtt_payload,
                cooldown_sec = EXCLUDED.cooldown_sec,
                is_enabled = EXCLUDED.is_enabled
            """,
            """
            INSERT INTO aaron_rules
            (name, source_group, topic_contains, field_name, operator, threshold, action_notify, action_mqtt_topic, action_mqtt_payload, cooldown_sec, is_enabled)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (name) DO UPDATE SET
                source_group = excluded.source_group,
                topic_contains = excluded.topic_contains,
                field_name = excluded.field_name,
                operator = excluded.operator,
                threshold = excluded.threshold,
                action_notify = excluded.action_notify,
                action_mqtt_topic = excluded.action_mqtt_topic,
                action_mqtt_payload = excluded.action_mqtt_payload,
                cooldown_sec = excluded.cooldown_sec,
                is_enabled = excluded.is_enabled
            """,
            (
                name, source_group, topic_contains, field_name, operator, threshold,
                int(action_notify) if is_sq else action_notify,
                action_mqtt_topic, action_mqtt_payload, cooldown_sec,
                int(is_enabled) if is_sq else is_enabled,
            ),
        )
        self.db.record_event("action", "rule-engine", "rule_saved", f"Rule '{name}' disimpan ({field_name} {operator} {threshold})")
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

            now_iso = datetime.now(timezone.utc).isoformat()
            try:
                self.db.execute(
                    "UPDATE aaron_rules SET trigger_count = trigger_count + 1, last_triggered_at = NOW() WHERE id = %s",
                    "UPDATE aaron_rules SET trigger_count = trigger_count + 1, last_triggered_at = ? WHERE id = ?",
                    (rid,) if self.db.backend == "postgresql" else (now_iso, rid),
                )
            except Exception:
                pass

            msg = f"Rule '{rule['name']}' aktif! Device={device}, Topic={topic}, {rule['field_name']}={val} ({rule['operator']} {rule['threshold']})"
            self.db.record_event("warn", "rule-engine", "rule_triggered", msg, {"rule_id": rid, "device": device, "value": val})
            realtime_hub.publish_threadsafe("rule_triggered", {"rule_id": rid, "name": rule["name"], "message": msg, "device": device})

            # Optional MQTT automation action
            act_topic = str(rule.get("action_mqtt_topic") or "").strip()
            if act_topic and self._mqtt_publisher is not None:
                act_payload = str(rule.get("action_mqtt_payload") or json.dumps({"rule": rule["name"], "device": device, "value": val}))
                try:
                    self._mqtt_publisher(act_topic, act_payload)
                except Exception as exc:
                    logger.warning("Rule MQTT action failed: %s", exc)

            # Optional Discord/Telegram alert
            if bool(rule.get("action_notify", True)) and self._loop is not None:
                try:
                    asyncio.run_coroutine_threadsafe(
                        self.notifier.send_alert(
                            title=f"IoT Rule: {rule['name']}",
                            message=msg,
                            level="warn",
                            dedup_key=f"rule:{rid}",
                            cooldown_sec=cd,
                        ),
                        self._loop,
                    )
                except Exception:
                    pass

            triggered.append({"rule_id": rid, "name": rule["name"], "message": msg})

        return triggered
