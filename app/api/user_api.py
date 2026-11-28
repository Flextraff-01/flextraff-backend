"""
User Management API Endpoints
Handles authentication, user management, and junction access control
"""

import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from app.services.token_service import create_token, TokenType

from app.middleware.access_control import get_current_user, require_admin
from app.middleware.auth_middleware import get_auth_service
from app.models.user_models import (
    AdminBulkAccessGrant,
    AdminBulkAccessRevoke,
    ChangePasswordRequest,
    JunctionAccessCreate,
    LoginRequest,
    TokenRefreshRequest,
    UserCreate,
    UserDetailedResponse,
    UserListResponse,
    UserResponse,
    UserUpdate,
)
from app.services import email_otp_service
from app.services.user_management_service import UserManagementService
from config import settings


router = APIRouter(prefix="/api/v1/users", tags=["users"])

# FIX: lazy logger to avoid NameError caused by circular imports at module load time
def get_logger():
    return logging.getLogger(__name__)


def get_user_service():
    return UserManagementService()


# ============================================================================
# AUTHENTICATION ENDPOINTS
# ============================================================================


@router.post("/login")
async def login(
    request: Request,
    credentials: LoginRequest,
    user_service: UserManagementService = Depends(get_user_service)
):
    """
    Login with username and password
    """

    try:
        user = await user_service.authenticate_user(
            credentials.username,
            credentials.password
        )

        if not user:
            get_logger().warning(f"Failed login attempt for user: {credentials.username}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password",
            )

        # ==================================================
        # 2FA SWITCHED OFF (local development) → SESSION NOW
        # ==================================================
        if not settings.TWO_FA_ENABLED:
            get_logger().warning("TWO_FA_ENABLED=false: user_id=%s logged in without 2FA", user["id"])
            return await get_auth_service().create_session(
                user,
                ip_address=request.client.host if request.client else None,
                user_agent=request.headers.get("user-agent"),
            )

        # ==================================================
        # 2FA NOT SET UP YET → EMAIL CODE FIRST, THEN QR SETUP
        # ==================================================
        if not user.get("is_2fa_enabled"):
            try:
                return await email_otp_service.start_for_user(user)
            except email_otp_service.EmailDeliveryError as e:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))

        return {
            "requires_2fa": True,
            "is_2fa_enabled": True,
            "username": user["username"],
            "pre_2fa_token": create_token(TokenType.TWO_FA_VERIFY, user["id"]),  # scoped, 5 min
            "message": "OTP verification required",
        }

    except HTTPException:
        raise
    except Exception as e:
        get_logger().error(f"Login error: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Login failed",
        )


@router.post("/refresh-token")
async def refresh_token(
    data: TokenRefreshRequest,
    user_service: UserManagementService = Depends(get_user_service),
) -> dict:
    """
    Refresh access token using refresh token
    """

    try:
        result = await user_service.refresh_access_token(data.refresh_token)

        if not result:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired refresh token",
            )

        return result

    except HTTPException:
        raise
    except Exception as e:
        get_logger().error(f"Token refresh error: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Token refresh failed",
        )


@router.post("/logout")
async def logout(
    request: Request,
    user: dict = Depends(get_current_user),
    user_service: UserManagementService = Depends(get_user_service),
) -> dict:
    """
    Logout user and invalidate session
    """

    try:
        session_token = request.headers.get("X-Session-Token")

        if session_token:
            await user_service.logout(session_token, user["id"])

        return {"message": "Successfully logged out"}

    except Exception as e:
        get_logger().error(f"Logout error: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Logout failed",
        )


# ============================================================================
# USER PROFILE ENDPOINTS
# ============================================================================


@router.get("/me", response_model=UserDetailedResponse)
async def get_current_user_profile(
    user: dict = Depends(get_current_user),
    user_service: UserManagementService = Depends(get_user_service),
) -> dict:
    """Get current user's profile with junction access info"""

    try:
        user_data = await user_service.get_user_by_id(user["id"])

        if not user_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found",
            )

        junctions = user_service.get_user_junctions(user["id"])
        user_data["junctions"] = [{"junction_id": j} for j in junctions]

        return user_data

    except Exception as e:
        get_logger().error(f"Error fetching user profile: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch user profile",
        )