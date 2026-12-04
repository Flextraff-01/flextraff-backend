"""
Admin API: junctions, users, junction grants and the audit log.

Users live under /api/v1/admin/users (A12). Every write is audited once, in the
service layer (A6). Bodies are validated with Pydantic models (B9).
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app import db
from app.api.errors import service_errors
from app.middleware.auth_middleware import require_admin
from app.models.user_models import (
    AdminBulkAccessGrant,
    AdminBulkAccessRevoke,
    AdminPasswordReset,
    JunctionAccessCreate,
    JunctionCreate,
    JunctionUpdate,
    UserCreate,
    UserDetailedResponse,
    UserJunctionsResponse,
    UserListResponse,
    UserResponse,
    UserUpdate,
)
from app.services.database_service import get_db_service
from app.services.user_management_service import UserManagementService, get_user_service

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
logger = logging.getLogger(__name__)


# ── Junctions ────────────────────────────────────────────────────────────────


@router.post("/junctions", status_code=status.HTTP_201_CREATED)
async def create_junction(
    body: JunctionCreate,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        junction = await users.create_junction(admin, body.model_dump())
    get_db_service().invalidate_junction_cache()
    return {"junction": junction}


@router.get("/junctions")
async def list_junctions(
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=100),
    include_inactive: bool = False,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        junctions, total = await users.list_junctions(limit, offset, search, include_inactive)
    return {"junctions": junctions, "total": total, "limit": limit, "offset": offset}


@router.get("/junctions/{junction_id}")
async def get_junction(
    junction_id: int, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        junction = await users.get_junction(junction_id)
    if not junction:
        raise HTTPException(status_code=404, detail="Junction not found")
    return {"junction": junction}


@router.put("/junctions/{junction_id}")
async def update_junction(
    junction_id: int,
    body: JunctionUpdate,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        junction = await users.update_junction(admin, junction_id, body.model_dump(exclude_unset=True))
    get_db_service().invalidate_junction_cache()
    return {"junction": junction}


@router.delete("/junctions/{junction_id}")
async def decommission_junction(
    junction_id: int, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    """Soft delete: history is kept and the junction stops receiving plans (B12)."""
    with service_errors():
        await users.decommission_junction(admin, junction_id)
    get_db_service().invalidate_junction_cache()
    return {"message": f"Junction {junction_id} decommissioned"}


# ── Users ────────────────────────────────────────────────────────────────────


@router.post("/users", response_model=UserDetailedResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreate, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    """Create a user and their junction grants in one call (F12)."""
    with service_errors():
        return await users.create_user_with_junctions(
            admin, username=body.username, password=body.password, full_name=body.full_name,
            role=body.role, email=body.email, junction_ids=body.junction_ids, access_level=body.access_level,
        )


@router.get("/users", response_model=UserListResponse)
async def list_users(
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=100),
    sort: str = Query("created_at", pattern="^(created_at|username|full_name|role|last_login)$"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        rows, total = await users.list_users(limit, offset, search, sort, order == "desc")
    return {"users": rows, "total": total, "page": offset // limit + 1, "page_size": limit}


@router.get("/users/{user_id}", response_model=UserDetailedResponse)
async def get_user(
    user_id: int, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        user = await users.get_user(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        user["junctions"] = await users.get_user_junction_records(user_id)
    return user


@router.put("/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    body: UserUpdate,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        return await users.update_user(admin, user_id, body.model_dump(exclude_unset=True))


@router.post("/users/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    body: AdminPasswordReset,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    """Set a temporary password; the user must change it at next sign-in (S12)."""
    with service_errors():
        await users.admin_set_password(admin, user_id, body.new_password, body.admin_password)
    return {"message": "Password reset. The user must choose a new one at next sign-in."}


@router.post("/users/{user_id}/reset-2fa")
async def reset_two_factor(
    user_id: int, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    """Recovery for a lost authenticator: the user re-enrols at next sign-in (S10)."""
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="Use your recovery codes to reset your own 2FA")
    with service_errors():
        if not await users.get_user(user_id):
            raise HTTPException(status_code=404, detail="User not found")
        await users.disable_totp(user_id, actor_id=admin["id"])
    return {"message": "2FA reset. The user will set it up again at next sign-in."}


@router.post("/users/{user_id}/revoke-sessions")
async def revoke_sessions(
    user_id: int, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        if not await users.get_user(user_id):
            raise HTTPException(status_code=404, detail="User not found")
        await users.revoke_all_sessions(user_id)
        await users.log_audit(admin["id"], "REVOKE_SESSIONS", f"user_{user_id}")
    return {"message": "All sessions revoked"}


# ── Junction grants ──────────────────────────────────────────────────────────


@router.get("/users/{user_id}/junctions", response_model=UserJunctionsResponse)
async def get_user_junction_access(
    user_id: int, admin: dict = Depends(require_admin), users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        if not await users.get_user(user_id):
            raise HTTPException(status_code=404, detail="User not found")
        return {"user_id": user_id, "junctions": await users.get_user_junction_records(user_id)}


@router.post("/users/{user_id}/junctions")
async def grant_junction_access(
    user_id: int,
    body: JunctionAccessCreate,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        rows = await users.grant_access(admin, user_id, [body.junction_id], body.access_level)
    return {"granted": rows}


@router.post("/users/{user_id}/junctions/bulk")
async def grant_bulk_junction_access(
    user_id: int,
    body: AdminBulkAccessGrant,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        rows = await users.grant_access(admin, user_id, body.junction_ids, body.access_level)
    return {"granted": rows}


@router.delete("/users/{user_id}/junctions/{junction_id}")
async def revoke_junction_access(
    user_id: int,
    junction_id: int,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        removed = await users.revoke_access(admin, user_id, [junction_id])
    if not removed:
        raise HTTPException(status_code=404, detail="User-junction access not found")
    return {"revoked": removed}


@router.post("/users/{user_id}/junctions/revoke-bulk")
async def revoke_bulk_junction_access(
    user_id: int,
    body: AdminBulkAccessRevoke,
    admin: dict = Depends(require_admin),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        removed = await users.revoke_access(admin, user_id, body.junction_ids)
    return {"revoked": removed, "not_found": sorted(set(body.junction_ids) - set(removed))}


# ── Audit log (F20) ──────────────────────────────────────────────────────────


@router.get("/audit-logs")
async def list_audit_logs(
    user_id: Optional[int] = None,
    junction_id: Optional[int] = None,
    action: Optional[str] = Query(None, max_length=64, pattern=r"^[A-Z0-9_]+$"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    admin: dict = Depends(require_admin),
) -> dict:
    def q(sb):
        query = sb.table("user_audit_logs").select(
            "id,user_id,junction_id,action,resource,details,ip_address,timestamp", count="exact"
        )
        if user_id is not None:
            query = query.eq("user_id", user_id)
        if junction_id is not None:
            query = query.eq("junction_id", junction_id)
        if action:
            query = query.eq("action", action)
        return query.order("timestamp", desc=True).range(offset, offset + limit - 1).execute()

    with service_errors():
        res = await db.run(q)
    return {"logs": res.data or [], "total": res.count or 0, "limit": limit, "offset": offset}
