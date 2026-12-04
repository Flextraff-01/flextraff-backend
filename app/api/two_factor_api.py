"""
Two-factor authentication endpoints.

First login:   /login -> /auth/2fa/email/verify -> /auth/2fa/setup -> /auth/2fa/verify
Later logins:  /login -> /auth/2fa/login (TOTP code or a one-time recovery code)

TOTP secrets are encrypted at rest, codes cannot be replayed inside their
validity window, and enabling 2FA returns ten one-time recovery codes (S10).
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator

from app.api.errors import service_errors
from app.api.session_cookies import session_response
from app.core.ratelimit import client_ip, otp_guard
from app.middleware.auth_middleware import get_2fa_setup_user, get_current_user
from app.services import email_otp_service
from app.services.token_service import TokenType, create_token, decode_token
from app.services.two_factor import QRService, TOTPService
from app.services.user_management_service import UserManagementService, get_user_service, public_user

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth/2fa", tags=["Two Factor"])

SIX_DIGITS = r"^\d{6}$"


class OTPLoginRequest(BaseModel):
    pre_2fa_token: str = Field(..., max_length=2000)
    code: Optional[str] = Field(None, pattern=SIX_DIGITS)
    recovery_code: Optional[str] = Field(None, min_length=8, max_length=12)

    @model_validator(mode="after")
    def _one_of(self):
        if bool(self.code) == bool(self.recovery_code):
            raise ValueError("Provide either code or recovery_code")
        return self


class CodeRequest(BaseModel):
    code: str = Field(..., pattern=SIX_DIGITS)


class DisableRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=128)
    code: str = Field(..., pattern=SIX_DIGITS)


class EmailOTPVerifyRequest(BaseModel):
    email_otp_token: str = Field(..., max_length=2000)
    code: str = Field(..., pattern=SIX_DIGITS)


class EmailOTPResendRequest(BaseModel):
    email_otp_token: str = Field(..., max_length=2000)


async def _user_without_2fa(users: UserManagementService, user_id: int) -> dict:
    row = await users.get_user_for_2fa(user_id)
    if not row:
        raise HTTPException(status_code=401, detail="Invalid login session")
    if row.get("is_2fa_enabled"):
        raise HTTPException(status_code=400, detail="2FA already set up. Sign in again.")
    return row


# ── Email code (first login only) ────────────────────────────────────────────


@router.post("/email/verify")
async def verify_email_code(body: EmailOTPVerifyRequest, users: UserManagementService = Depends(get_user_service)):
    user_id = email_otp_service.user_id_from_token(body.email_otp_token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Code expired. Please sign in again.")
    key = f"email:{user_id}"
    otp_guard.check(key)
    if email_otp_service.verify_code(body.email_otp_token, body.code) is None:
        otp_guard.failure(key)
        raise HTTPException(status_code=401, detail="Invalid code")
    otp_guard.success(key)
    with service_errors():
        user = await _user_without_2fa(users, user_id)
    return {
        "requires_2fa_setup": True,
        "username": user["username"],
        "temp_token": create_token(TokenType.TWO_FA_SETUP, user_id),
        "message": "Email verified. Set up your authenticator app.",
    }


@router.post("/email/resend")
async def resend_email_code(body: EmailOTPResendRequest, users: UserManagementService = Depends(get_user_service)):
    user_id = email_otp_service.user_id_from_token(body.email_otp_token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
    key = f"email-resend:{user_id}"
    otp_guard.check(key)
    otp_guard.failure(key)  # every resend counts: at most 5 per lockout window
    with service_errors():
        user = await _user_without_2fa(users, user_id)
    try:
        return await email_otp_service.start_for_user(user)
    except email_otp_service.EmailDeliveryError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


# ── Authenticator setup ──────────────────────────────────────────────────────


@router.post("/setup")
async def setup_two_factor(
    current_user: dict = Depends(get_2fa_setup_user),
    users: UserManagementService = Depends(get_user_service),
):
    if current_user.get("is_2fa_enabled"):
        raise HTTPException(status_code=400, detail="2FA already enabled")
    secret = TOTPService.generate_secret()
    uri = TOTPService.generate_provisioning_uri(secret, current_user["username"])
    with service_errors():
        await users.store_temp_totp_secret(current_user["id"], secret)
    return {
        "message": "Scan this QR code with your authenticator app",
        "qr_code": f"data:image/png;base64,{QRService.generate_qr_base64(uri)}",
        # Shown once for manual entry when the QR code cannot be scanned (F14)
        "secret": secret,
    }


@router.post("/verify")
async def verify_two_factor(
    body: CodeRequest,
    request: Request,
    current_user: dict = Depends(get_2fa_setup_user),
    users: UserManagementService = Depends(get_user_service),
):
    key = f"setup:{current_user['id']}"
    otp_guard.check(key)
    with service_errors():
        temp_secret = users.temp_secret(current_user)
        if not temp_secret:
            raise HTTPException(status_code=400, detail="2FA setup not started")
        if not await users.verify_totp(current_user, body.code, secret=temp_secret):
            otp_guard.failure(key)
            raise HTTPException(status_code=400, detail="Invalid code")
        otp_guard.success(key)
        recovery_codes = await users.enable_totp(current_user["id"], temp_secret)
        session = await users.create_session(
            public_user(current_user), client_ip(request), request.headers.get("user-agent")
        )
    return session_response(session, {
        "message": "Two-factor authentication enabled",
        "recovery_codes": recovery_codes,
    })


# ── Login step 2 ─────────────────────────────────────────────────────────────


@router.post("/login")
async def login_with_2fa(
    body: OTPLoginRequest, request: Request, users: UserManagementService = Depends(get_user_service),
):
    payload = decode_token(body.pre_2fa_token, TokenType.TWO_FA_VERIFY)
    if not payload:
        raise HTTPException(status_code=401, detail="Login session expired. Please sign in again.")
    user_id = int(payload["sub"])
    key = f"login:{user_id}"
    otp_guard.check(key)

    with service_errors():
        row = await users.get_user_for_2fa(user_id)
        if not row:
            raise HTTPException(status_code=401, detail="Invalid login session")
        if not row.get("is_2fa_enabled"):
            raise HTTPException(status_code=400, detail="2FA not enabled for this user")
        if body.code:
            ok = await users.verify_totp(row, body.code)
        else:
            ok = await users.use_recovery_code(row, body.recovery_code)
        if not ok:
            otp_guard.failure(key)
            raise HTTPException(status_code=401, detail="Invalid code")
        otp_guard.success(key)
        session = await users.create_session(public_user(row), client_ip(request), request.headers.get("user-agent"))
    return session_response(session)


# ── Disable (own account) ────────────────────────────────────────────────────


@router.post("/disable")
async def disable_two_factor(
    body: DisableRequest,
    current_user: dict = Depends(get_current_user),
    users: UserManagementService = Depends(get_user_service),
):
    """Needs both the password and a current code (B10). Signs out every session."""
    key = f"disable:{current_user['id']}"
    otp_guard.check(key)
    with service_errors():
        row = await users.get_user_for_2fa(current_user["id"])
        if not row or not row.get("is_2fa_enabled"):
            raise HTTPException(status_code=400, detail="2FA not enabled")
        if not await users.check_password(row["id"], body.password) or not await users.verify_totp(row, body.code):
            otp_guard.failure(key)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password or code")
        await users.disable_totp(row["id"], actor_id=row["id"])
    return {"message": "Two-factor authentication disabled. Sign in again to set it up."}
