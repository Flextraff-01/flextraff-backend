"""Single source of truth for JWT creation and verification (PyJWT, S15)."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, Optional

import jwt

from config import settings

ALGORITHM = "HS256"
ISSUER = "flextraff"


class TokenType:
    ACCESS = "access"
    REFRESH = "refresh"
    TWO_FA_SETUP = "2fa_setup"
    TWO_FA_VERIFY = "2fa_verify"
    EMAIL_OTP = "email_otp"
    WS = "ws"


def _ttl(token_type: str) -> timedelta:
    return {
        TokenType.ACCESS: timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
        TokenType.REFRESH: timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        TokenType.TWO_FA_SETUP: timedelta(minutes=15),
        TokenType.TWO_FA_VERIFY: timedelta(minutes=5),
        TokenType.EMAIL_OTP: timedelta(minutes=settings.EMAIL_OTP_TTL_MINUTES),
        TokenType.WS: timedelta(minutes=1),
    }[token_type]


def create_token(token_type: str, user_id: int, extra_claims: Optional[Dict[str, Any]] = None) -> str:
    now = datetime.now(UTC)
    claims = dict(extra_claims or {})
    claims.update(  # reserved claims are set last so callers cannot override them
        {
            "sub": str(user_id),
            "type": token_type,
            "aud": f"flextraff:{token_type}",
            "iss": ISSUER,
            "iat": now,
            "exp": now + _ttl(token_type),
            "jti": secrets.token_urlsafe(8),
        }
    )
    return jwt.encode(claims, settings.JWT_SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str, expected_type: str) -> Optional[Dict[str, Any]]:
    """Return claims only if signature, expiry, issuer, audience AND type all match."""
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[ALGORITHM],
            audience=f"flextraff:{expected_type}",
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
    except jwt.PyJWTError:
        return None
    if payload.get("type") != expected_type:
        return None
    return payload


def expires_in_seconds(token_type: str) -> int:
    return int(_ttl(token_type).total_seconds())
