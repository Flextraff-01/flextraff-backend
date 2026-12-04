"""
Password hashing, secret encryption and opaque-token hashing.

- bcrypt is used directly (passlib is unmaintained, S15). Hashing runs in a
  worker thread so it never blocks the event loop (A9).
- bcrypt only looks at the first 72 bytes, so longer passwords are rejected
  rather than silently truncated (B16).
- TOTP secrets are encrypted at rest with Fernet (S10). Values written before
  encryption was enabled are still readable and get re-encrypted on next write.
- Refresh/session tokens are stored as SHA-256 hashes (S9).
"""

import asyncio
import hashlib
import hmac
import logging
import secrets
from typing import Optional

import bcrypt
from cryptography.fernet import Fernet, InvalidToken

from config import settings

logger = logging.getLogger(__name__)

BCRYPT_MAX_BYTES = 72
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 72

# A real bcrypt hash of a random string. Verifying against it when the user does
# not exist keeps the response time the same as for a wrong password (S11).
_DUMMY_HASH = bcrypt.hashpw(secrets.token_bytes(16), bcrypt.gensalt()).decode()

# Small deny-list of passwords that show up first in every breach corpus (B16).
COMMON_PASSWORDS = {
    "password", "password1", "password123", "12345678", "123456789", "1234567890",
    "qwerty123", "qwertyuiop", "iloveyou", "admin123", "administrator", "welcome1",
    "letmein1", "flextraff", "flextraff123", "changeme", "11111111", "00000000",
    "abc12345", "passw0rd", "p@ssw0rd", "trafficadmin",
}


def password_problem(password: str, username: Optional[str] = None) -> Optional[str]:
    """Return a human-readable reason the password is unacceptable, or None."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
    if len(password.encode("utf-8")) > BCRYPT_MAX_BYTES:
        return f"Password must be at most {BCRYPT_MAX_BYTES} bytes"
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS:
        return "Password is too common"
    if username and username.lower() in lowered:
        return "Password must not contain the username"
    return None


def _hash_sync(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode()


def _verify_sync(password: str, hashed: Optional[str]) -> bool:
    candidate = hashed or _DUMMY_HASH
    try:
        ok = bcrypt.checkpw(password.encode("utf-8")[:BCRYPT_MAX_BYTES], candidate.encode())
    except ValueError:
        return False
    return ok and hashed is not None


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_hash_sync, password)


async def verify_password(password: str, hashed: Optional[str]) -> bool:
    """Constant-ish time: a missing hash still runs one bcrypt check."""
    return await asyncio.to_thread(_verify_sync, password, hashed)


# ── Opaque token hashing ─────────────────────────────────────────────────────


def hash_token(token: str) -> str:
    """Deterministic hash for looking up refresh/session tokens."""
    return hashlib.sha256(token.encode()).hexdigest()


def new_opaque_token() -> str:
    return secrets.token_urlsafe(48)


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


# ── Secret encryption at rest ────────────────────────────────────────────────

_ENC_PREFIX = "enc:v1:"
_fernet: Optional[Fernet] = None


def _get_fernet() -> Optional[Fernet]:
    global _fernet
    if _fernet is None and settings.TOTP_ENCRYPTION_KEY:
        _fernet = Fernet(settings.TOTP_ENCRYPTION_KEY.encode())
    return _fernet


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    f = _get_fernet()
    if f is None:
        return value
    return _ENC_PREFIX + f.encrypt(value.encode()).decode()


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    if not value.startswith(_ENC_PREFIX):
        return value  # stored before encryption was enabled
    f = _get_fernet()
    if f is None:
        raise RuntimeError("TOTP_ENCRYPTION_KEY is required to read encrypted 2FA secrets")
    try:
        return f.decrypt(value[len(_ENC_PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("Could not decrypt 2FA secret (wrong TOTP_ENCRYPTION_KEY?)") from exc


# ── Recovery codes ───────────────────────────────────────────────────────────


def new_recovery_codes(count: int = 10) -> list:
    """Human-friendly one-time codes, e.g. 'k3f9-2m8q'."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(alphabet) for _ in range(8))
        codes.append(f"{raw[:4]}-{raw[4:]}")
    return codes


def hash_recovery_code(code: str) -> str:
    normalised = code.strip().lower().replace(" ", "")
    return hmac.new(settings.JWT_SECRET_KEY.encode(), normalised.encode(), hashlib.sha256).hexdigest()
