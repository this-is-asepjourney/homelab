import base64
import hashlib
import hmac
import time
from typing import Optional

from fastapi import Header, HTTPException, Request

from .config import settings

SESSION_COOKIE_NAME = "aaron_session"
SESSION_TTL_SEC = 86400 * 7  # 7 hari


def _sign(payload_b64: str) -> str:
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        payload_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_session_token(username: str) -> str:
    exp = int(time.time()) + SESSION_TTL_SEC
    raw = f"{username}:{exp}".encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = _sign(payload_b64)
    return f"{payload_b64}.{sig}"


def verify_session_token(token: Optional[str]) -> Optional[str]:
    if not token or "." not in token:
        return None
    payload_b64, sig = token.split(".", 1)
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        decoded = base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8")
        username, exp_str = decoded.rsplit(":", 1)
        if int(exp_str) < int(time.time()):
            return None
        return username
    except Exception:
        return None


def verify_credentials(username: str, password: str) -> bool:
    return (
        hmac.compare_digest(username, settings.admin_user)
        and hmac.compare_digest(password, settings.admin_password)
    )


def get_current_actor(request: Request, x_aaron_key: Optional[str] = None) -> Optional[str]:
    if not settings.auth_enabled:
        return "local-admin"
    api_key = x_aaron_key or request.headers.get("X-Aaron-Key")
    if api_key and settings.api_key and hmac.compare_digest(api_key, settings.api_key):
        return "api-key"
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    user = verify_session_token(cookie)
    if user:
        return user
    return None


async def require_auth(
    request: Request,
    x_aaron_key: Optional[str] = Header(default=None, alias="X-Aaron-Key"),
) -> str:
    actor = get_current_actor(request, x_aaron_key=x_aaron_key)
    if not actor:
        raise HTTPException(
            status_code=401,
            detail="Autentikasi diperlukan. Login di Aaron Core atau kirim header X-Aaron-Key.",
        )
    return actor
