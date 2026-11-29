"""Passwords, browser sessions and node keys."""
import base64
import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request, WebSocket

from . import db

SESSION_COOKIE = "ais_session"
SESSION_DAYS = 14

_SCRYPT = dict(n=2**14, r=8, p=1, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, dk_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except Exception:
        return False


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def new_node_key() -> str:
    return "aisn_" + secrets.token_urlsafe(32)


async def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    await db.pool.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) "
        "VALUES ($1, $2, now() + make_interval(days => $3))",
        sha256(token), user_id, SESSION_DAYS,
    )
    return token


async def user_for_token(token: str | None):
    if not token:
        return None
    return await db.pool.fetchrow(
        "SELECT u.id, u.username, u.is_admin FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = $1 AND s.expires_at > now()",
        sha256(token),
    )


async def require_user(request: Request):
    user = await user_for_token(request.cookies.get(SESSION_COOKIE))
    if not user:
        raise HTTPException(401, "Not signed in")
    return user


async def require_admin(request: Request):
    user = await require_user(request)
    if not user["is_admin"]:
        raise HTTPException(403, "Only an administrator can do that")
    return user


async def ws_user(ws: WebSocket):
    return await user_for_token(ws.cookies.get(SESSION_COOKIE))


class LoginThrottle:
    """Five wrong passwords from one address locks that address out for a minute."""

    def __init__(self, limit: int = 5, window: float = 60.0):
        self.limit, self.window = limit, window
        self.fails: dict[str, list[float]] = {}

    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self.fails.get(ip, []) if now - t < self.window]
        self.fails[ip] = recent
        return len(recent) >= self.limit

    def fail(self, ip: str) -> None:
        self.fails.setdefault(ip, []).append(time.monotonic())

    def clear(self, ip: str) -> None:
        self.fails.pop(ip, None)
