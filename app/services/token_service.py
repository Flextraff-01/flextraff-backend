"""Single source of truth for JWT creation and verification."""
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from jose import JWTError, jwt

from config import settings

ALGORITHM = "HS256"
ISSUER = "flextraff"


class TokenType:
    ACCESS = "access"
    REFRESH = "refresh"
    TWO_FA_SETUP = "2fa_setup"
    TWO_FA_VERIFY = "2fa_verify"
    EMAIL_OTP = "email_otp"


TOKEN_TTL = {
    TokenType.ACCESS: timedelta(minutes=30),
    TokenType.REFRESH: timedelta(days=7),
    TokenType.TWO_FA_SETUP: timedelta(minutes=15),
    TokenType.TWO_FA_VERIFY: timedelta(minutes=5),
    TokenType.EMAIL_OTP: timedelta(minutes=settings.EMAIL_OTP_TTL_MINUTES),
}


def create_token(token_type: str, user_id: int, extra_claims: Optional[Dict[str, Any]] = None) -> str:
    now = datetime.now(timezone.utc)
    claims = dict(extra_claims or {})
    claims.update(  # reserved claims are set last so callers cannot override them
        {
            "sub": str(user_id),
            "type": token_type,
            "aud": f"flextraff:{token_type}",
            "iss": ISSUER,
            "iat": now,
            "exp": now + TOKEN_TTL[token_type],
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
        )
    except JWTError:
        return None
    if payload.get("type") != expected_type:
        return None
    return payload