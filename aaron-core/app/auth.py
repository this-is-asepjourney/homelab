import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Dict, Optional

from fastapi import Header, HTTPException, Request

from .config import settings

SESSION_COOKIE_NAME = "aaron_session"
SESSION_TTL_SEC = 86400 * 7  # 7 hari
VALID_ROLES = ("owner", "developer", "viewer")
ROLE_RANK = {"viewer": 1, "developer": 2, "owner": 3}

_PBKDF2_ITERATIONS = 120_000
_auth_db = None
_redis_store = None
_REVOKED_JTIS: Dict[str, int] = {}
_GLOBAL_REVOKE_AFTER: int = 0


def bind_redis_store(store: Any) -> None:
    """Bind AaronRedisStore so revoked JTIs persist across restarts when Redis is online."""
    global _redis_store
    _redis_store = store


def _prune_revoked_jtis(now_ts: Optional[int] = None) -> None:
    now = now_ts if now_ts is not None else int(time.time())
    expired = [jti for jti, exp in _REVOKED_JTIS.items() if exp < now]
    for jti in expired:
        _REVOKED_JTIS.pop(jti, None)


def is_https_request(request: Request) -> bool:
    """Detect HTTPS either directly or behind Cloudflare Tunnel / reverse proxy."""
    if request.url.scheme.lower() == "https":
        return True
    xfp = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if xfp == "https":
        return True
    cf_visitor = request.headers.get("CF-Visitor") or ""
    if cf_visitor:
        try:
            if str(json.loads(cf_visitor).get("scheme", "")).lower() == "https":
                return True
        except Exception:
            if '"https"' in cf_visitor.lower():
                return True
    return False


def should_set_secure_cookie(request: Request) -> bool:
    mode = getattr(settings, "cookie_secure_mode", "auto")
    if mode == "always":
        return True
    if mode == "false":
        return False
    return is_https_request(request)


def bind_auth_db(db_manager: Any) -> None:
    """Bind AaronDBManager so auth can validate DB users and scoped API keys."""
    global _auth_db
    _auth_db = db_manager


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt_hex = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_hex.encode("utf-8"),
        _PBKDF2_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt_hex}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    try:
        algo, iters_str, salt_hex, expected_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        actual_hex = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt_hex.encode("utf-8"),
            iters,
        ).hex()
        return hmac.compare_digest(actual_hex, expected_hex)
    except Exception:
        return False


def generate_api_key(prefix: str = "aak") -> Dict[str, str]:
    raw_key = f"{prefix}_{secrets.token_urlsafe(24)}"
    return {
        "raw_key": raw_key,
        "key_prefix": raw_key[:10],
        "key_hash": hash_api_key(raw_key),
    }


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _sign(payload_b64: str) -> str:
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        payload_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_session_token(username: str, role: str = "owner", ttl_sec: int = SESSION_TTL_SEC) -> str:
    now = int(time.time())
    safe_role = role if role in VALID_ROLES else "viewer"
    claims = {
        "u": username,
        "r": safe_role,
        "iat": now,
        "exp": now + max(60, int(ttl_sec)),
        "jti": secrets.token_hex(8),
    }
    raw = json.dumps(claims, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = _sign(payload_b64)
    return f"{payload_b64}.{sig}"


def verify_session_payload(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    payload_b64, sig = token.split(".", 1)
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        padded = payload_b64 + "=" * ((4 - len(payload_b64) % 4) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        now = int(time.time())
        if decoded.startswith("{"):
            claims = json.loads(decoded)
            username = str(claims.get("u") or "").strip()
            role = str(claims.get("r") or "viewer")
            role = role if role in VALID_ROLES else "viewer"
            iat = int(claims.get("iat") or 0)
            exp = int(claims.get("exp") or 0)
            jti = str(claims.get("jti") or "")
            if not username or exp < now:
                return None
            global_cut = get_global_revoke_after()
            if global_cut > 0 and iat <= global_cut:
                return None
            if jti:
                if _redis_store is not None and _redis_store.is_jti_revoked(jti):
                    return None
                _prune_revoked_jtis(now)
                if jti in _REVOKED_JTIS:
                    return None
            return {"username": username, "role": role, "iat": iat, "exp": exp, "jti": jti}

        # Legacy token compatibility (username:role:exp or username:exp)
        if get_global_revoke_after() > 0:
            return None
        parts = decoded.split(":")
        if len(parts) == 2:
            username, exp_str = parts
            role = "owner"
        elif len(parts) >= 3:
            username = parts[0]
            role = parts[1] if parts[1] in VALID_ROLES else "viewer"
            exp_str = parts[-1]
        else:
            return None
        exp = int(exp_str)
        if exp < now:
            return None
        return {"username": username, "role": role, "iat": 0, "exp": exp, "jti": ""}
    except Exception:
        return None


def get_global_revoke_after() -> int:
    global _GLOBAL_REVOKE_AFTER
    cut = _GLOBAL_REVOKE_AFTER
    if _redis_store is not None:
        try:
            r_cut = int(_redis_store.get_global_revoke_after())
            if r_cut > cut:
                _GLOBAL_REVOKE_AFTER = r_cut
                cut = r_cut
        except Exception:
            pass
    return cut


def revoke_all_sessions(now_ts: Optional[int] = None) -> int:
    global _GLOBAL_REVOKE_AFTER
    ts = int(now_ts if now_ts is not None else time.time())
    _GLOBAL_REVOKE_AFTER = max(_GLOBAL_REVOKE_AFTER, ts)
    if _redis_store is not None:
        try:
            _redis_store.set_global_revoke_after(_GLOBAL_REVOKE_AFTER)
        except Exception:
            pass
    return _GLOBAL_REVOKE_AFTER


def revoke_session_token(token: Optional[str]) -> bool:
    payload = verify_session_payload(token)
    if not payload:
        return False
    jti = str(payload.get("jti") or "")
    exp = int(payload.get("exp") or 0)
    if not jti:
        return False
    _prune_revoked_jtis()
    _REVOKED_JTIS[jti] = exp
    if _redis_store is not None:
        try:
            _redis_store.revoke_jti(jti, exp)
        except Exception:
            pass
    return True


def verify_session_token(token: Optional[str]) -> Optional[str]:
    payload = verify_session_payload(token)
    return payload["username"] if payload else None


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    """Authenticate against aaron_users table, falling back to env admin credentials."""
    uname = (username or "").strip()
    if not uname or not password:
        return None

    if _auth_db is not None:
        try:
            rows = _auth_db.query_all(
                "SELECT username, display_name, email, password_hash, role, is_active FROM aaron_users WHERE username = %s",
                "SELECT username, display_name, email, password_hash, role, is_active FROM aaron_users WHERE username = ?",
                (uname,),
            )
            if rows:
                user = rows[0]
                if not bool(user.get("is_active", True)):
                    return None
                if verify_password(password, str(user.get("password_hash") or "")):
                    return {
                        "username": user["username"],
                        "display_name": user.get("display_name") or user["username"],
                        "email": user.get("email") or "",
                        "role": user.get("role") if user.get("role") in VALID_ROLES else "viewer",
                        "project_slug": None,
                        "auth_type": "session",
                    }
                return None
        except Exception:
            pass

    if hmac.compare_digest(uname, settings.admin_user) and hmac.compare_digest(password, settings.admin_password):
        return {
            "username": uname,
            "display_name": "Administrator",
            "email": "",
            "role": "owner",
            "project_slug": None,
            "auth_type": "session",
        }
    return None


def verify_credentials(username: str, password: str) -> bool:
    return authenticate_user(username, password) is not None


def _lookup_scoped_api_key(raw_key: str) -> Optional[Dict[str, Any]]:
    if _auth_db is None or not raw_key:
        return None
    digest = hash_api_key(raw_key)
    try:
        rows = _auth_db.query_all(
            "SELECT id, name, key_prefix, project_slug, role, is_active FROM aaron_api_keys WHERE key_hash = %s",
            "SELECT id, name, key_prefix, project_slug, role, is_active FROM aaron_api_keys WHERE key_hash = ?",
            (digest,),
        )
        if not rows:
            return None
        row = rows[0]
        if not bool(row.get("is_active", True)):
            return None
        try:
            _auth_db.execute(
                "UPDATE aaron_api_keys SET last_used_at = NOW() WHERE id = %s",
                "UPDATE aaron_api_keys SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?",
                (row["id"],),
            )
        except Exception:
            pass
        return {
            "username": f"key:{row['name']}",
            "role": row.get("role") if row.get("role") in VALID_ROLES else "viewer",
            "project_slug": row.get("project_slug") or None,
            "auth_type": "api_key",
            "key_id": row["id"],
            "key_prefix": row.get("key_prefix") or "",
        }
    except Exception:
        return None


def get_current_actor_info(request: Request, x_aaron_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not settings.auth_enabled:
        return {
            "username": "local-admin",
            "role": "owner",
            "project_slug": None,
            "auth_type": "local",
        }
    api_key = x_aaron_key or request.headers.get("X-Aaron-Key")
    if api_key:
        if settings.api_key and hmac.compare_digest(api_key, settings.api_key):
            return {
                "username": "api-key",
                "role": "owner",
                "project_slug": None,
                "auth_type": "env_key",
            }
        scoped = _lookup_scoped_api_key(api_key)
        if scoped:
            return scoped
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    payload = verify_session_payload(cookie)
    if payload:
        role = payload["role"]
        if _auth_db is not None:
            try:
                rows = _auth_db.query_all(
                    "SELECT role, is_active FROM aaron_users WHERE username = %s",
                    "SELECT role, is_active FROM aaron_users WHERE username = ?",
                    (payload["username"],),
                )
                if rows:
                    if not bool(rows[0].get("is_active", True)):
                        return None
                    if rows[0].get("role") in VALID_ROLES:
                        role = rows[0]["role"]
            except Exception:
                pass
        return {
            "username": payload["username"],
            "role": role,
            "project_slug": None,
            "auth_type": "session",
        }
    return None


def get_current_actor(request: Request, x_aaron_key: Optional[str] = None) -> Optional[str]:
    info = get_current_actor_info(request, x_aaron_key=x_aaron_key)
    return info["username"] if info else None


def has_role(actor_info: Dict[str, Any], min_role: str = "viewer") -> bool:
    actor_rank = ROLE_RANK.get(str(actor_info.get("role", "viewer")), 0)
    required_rank = ROLE_RANK.get(min_role, 99)
    return actor_rank >= required_rank


def check_project_access(actor_info: Dict[str, Any], project_slug: str, min_role: str = "viewer") -> bool:
    scoped_slug = actor_info.get("project_slug")
    if scoped_slug and scoped_slug != project_slug:
        return False
    if has_role(actor_info, min_role):
        # For project-scoped keys, role check above is sufficient.
        if actor_info.get("auth_type") == "api_key":
            return True
        if actor_info.get("role") == "owner":
            return True
    # Check explicit project membership for non-owner users
    if _auth_db is not None and actor_info.get("auth_type") == "session":
        try:
            rows = _auth_db.query_all(
                "SELECT role FROM aaron_project_members WHERE project_slug = %s AND username = %s",
                "SELECT role FROM aaron_project_members WHERE project_slug = ? AND username = ?",
                (project_slug, actor_info["username"]),
            )
            if rows:
                member_rank = ROLE_RANK.get(str(rows[0].get("role", "viewer")), 0)
                return member_rank >= ROLE_RANK.get(min_role, 99)
        except Exception:
            pass
    return has_role(actor_info, min_role)


async def require_auth_info(
    request: Request,
    x_aaron_key: Optional[str] = Header(default=None, alias="X-Aaron-Key"),
) -> Dict[str, Any]:
    info = get_current_actor_info(request, x_aaron_key=x_aaron_key)
    if not info:
        raise HTTPException(
            status_code=401,
            detail="Autentikasi diperlukan. Login di Aaron Core atau kirim header X-Aaron-Key.",
        )
    return info


async def require_auth(
    request: Request,
    x_aaron_key: Optional[str] = Header(default=None, alias="X-Aaron-Key"),
) -> str:
    info = await require_auth_info(request, x_aaron_key=x_aaron_key)
    return info["username"]


def require_role(min_role: str):
    """FastAPI dependency enforcing a minimum RBAC role."""
    async def _dep(
        request: Request,
        x_aaron_key: Optional[str] = Header(default=None, alias="X-Aaron-Key"),
    ) -> Dict[str, Any]:
        info = await require_auth_info(request, x_aaron_key=x_aaron_key)
        if not has_role(info, min_role):
            raise HTTPException(
                status_code=403,
                detail=f"Akses ditolak. Membutuhkan role minimal '{min_role}' (role Anda: '{info.get('role')}').",
            )
        return info

    return _dep
