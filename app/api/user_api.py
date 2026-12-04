"""
Authentication and self-service endpoints.

Login is a multi-step flow:
  1. POST /login (password)          -> pre_2fa_token, or an emailed code on first login
  2. POST /auth/2fa/login (TOTP)     -> session (access token + refresh cookie)
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.api.errors import service_errors
from app.api.session_cookies import clear_session_cookie, session_response
from app.core.ratelimit import client_ip, login_guard
from app.middleware.auth_middleware import get_current_user
from app.models.user_models import LoginRequest, OwnPasswordChange, UserDetailedResponse
from app.services import email_otp_service
from app.services.token_service import TokenType, create_token, expires_in_seconds
from app.services.user_management_service import (
    UserManagementService,
    get_user_service,
    normalize_username,
)
from config import settings

router = APIRouter(prefix="/api/v1/users", tags=["users"])
logger = logging.getLogger(__name__)


@router.post("/login")
async def login(
    request: Request,
    credentials: LoginRequest,
    users: UserManagementService = Depends(get_user_service),
):
    ip = client_ip(request) or "unknown"
    keys = (f"user:{normalize_username(credentials.username)}", f"ip:{ip}")
    login_guard.check(*keys)  # S11: lockout with exponential backoff

    with service_errors():
        user = await users.authenticate(credentials.username, credentials.password)
    if not user:
        login_guard.failure(*keys)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")
    login_guard.success(*keys)

    if not settings.two_fa_required():
        logger.warning("2FA disabled: user_id=%s logged in with password only", user["id"])
        with service_errors():
            session = await users.create_session(user, ip, request.headers.get("user-agent"))
        return session_response(session)

    if not user.get("is_2fa_enabled"):
        try:
            return await email_otp_service.start_for_user(user)
        except email_otp_service.EmailDeliveryError as e:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)) from e

    return {
        "requires_2fa": True,
        "username": user["username"],
        "pre_2fa_token": create_token(TokenType.TWO_FA_VERIFY, user["id"]),
        "message": "Enter the code from your authenticator app",
    }


@router.post("/refresh-token")
async def refresh_token(request: Request, users: UserManagementService = Depends(get_user_service)):
    """Rotate the refresh cookie and return a new access token (F5)."""
    token = request.cookies.get(settings.REFRESH_COOKIE_NAME)
    with service_errors():
        session = await users.refresh_session(token) if token else None
    if not session:
        return clear_session_cookie(
            JSONResponse({"detail": "Session expired. Please sign in again."}, status_code=401)
        )
    return session_response(session)


@router.post("/logout")
async def logout(user: dict = Depends(get_current_user), users: UserManagementService = Depends(get_user_service)):
    """Revoke this session server-side (S9, F15)."""
    with service_errors():
        await users.logout(user)
    return clear_session_cookie(JSONResponse({"message": "Signed out"}))


@router.get("/me", response_model=UserDetailedResponse)
async def me(user: dict = Depends(get_current_user), users: UserManagementService = Depends(get_user_service)):
    """Current user with full junction grant records (A2). Also used to validate a session on load (F3)."""
    with service_errors():
        profile = await users.get_user(user["id"])
        if not profile:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        profile["junctions"] = await users.get_user_junction_records(user["id"])
    return profile


@router.post("/me/change-password")
async def change_own_password(
    body: OwnPasswordChange,
    user: dict = Depends(get_current_user),
    users: UserManagementService = Depends(get_user_service),
):
    """Self-service password change; other sessions are signed out (S12, F21)."""
    with service_errors():
        await users.change_own_password(user, body.current_password, body.new_password)
    return {"message": "Password changed. Other sessions were signed out."}


@router.post("/ws-ticket")
async def websocket_ticket(user: dict = Depends(get_current_user)):
    """One-minute token for opening /ws/logs; keeps the access token out of WebSocket URLs (S14)."""
    sid = user.get("token_data", {}).get("sid")
    return {
        "ticket": create_token(TokenType.WS, user["id"], {"sid": sid}),
        "expires_in": expires_in_seconds(TokenType.WS),
    }
