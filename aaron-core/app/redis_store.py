import json
import logging
import threading
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Optional

from .config import settings

logger = logging.getLogger("aaron.redis")

try:
    import redis as redis_lib
except ImportError:
    redis_lib = None  # type: ignore


class AaronRedisStore:
    """Redis 7 state store (JTI revocation, login rate-limiting, JSON cache) with automatic in-memory fallback."""

    def __init__(self) -> None:
        self._client = None
        self._connected: bool = False
        self._last_retry: float = 0.0
        self._lock = threading.Lock()
        self._mem_revoked: Dict[str, int] = {}
        self._mem_fails: Dict[str, Deque[float]] = defaultdict(deque)
        self._mem_cache: Dict[str, tuple[float, Any]] = {}
        self._mem_bans: Dict[str, Dict[str, Any]] = {}
        self._mem_revoke_after: int = 0
        self._connect()

    def _connect(self) -> None:
        if redis_lib is None:
            self._client = None
            self._connected = False
            return
        try:
            client = redis_lib.Redis(
                host=settings.redis_host,
                port=settings.redis_port,
                socket_connect_timeout=1.0,
                socket_timeout=1.5,
                decode_responses=True,
            )
            client.ping()
            self._client = client
            self._connected = True
            logger.info("Aaron RedisStore connected to %s:%s", settings.redis_host, settings.redis_port)
        except Exception as exc:
            self._client = None
            self._connected = False
            self._last_retry = time.monotonic()
            logger.debug("Redis unavailable (%s); using in-memory fallback.", exc)

    def _get_client(self):
        if self._client is not None and self._connected:
            return self._client
        now = time.monotonic()
        if redis_lib is not None and (now - self._last_retry) >= 30.0:
            self._last_retry = now
            self._connect()
        return self._client if self._connected else None

    def _mark_down(self) -> None:
        self._connected = False
        self._client = None
        self._last_retry = time.monotonic()

    @property
    def connected(self) -> bool:
        return self._connected

    def status(self) -> Dict[str, Any]:
        return {
            "connected": self._connected,
            "backend": "redis" if self._connected else "memory",
            "host": f"{settings.redis_host}:{settings.redis_port}",
            "mem_cache_keys": len(self._mem_cache),
            "mem_revoked_jtis": len(self._mem_revoked),
        }

    # ------------------------------------------------------------------
    # Session JTI Revocation
    # ------------------------------------------------------------------
    def _prune_mem_revoked(self, now: int) -> None:
        expired = [k for k, exp in self._mem_revoked.items() if exp < now]
        for k in expired:
            self._mem_revoked.pop(k, None)

    def revoke_jti(self, jti: str, exp: int) -> bool:
        if not jti:
            return False
        now = int(time.time())
        ttl = max(60, int(exp) - now)
        with self._lock:
            self._prune_mem_revoked(now)
            self._mem_revoked[jti] = int(exp)
        client = self._get_client()
        if client is not None:
            try:
                client.setex(f"aaron:revoked_jti:{jti}", ttl, "1")
            except Exception:
                self._mark_down()
        return True

    def is_jti_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        now = int(time.time())
        with self._lock:
            self._prune_mem_revoked(now)
            if jti in self._mem_revoked:
                return True
        client = self._get_client()
        if client is not None:
            try:
                return bool(client.exists(f"aaron:revoked_jti:{jti}"))
            except Exception:
                self._mark_down()
        return False

    # ------------------------------------------------------------------
    # Login Rate Limiting
    # ------------------------------------------------------------------
    def get_login_fails(self, ip: str, window_sec: int) -> int:
        client = self._get_client()
        if client is not None:
            try:
                val = client.get(f"aaron:login_fail:{ip}")
                return int(val) if val else 0
            except Exception:
                self._mark_down()
        now = time.time()
        with self._lock:
            q = self._mem_fails[ip]
            while q and now - q[0] > window_sec:
                q.popleft()
            return len(q)

    def record_login_fail(self, ip: str, window_sec: int) -> int:
        client = self._get_client()
        if client is not None:
            try:
                key = f"aaron:login_fail:{ip}"
                pipe = client.pipeline()
                pipe.incr(key)
                pipe.expire(key, max(10, int(window_sec)))
                res = pipe.execute()
                return int(res[0])
            except Exception:
                self._mark_down()
        now = time.time()
        with self._lock:
            q = self._mem_fails[ip]
            while q and now - q[0] > window_sec:
                q.popleft()
            q.append(now)
            return len(q)

    def clear_login_fails(self, ip: str) -> None:
        with self._lock:
            self._mem_fails.pop(ip, None)
        client = self._get_client()
        if client is not None:
            try:
                client.delete(f"aaron:login_fail:{ip}")
            except Exception:
                self._mark_down()

    # ------------------------------------------------------------------
    # JSON Cache (Prometheus telemetry, DB overview, Storage overview)
    # ------------------------------------------------------------------
    def cache_get_json(self, key: str) -> Optional[Any]:
        client = self._get_client()
        if client is not None:
            try:
                raw = client.get(f"aaron:cache:{key}")
                if raw is not None:
                    return json.loads(raw)
                return None
            except Exception:
                self._mark_down()
        now = time.monotonic()
        with self._lock:
            item = self._mem_cache.get(key)
            if not item:
                return None
            exp_ts, val = item
            if exp_ts < now:
                self._mem_cache.pop(key, None)
                return None
            return val

    def cache_set_json(self, key: str, value: Any, ttl_sec: int = 15) -> None:
        ttl = max(1, int(ttl_sec))
        client = self._get_client()
        if client is not None:
            try:
                client.setex(f"aaron:cache:{key}", ttl, json.dumps(value, ensure_ascii=False))
                return
            except Exception:
                self._mark_down()
        with self._lock:
            self._mem_cache[key] = (time.monotonic() + ttl, value)

    def cache_delete(self, key: str) -> None:
        with self._lock:
            self._mem_cache.pop(key, None)
        client = self._get_client()
        if client is not None:
            try:
                client.delete(f"aaron:cache:{key}")
            except Exception:
                self._mark_down()

    def clear_aaron_cache(self) -> int:
        """Clear ONLY Aaron Core cache keys (aaron:cache:*), never touching Nextcloud or other apps."""
        cleared = 0
        with self._lock:
            cleared += len(self._mem_cache)
            self._mem_cache.clear()
        client = self._get_client()
        if client is not None:
            try:
                keys = list(client.scan_iter(match="aaron:cache:*", count=200))
                if keys:
                    cleared += int(client.delete(*keys))
            except Exception:
                self._mark_down()
        return cleared

    # ------------------------------------------------------------------
    # Global Session Revocation & Persistent IP Bans (Aaron Guardian)
    # ------------------------------------------------------------------
    def set_global_revoke_after(self, ts: int) -> None:
        val = int(ts)
        with self._lock:
            self._mem_revoke_after = max(self._mem_revoke_after, val)
        client = self._get_client()
        if client is not None:
            try:
                client.set("aaron:sec:revoke_after", str(val))
            except Exception:
                self._mark_down()

    def get_global_revoke_after(self) -> int:
        client = self._get_client()
        if client is not None:
            try:
                raw = client.get("aaron:sec:revoke_after")
                if raw is not None:
                    r_val = int(raw)
                    with self._lock:
                        if r_val > self._mem_revoke_after:
                            self._mem_revoke_after = r_val
                    return r_val
            except Exception:
                self._mark_down()
        with self._lock:
            return int(self._mem_revoke_after)

    def _prune_mem_bans(self, now_ts: Optional[float] = None) -> None:
        now = now_ts if now_ts is not None else time.time()
        expired = [ip for ip, info in self._mem_bans.items() if float(info.get("expires_at") or 0) <= now]
        for ip in expired:
            self._mem_bans.pop(ip, None)

    def ban_ip(self, ip: str, duration_sec: int, reason: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        norm_ip = (ip or "").strip()
        dur = max(60, int(duration_sec))
        now = time.time()
        entry: Dict[str, Any] = {
            "ip": norm_ip,
            "reason": str(reason or "suspicious_activity")[:160],
            "banned_at": int(now),
            "expires_at": int(now + dur),
            "duration_sec": dur,
            "meta": dict(meta or {}),
        }
        with self._lock:
            self._mem_bans[norm_ip] = entry
        client = self._get_client()
        if client is not None:
            try:
                client.setex(f"aaron:sec:ban:{norm_ip}", dur, json.dumps(entry, ensure_ascii=False))
            except Exception:
                self._mark_down()
        return entry

    def unban_ip(self, ip: str) -> bool:
        norm_ip = (ip or "").strip()
        removed = False
        with self._lock:
            if norm_ip in self._mem_bans:
                self._mem_bans.pop(norm_ip, None)
                removed = True
        client = self._get_client()
        if client is not None:
            try:
                res = int(client.delete(f"aaron:sec:ban:{norm_ip}"))
                removed = removed or res > 0
            except Exception:
                self._mark_down()
        return removed

    def get_ip_ban(self, ip: str) -> Optional[Dict[str, Any]]:
        norm_ip = (ip or "").strip()
        if not norm_ip:
            return None
        client = self._get_client()
        if client is not None:
            try:
                raw = client.get(f"aaron:sec:ban:{norm_ip}")
                if raw is not None:
                    return json.loads(raw)
                return None
            except Exception:
                self._mark_down()
        with self._lock:
            self._prune_mem_bans()
            item = self._mem_bans.get(norm_ip)
            return dict(item) if item else None

    def list_banned_ips(self) -> list[Dict[str, Any]]:
        items: Dict[str, Dict[str, Any]] = {}
        now = time.time()
        client = self._get_client()
        if client is not None:
            try:
                for key in client.scan_iter(match="aaron:sec:ban:*", count=200):
                    raw = client.get(key)
                    if raw:
                        obj = json.loads(raw)
                        if float(obj.get("expires_at") or 0) > now:
                            items[str(obj.get("ip") or key.rsplit(":", 1)[-1])] = obj
            except Exception:
                self._mark_down()
        with self._lock:
            self._prune_mem_bans(now)
            for ip, obj in self._mem_bans.items():
                items.setdefault(ip, dict(obj))
        return sorted(items.values(), key=lambda x: int(x.get("banned_at") or 0), reverse=True)


redis_store = AaronRedisStore()
