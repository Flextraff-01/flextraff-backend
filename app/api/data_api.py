"""
Read endpoints for the admin panel. Every route requires a valid access token
and is scoped to the junctions the caller may see (F1, F2, S7).
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app import db
from app.api.errors import service_errors
from app.core.permissions import Role, accessible_junction_ids, effective_level
from app.middleware.auth_middleware import get_current_user, require_junction_access
from app.services.database_service import get_db_service

router = APIRouter(prefix="/api/v1/data", tags=["data"])
logger = logging.getLogger(__name__)

JUNCTION_SUMMARY_FIELDS = "id,junction_name"
JUNCTION_FULL_FIELDS = (
    "id,junction_name,location,description,latitude,longitude,status,"
    "min_time,max_time,base_cycle_time,yellow_light_duration,static_green_time,created_at,updated_at"
)
SCANNER_FIELDS = "id,junction_id,lane_number,scanner_mac_address,scanner_position,status,last_heartbeat"


async def _scope(user: dict, junction_id: Optional[int]) -> Optional[List[int]]:
    """Junction ids to filter on. None = no filter (admin, all junctions). [] = nothing visible."""
    if junction_id is not None:
        if await effective_level(user, junction_id) is None:
            raise HTTPException(status_code=403, detail=f"You do not have access to junction {junction_id}")
        return [junction_id]
    return await accessible_junction_ids(user)


def _apply(query: Any, column: str, ids: Optional[List[int]]) -> Any:
    return query if ids is None else query.in_(column, ids)


# ── Junctions ────────────────────────────────────────────────────────────────


@router.get("/junctions")
async def list_visible_junctions(
    detail: Literal["summary", "full"] = "summary",
    order: Literal["asc", "desc"] = "asc",
    user: dict = Depends(get_current_user),
) -> dict:
    with service_errors():
        ids = await _scope(user, None)
        if ids == []:
            return {"junctions": []}
        fields = JUNCTION_FULL_FIELDS if detail == "full" else JUNCTION_SUMMARY_FIELDS
        res = await db.run(lambda sb: _apply(
            sb.table("traffic_junctions").select(fields).neq("status", "decommissioned"), "id", ids
        ).order("id", desc=(order == "desc")).execute())
    return {"junctions": res.data or []}


@router.get("/junctions/{junction_id}/latest-cycle")
async def latest_cycle(junction_id: int, user: dict = Depends(require_junction_access(Role.OBSERVER))) -> dict:
    with service_errors():
        return {"cycle": await get_db_service().get_latest_cycle(junction_id)}


@router.get("/junctions/{junction_id}/cycles")
async def recent_cycles(
    junction_id: int,
    limit: int = Query(50, ge=1, le=500),
    user: dict = Depends(require_junction_access(Role.OBSERVER)),
) -> dict:
    with service_errors():
        return {"cycles": await get_db_service().get_recent_cycles(junction_id, limit)}


@router.get("/lane-summary")
async def lane_summary(
    junction_id: Optional[int] = None,
    minutes: int = Query(60, ge=1, le=7 * 24 * 60),
    user: dict = Depends(get_current_user),
) -> dict:
    """Vehicles per approach over a time window, aggregated in SQL (F9, A4)."""
    since = datetime.now(UTC) - timedelta(minutes=minutes)
    with service_errors():
        ids = await _scope(user, junction_id)
        rows = [] if ids == [] else await get_db_service().get_lane_totals(ids, since)
    lanes = {i: 0 for i in range(1, 5)}
    readings = 0
    for r in rows:
        lanes[r["lane_number"]] += r["vehicles"]
        readings += r["readings"]
    return {
        "since": since.isoformat(),
        "minutes": minutes,
        "junction_id": junction_id,
        "lanes": [{"lane_number": n, "vehicles": v} for n, v in lanes.items()],
        "readings": readings,
    }


# ── Detections and logs ──────────────────────────────────────────────────────


@router.get("/detections")
async def list_detections(
    junction_id: Optional[int] = None,
    limit: int = Query(100, ge=1, le=1000),
    user: dict = Depends(get_current_user),
) -> dict:
    with service_errors():
        ids = await _scope(user, junction_id)
        if ids == []:
            return {"detections": []}
        res = await db.run(lambda sb: _apply(
            sb.table("vehicle_detections").select("id,junction_id,lane_number,vehicle_type,detection_timestamp"),
            "junction_id", ids,
        ).order("detection_timestamp", desc=True).limit(limit).execute())
    return {"detections": res.data or []}


@router.get("/logs")
async def list_logs(
    junction_id: Optional[int] = None,
    level: Optional[Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]] = None,
    before_id: Optional[int] = Query(None, ge=1, description="Keyset pagination: rows older than this id"),
    limit: int = Query(100, ge=1, le=500),
    user: dict = Depends(get_current_user),
) -> dict:
    def q(sb, ids):
        query = _apply(sb.table("system_logs").select("id,junction_id,log_level,component,message,timestamp"),
                       "junction_id", ids)
        if level:
            query = query.eq("log_level", level)
        if before_id:
            query = query.lt("id", before_id)
        return query.order("id", desc=True).limit(limit).execute()

    with service_errors():
        ids = await _scope(user, junction_id)
        if ids == []:
            return {"logs": [], "next_before_id": None}
        res = await db.run(lambda sb: q(sb, ids))
    rows = res.data or []
    return {"logs": rows, "next_before_id": rows[-1]["id"] if len(rows) == limit else None}


# ── Scanners and edge devices ────────────────────────────────────────────────


class ScannerStatusUpdate(BaseModel):
    status: Literal["active", "inactive"]


@router.get("/scanners")
async def list_scanners(junction_id: Optional[int] = None, user: dict = Depends(get_current_user)) -> dict:
    with service_errors():
        ids = await _scope(user, junction_id)
        if ids == []:
            return {"scanners": []}
        res = await db.run(
            lambda sb: _apply(sb.table("rfid_scanners").select(SCANNER_FIELDS), "junction_id", ids).order("id").execute()
        )
    return {"scanners": res.data or []}


@router.patch("/scanners/{scanner_id}/status")
async def update_scanner_status(
    scanner_id: int, body: ScannerStatusUpdate, user: dict = Depends(get_current_user),
) -> dict:
    """Operators with an OPERATOR grant on the scanner's junction, or admins."""
    with service_errors():
        existing = await db.run(
            lambda sb: sb.table("rfid_scanners").select("id,junction_id").eq("id", scanner_id).limit(1).execute()
        )
        if not existing.data:
            raise HTTPException(status_code=404, detail="Scanner not found")
        level = await effective_level(user, existing.data[0]["junction_id"])
        if level is None or level < Role.OPERATOR:
            raise HTTPException(status_code=403, detail="Operator access to this junction is required")
        res = await db.run(
            lambda sb: sb.table("rfid_scanners").update({"status": body.status}).eq("id", scanner_id).execute()
        )
    return {"scanner": res.data[0] if res.data else None}


@router.get("/devices")
async def list_devices(user: dict = Depends(get_current_user)) -> dict:
    """Heartbeat status of each junction controller (E18)."""
    with service_errors():
        ids = await _scope(user, None)
        devices = [] if ids == [] else await get_db_service().list_devices(ids)
    return {"devices": devices}
