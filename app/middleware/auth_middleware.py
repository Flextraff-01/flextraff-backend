"""
Authentication and authorisation dependencies.

Every protected route depends on one of these. Role checks use the Role enum in
app.core.permissions, so string-case mismatches are gone (B7).
"""

import logging
from typing import Callable, Optional

from fastapi import Depends, HTTPException, Path, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import db
from app.core.permissions import Role, effective_level, has_role
from app.services.token_service import TokenType, decode_token
from app.services.user_management_service import get_user_service

logger = logging.getLogger(__name__)

# auto_error=False so get_optional_user really is optional (B8); required
# dependencies raise their own 401 below.
security = HTTPBearer(auto_error=False)

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Invalid or expired token",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> dict:
    if credentials is None:
        raise _UNAUTHORIZED
    try:
        user = await get_user_service().verify_access_token(credentials.credentials)
    except db.DatabaseUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable") from None
    if not user:
        raise _UNAUTHORIZED
    return user


async def get_optional_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Optional[dict]:
    if credentials is None:
        return None
    try:
        return await get_current_user(credentials)
    except HTTPException:
        return None


async def get_2fa_setup_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> dict:
    """Accepts ONLY a 2fa_setup-scoped token (S3)."""
    if credentials is None:
        raise _UNAUTHORIZED
    payload = decode_token(credentials.credentials, TokenType.TWO_FA_SETUP)
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired setup token")
    row = await get_user_service().get_user_for_2fa(int(payload["sub"]))
    if not row:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired setup token")
    return row


def require_role(minimum: Role) -> Callable:
    async def dependency(user: dict = Depends(get_current_user)) -> dict:
        if not has_role(user, minimum):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"{minimum.name.title()} access required",
            )
        return user

    return dependency


require_admin = require_role(Role.ADMIN)
require_operator_or_admin = require_role(Role.OPERATOR)


def require_junction_access(minimum: Role = Role.OBSERVER) -> Callable:
    """Dependency for routes with a `junction_id` path parameter (S7)."""

    async def dependency(
        junction_id: int = Path(..., ge=1),
        user: dict = Depends(get_current_user),
    ) -> dict:
        level = await effective_level(user, junction_id)
        if level is None or level < minimum:
            logger.warning("Junction access denied user_id=%s junction_id=%s", user["id"], junction_id)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"You do not have {minimum.name.lower()} access to junction {junction_id}",
            )
        return user

    return dependency
