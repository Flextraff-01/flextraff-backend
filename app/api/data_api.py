"""
Data API Endpoints
Read/write endpoints the admin panel previously served by querying Supabase
directly from the browser with the anon key. Every route here requires a valid
access token and enforces junction-level access on the server.
"""

import logging
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from supabase import Client, create_client

from app.middleware.auth_middleware import get_current_user, require_operator_or_admin
from config import settings

router = APIRouter(prefix="/api/v1/data", tags=["data"])
logger = logging.getLogger(__name__)

_supabase: Optional[Client] = None


def get_supabase() -> Client:
    """Lazily create the service-role client (server-side only)."""
    global _supabase
    if _supabase is None:
        if not (settings.SUPABASE_URL and settings.SUPABASE_SERVICE_KEY):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database is not configured",
            )
        _supabase = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_KEY)
    return _supabase


# ── Access helpers ───────────────────────────────────────────────────────────


def _is_admin(user: dict) -> bool:
    return str(user.get("role", "")).upper() == "ADMIN"


def accessible_junction_ids(user: dict, sb: Client) -> Optional[List[int]]:
    """Return the junction ids the user may see, or None meaning "all" (admins).

    Reads user_junctions on every call so revoked access takes effect immediately
    instead of waiting for the access token to expire.
    """
    if _is_admin(user):
        return None
    rows = sb.table("user_junctions").select("junction_id").eq("user_id", user["id"]).execute()
    return [r["junction_id"] for r in (rows.data or [])]


def _assert_junction_access(user: dict, sb: Client, junction_id: int) -> None:
    allowed = accessible_junction_ids(user, sb)
    if allowed is not None and junction_id not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You do not have access to junction {junction_id}",
        )


def _scope_query(query, user: dict, sb: Client, junction_id: Optional[int]):
    """Apply a junction filter: the requested one (if allowed) or all the user may see."""
    if junction_id is not None:
        _assert_junction_access(user, sb, junction_id)
        return query.eq("junction_id", junction_id), True
    allowed = accessible_junction_ids(user, sb)
    if allowed is None:
        return query, True
    if not allowed:
        return query, False  # caller returns an empty result
    return query.in_("junction_id", allowed), True


def _db_error(action: str, exc: Exception) -> HTTPException:
    logger.error(f"Error {action}: {exc}")
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to {action}"
    )


# ── Junctions ────────────────────────────────────────────────────────────────

JUNCTION_SUMMARY_FIELDS = "id,junction_name"
JUNCTION_FULL_FIELDS = (
    "id,junction_name,location,latitude,longitude,status,"
    "min_time,max_time,base_cycle_time,yellow_light_duration,created_at,updated_at"
)


@router.get("/junctions")
async def list_visible_junctions(
    detail: Literal["summary", "full"] = "summary",
    order: Literal["asc", "desc"] = "asc",
    user: dict = Depends(get_current_user),
    sb: Client = Depends(get_supabase),
) -> dict:
    """Junctions the caller can access (admins see all)."""
    try:
        fields = JUNCTION_FULL_FIELDS if detail == "full" else JUNCTION_SUMMARY_FIELDS
        query = sb.table("traffic_junctions").select(fields).order("id", desc=(order == "desc"))
        allowed = accessible_junction_ids(user, sb)
        if allowed is not None:
            if not allowed:
                return {"junctions": []}
            query = query.in_("id", allowed)
        return {"junctions": query.execute().data or []}
    except HTTPException:
        raise
    except Exception as e:
        raise _db_error("list junctions", e)


@router.get("/junctions/{junction_id}/latest-cycle")
async def latest_cycle(
    junction_id: int,
    user: dict = Depends(get_current_user),
    sb: Client = Depends(get_supabase),
) -> dict:
    """Most recent traffic cycle for a junction."""
    try:
        _assert_junction_access(user, sb, junction_id)
        rows = (
            sb.table("traffic_cycles")
            .select("*")
            .eq("junction_id", junction_id)
            .order("id", desc=True)
            .limit(1)
            .execute()
        )
        return {"cycle": rows.data[0] if rows.data else None}
    except HTTPException:
        raise
    except Exception as e:
        raise _db_error("fetch latest cycle", e)


# ── Vehicle detections ───────────────────────────────────────────────────────


@router.get("/detections")
async def list_detections(
    junction_id: Optional[int] = None,
    limit: int = Query(500, ge=1, le=1000),
    user: dict = Depends(get_current_user),
    sb: Client = Depends(get_supabase),
) -> dict:
    """Latest vehicle detections, newest first."""
    try:
        query = (
            sb.table("vehicle_detections")
            .select("id,junction_id,lane_number,vehicle_type,detection_timestamp")
            .order("detection_timestamp", desc=True)
            .limit(limit)
        )
        query, has_access = _scope_query(query, user, sb, junction_id)
        if not has_access:
            return {"detections": []}
        return {"detections": query.execute().data or []}
    except HTTPException:
        raise
    except Exception as e:
        raise _db_error("fetch detections", e)


# ── System logs ──────────────────────────────────────────────────────────────


@router.get("/logs")
async def list_logs(
    junction_id: Optional[int] = None,
    limit: int = Query(200, ge=1, le=1000),
    user: dict = Depends(get_current_user),
    sb: Client = Depends(get_supabase),
) -> dict:
    """Latest system logs, newest first."""
    try:
        query = (
            sb.table("system_logs")
            .select("id,junction_id,log_level,component,message,timestamp")
            .order("timestamp", desc=True)
            .limit(limit)
        )
        query, has_access = _scope_query(query, user, sb, junction_id)
        if not has_access:
            return {"logs": []}
        return {"logs": query.execute().data or []}
    except HTTPException:
        raise
    except Exception as e:
        raise _db_error("fetch logs", e)


# ── RFID scanners ────────────────────────────────────────────────────────────

SCANNER_FIELDS = (
    "id,junction_id,lane_number,scanner_mac_address,scanner_position,status,last_heartbeat"
)


class ScannerStatusUpdate(BaseModel):
    status: Literal["active", "inactive"]


@router.get("/scanners")
async def list_scanners(
    junction_id: Optional[int] = None,
    user: dict = Depends(get_current_user),
    sb: Client = Depends(get_supabase),
) -> dict:
    """RFID scanners on junctions the caller can access."""
    try:
        query = sb.table("rfid_scanners").select(SCANNER_FIELDS).order("id")
        query, has_access = _scope_query(query, user, sb, junction_id)
        if not has_access:
            return {"scanners": []}
        return {"scanners": query.execute().data or []}
    except HTTPException:
        raise
    except Exception as e:
        raise _db_error("list scanners", e)


@router.patch("/scanners/{scanner_id}/status")
async def update_scanner_status(
    scanner_id: int,
    body: ScannerStatusUpdate,
    user: dict = Depends(require_operator_or_admin),
    sb: Client = Depends(get_supabase),
) -> dict:
    """Enable or disable a scanner (operator/admin with access to its junction)."""
    try:
        existing = (
            sb.table("rfid_scanners").select("id,junction_id").eq("id", scanner_id).limit(1).execute()
        )
        if not existing.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Scanner not found")
        _assert_junction_access(user, sb, existing.data[0]["junction_id"])

        result = (
            sb.table("rfid_scanners")
            .update({"status": body.status})
            .eq("id", scanner_id)
            .execute()
        )
        return {"scanner": result.data[0] if result.data else None}
    except HTTPException:
        raise
    except Exception as e:
        raise _db_error("update scanner status", e)
