"""
Email one-time codes, used once before a user sets up their authenticator app.

Stateless: nothing is written to the database. The short-lived EMAIL_OTP token
carries an HMAC of the code (keyed with JWT_SECRET_KEY), so the code cannot be
recovered or brute-forced offline from the token. Online guessing is limited by
the rate limiter in two_factor_api.
"""

import hashlib
import hmac
import logging
import secrets
from typing import Optional, Tuple

import httpx

from app.services.token_service import TokenType, create_token, decode_token
from config import settings

logger = logging.getLogger(__name__)

BREVO_URL = "https://api.brevo.com/v3/smtp/email"


class EmailDeliveryError(RuntimeError):
    """The code could not be emailed."""


def _mac(user_id: int, nonce: str, code: str) -> str:
    msg = f"{user_id}:{nonce}:{code}".encode()
    return hmac.new(settings.JWT_SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()


def issue_code(user_id: int) -> Tuple[str, str]:
    """Return (email_otp_token, code) for a user. The code is only ever emailed."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    nonce = secrets.token_urlsafe(12)
    token = create_token(
        TokenType.EMAIL_OTP, user_id, {"n": nonce, "otp": _mac(user_id, nonce, code)}
    )
    return token, code


def user_id_from_token(token: str) -> Optional[int]:
    """User id of a valid, unexpired email-OTP token (code not checked)."""
    payload = decode_token(token, TokenType.EMAIL_OTP)
    return int(payload["sub"]) if payload else None


def verify_code(token: str, code: str) -> Optional[int]:
    """Return the user id if the code matches the token, else None."""
    payload = decode_token(token, TokenType.EMAIL_OTP)
    if not payload or "n" not in payload or "otp" not in payload:
        return None
    user_id = int(payload["sub"])
    expected = _mac(user_id, payload["n"], code)
    return user_id if hmac.compare_digest(expected, payload["otp"]) else None


def mask_email(email: str) -> str:
    """m*********0@gmail.com, so the UI can show where the code went."""
    local, _, domain = email.partition("@")
    if len(local) <= 2:
        return f"{local[:1]}*@{domain}"
    return f"{local[0]}{'*' * (len(local) - 2)}{local[-1]}@{domain}"


async def start_for_user(user: dict) -> dict:
    """Email a fresh code to the user; return the login response for the panel."""
    email = (user.get("email") or "").strip()
    if not email:
        raise EmailDeliveryError("This account has no email address; ask an administrator")
    token, code = issue_code(user["id"])
    await send_code(email, user.get("full_name") or user["username"], code)
    return {
        "requires_email_otp": True,
        "username": user["username"],
        "email_otp_token": token,
        "email_hint": mask_email(email),
        "expires_in": settings.EMAIL_OTP_TTL_MINUTES * 60,
        "message": "Verification code sent to your email",
    }


async def send_code(to_email: str, to_name: str, code: str) -> None:
    """Email the code through Brevo. Raises EmailDeliveryError on failure."""
    if not (settings.BREVO_API_KEY and settings.EMAIL_SENDER_ADDRESS):
        if settings.DEBUG:
            # Local development without email configured: show the code in the log.
            logger.warning("Email OTP for %s (DEBUG, not emailed): %s", to_email, code)
            return
        raise EmailDeliveryError("Email delivery is not configured")

    minutes = settings.EMAIL_OTP_TTL_MINUTES
    body = {
        "sender": {"name": settings.EMAIL_SENDER_NAME, "email": settings.EMAIL_SENDER_ADDRESS},
        "to": [{"email": to_email, "name": to_name or to_email}],
        "subject": f"Your FlexTraff verification code: {code}",
        "textContent": (
            f"Your FlexTraff verification code is {code}.\n\n"
            f"It expires in {minutes} minutes. After entering it you will set up "
            "an authenticator app, which you will use for future logins.\n\n"
            "If you did not try to sign in, ignore this email and tell your administrator."
        ),
        "htmlContent": (
            "<p>Your FlexTraff verification code is:</p>"
            f'<p style="font-size:28px;font-weight:bold;letter-spacing:6px">{code}</p>'
            f"<p>It expires in {minutes} minutes. After entering it you will set up an "
            "authenticator app, which you will use for future logins.</p>"
            "<p>If you did not try to sign in, ignore this email and tell your administrator.</p>"
        ),
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                BREVO_URL,
                json=body,
                headers={"api-key": settings.BREVO_API_KEY, "accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        logger.error("Brevo request failed: %s", exc)
        raise EmailDeliveryError("Could not reach the email service") from exc

    if resp.status_code >= 300:
        # Brevo's error body explains the cause (bad key, unverified sender, ...)
        logger.error("Brevo rejected email (%s): %s", resp.status_code, resp.text[:300])
        raise EmailDeliveryError("The email service rejected the message")
