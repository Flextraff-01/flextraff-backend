from fastapi import APIRouter, Depends, HTTPException

from app.services.two_factor.totp_service import TOTPService
from app.services.two_factor.qr_service import QRService
from app.services.custom_auth_service import CustomAuthService
from app.middleware.access_control import get_current_user

import time
from typing import Dict, List
from fastapi import Request
from pydantic import BaseModel, Field

from app.middleware.auth_middleware import get_2fa_setup_user
from app.services import email_otp_service
from app.services.token_service import TokenType, create_token, decode_token

# Per-process limiter (fine for the current single-worker start.sh).
# Move to Redis (already in requirements) before scaling out.
_FAILED: Dict[str, List[float]] = {}
MAX_ATTEMPTS, WINDOW_SECS = 5, 300

def _check_rate_limit(key: str) -> None:
    now = time.time()
    recent = [t for t in _FAILED.get(key, []) if now - t < WINDOW_SECS]
    _FAILED[key] = recent
    if len(recent) >= MAX_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many attempts. Try again later.")

def _record_failure(key: str) -> None:
    _FAILED.setdefault(key, []).append(time.time())

class OTPLoginRequest(BaseModel):
    pre_2fa_token: str
    code: str = Field(..., pattern=r"^\d{6}$")

class EnableTOTPRequest(BaseModel):
    code: str = Field(..., pattern=r"^\d{6}$")

class EmailOTPVerifyRequest(BaseModel):
    email_otp_token: str
    code: str = Field(..., pattern=r"^\d{6}$")

class EmailOTPResendRequest(BaseModel):
    email_otp_token: str


router = APIRouter(prefix="/auth/2fa", tags=["Two Factor"])

# Lazy initialization of auth_service
_auth_service = None

def get_auth_service() -> CustomAuthService:
    """Get or initialize the auth service singleton"""
    global _auth_service
    if _auth_service is None:
        _auth_service = CustomAuthService()
    return _auth_service


# =========================================================
# EMAIL CODE (first login only, before authenticator setup)
# =========================================================

def _active_user_without_2fa(user_id: int) -> dict:
    result = (
        get_auth_service().supabase.table("users").select("*")
        .eq("id", user_id).eq("is_active", True).execute()
    )
    if not result.data:
        raise HTTPException(status_code=401, detail="Invalid login session")
    user = result.data[0]
    if user.get("is_2fa_enabled"):
        raise HTTPException(status_code=400, detail="2FA already set up. Sign in again.")
    return user


@router.post("/email/verify")
async def verify_email_code(body: EmailOTPVerifyRequest):
    """Check the emailed code; on success hand out the token for authenticator setup."""
    user_id = email_otp_service.user_id_from_token(body.email_otp_token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Code expired. Please sign in again.")

    rl_key = f"email:{user_id}"
    _check_rate_limit(rl_key)
    if email_otp_service.verify_code(body.email_otp_token, body.code) is None:
        _record_failure(rl_key)
        raise HTTPException(status_code=401, detail="Invalid code")
    _FAILED.pop(rl_key, None)

    user = _active_user_without_2fa(user_id)
    return {
        "requires_2fa_setup": True,
        "is_2fa_enabled": False,
        "username": user["username"],
        "temp_token": create_token(TokenType.TWO_FA_SETUP, user_id),  # scoped, 15 min
        "message": "Email verified. Set up your authenticator app.",
    }


@router.post("/email/resend")
async def resend_email_code(body: EmailOTPResendRequest):
    """Send a new code. Needs the (unexpired) token from the login response."""
    user_id = email_otp_service.user_id_from_token(body.email_otp_token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")

    rl_key = f"email-resend:{user_id}"
    _check_rate_limit(rl_key)
    _record_failure(rl_key)  # counts every resend, max 5 per 5 minutes

    user = _active_user_without_2fa(user_id)
    try:
        return await email_otp_service.start_for_user(user)
    except email_otp_service.EmailDeliveryError as e:
        raise HTTPException(status_code=503, detail=str(e))


# =========================================================
# SETUP 2FA
# =========================================================

@router.post("/setup")
async def setup_two_factor(current_user=Depends(get_2fa_setup_user)):
    """
    Generate QR code for enabling 2FA
    """

    user_id = current_user["id"]

    if current_user.get("is_2fa_enabled"):
        raise HTTPException(
            status_code=400,
            detail="2FA already enabled"
        )

    # Generate secret
    secret = TOTPService.generate_secret()

    # Generate URI
    uri = TOTPService.generate_provisioning_uri(
        secret,
        current_user["username"]
    )

    # Generate QR code
    qr_code = QRService.generate_qr_base64(uri)

    # Save temporary secret
    auth_service = get_auth_service()
    auth_service.supabase.table("users").update({
        "totp_temp_secret": secret
    }).eq("id", user_id).execute()

    return {
        "message": "Scan this QR code using Google Authenticator",
        "qr_code": f"data:image/png;base64,{qr_code}",
        "secret": secret
    }


# =========================================================
# VERIFY 2FA SETUP
# =========================================================

@router.post("/verify")
async def verify_two_factor(
    body: EnableTOTPRequest,
    request: Request,
    current_user=Depends(get_2fa_setup_user),
):
    user_id = current_user["id"]
    rl_key = f"setup:{user_id}"
    _check_rate_limit(rl_key)

    temp_secret = current_user.get("totp_temp_secret")
    if not temp_secret:
        raise HTTPException(status_code=400, detail="2FA setup not initiated")

    if not TOTPService.verify_code(temp_secret, body.code):
        _record_failure(rl_key)
        raise HTTPException(status_code=400, detail="Invalid OTP")

    auth_service = get_auth_service()
    auth_service.supabase.table("users").update({
        "totp_secret": temp_secret,
        "totp_temp_secret": None,
        "is_2fa_enabled": True,
    }).eq("id", user_id).execute()

    session = await auth_service.create_session(
        current_user,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return {"message": "Two-factor authentication enabled successfully", **session}

# =========================================================
# LOGIN WITH OTP
# =========================================================

@router.post("/login")
async def login_with_2fa(body: OTPLoginRequest, request: Request):
    """Step 2 of login. Requires the pre-2FA token issued after the password was verified."""
    payload = decode_token(body.pre_2fa_token, TokenType.TWO_FA_VERIFY)
    if not payload:
        raise HTTPException(status_code=401, detail="Login session expired. Please sign in again.")

    user_id = int(payload["sub"])
    rl_key = f"login:{user_id}"
    _check_rate_limit(rl_key)

    auth_service = get_auth_service()
    result = (
        auth_service.supabase.table("users").select("*")
        .eq("id", user_id).eq("is_active", True).execute()
    )
    if not result.data:
        raise HTTPException(status_code=401, detail="Invalid login session")

    user = result.data[0]
    secret = user.get("totp_secret")
    if not user.get("is_2fa_enabled") or not secret:
        raise HTTPException(status_code=400, detail="2FA not enabled for this user")

    if not TOTPService.verify_code(secret, body.code):
        _record_failure(rl_key)
        raise HTTPException(status_code=401, detail="Invalid OTP")

    _FAILED.pop(rl_key, None)
    return await auth_service.create_session(
        user,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


# =========================================================
# DISABLE 2FA
# =========================================================

@router.post("/disable")
async def disable_two_factor(
    code: str,
    current_user=Depends(get_current_user)
):
    """
    Disable 2FA
    """

    user_id = current_user["id"]

    secret = current_user.get("totp_secret")

    if not secret:
        raise HTTPException(
            status_code=400,
            detail="2FA not enabled"
        )

    if not TOTPService.verify_code(secret, code):
        raise HTTPException(
            status_code=401,
            detail="Invalid OTP"
        )

    auth_service = get_auth_service()
    auth_service.supabase.table("users").update({
        "totp_secret": None,
        "totp_temp_secret": None,
        "is_2fa_enabled": False
    }).eq("id", user_id).execute()

    return {
        "message": "Two-factor authentication disabled"
    }