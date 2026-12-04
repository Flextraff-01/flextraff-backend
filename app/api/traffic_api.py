"""
Traffic endpoints that used to live unversioned in main.py.

They are now under /api/v1/traffic and all require authentication (S6):
* user endpoints need a JWT and junction access;
* the device endpoint (/vehicle-detection) needs an X-Device-Key header.
The old unversioned paths are still mounted as deprecated aliases (O9).
"""

import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from app.api.errors import service_errors
from app.core.permissions import Role, accessible_junction_ids
from app.core.ratelimit import client_ip, device_limiter, enforce, public_limiter
from app.core.security import constant_time_equals
from app.middleware.auth_middleware import get_current_user, require_junction_access
from app.services.database_service import get_db_service
from app.services.traffic_calculator import TrafficCalculator
from config import settings

logger = logging.getLogger(__name__)


class LaneCountsRequest(BaseModel):
    lane_counts: List[int] = Field(..., min_length=4, max_length=4,
                                   description="Vehicle counts for [North, South, East, West]")
    junction_id: Optional[int] = Field(None, ge=1, description="Use this junction's timing limits")

    @field_validator("lane_counts")
    @classmethod
    def _bounded(cls, v: List[int]) -> List[int]:
        if any(c < 0 or c > 500 for c in v):
            raise ValueError("Lane counts must be between 0 and 500")
        return v


class TrafficCalculationResponse(BaseModel):
    green_times: List[int]
    cycle_time: int
    algorithm_info: Dict[str, Any]
    junction_id: Optional[int] = None


class VehicleDetectionRequest(BaseModel):
    junction_id: int = Field(..., ge=1)
    lane_number: int = Field(..., ge=1, le=4)
    fastag_id: str = Field(..., min_length=4, max_length=64, pattern=r"^[A-Za-z0-9]+$")
    vehicle_type: str = Field("car", pattern=r"^(car|truck|bus|bike|auto|other)$")


def require_device(x_device_key: Optional[str] = Header(None)) -> str:
    """Return the device id whose key matches the X-Device-Key header."""
    if x_device_key:
        for device_id, key in settings.DEVICE_API_KEYS.items():
            if constant_time_equals(key, x_device_key):
                return device_id
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Valid X-Device-Key required")


def calculator_for(junction: Optional[Dict[str, Any]]) -> TrafficCalculator:
    if not junction:
        return TrafficCalculator()
    return TrafficCalculator(
        min_time=junction.get("min_time") or 15,
        max_time=junction.get("max_time") or 90,
        base_cycle_time=junction.get("base_cycle_time") or 120,
        yellow_time=junction.get("yellow_light_duration") or 5,
        static_green_time=junction.get("static_green_time") or 25,
    )


def build_router(prefix: str, deprecated: bool = False) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["traffic"], deprecated=deprecated)

    @router.post("/calculate-timing", response_model=TrafficCalculationResponse)
    async def calculate_traffic_timing(
        request: Request, body: LaneCountsRequest, user: dict = Depends(get_current_user),
    ):
        """Pure calculation; no database writes (S6: no write amplification)."""
        enforce(public_limiter, f"calc:{user['id']}:{client_ip(request)}")
        junction = None
        if body.junction_id is not None:
            ids = await accessible_junction_ids(user)
            if ids is not None and body.junction_id not in ids:
                raise HTTPException(status_code=403, detail=f"You do not have access to junction {body.junction_id}")
            with service_errors():
                junction = await get_db_service().get_junction(body.junction_id)
        calc = calculator_for(junction)
        try:
            greens, cycle = calc.calculate_green_times(body.lane_counts)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return TrafficCalculationResponse(
            green_times=greens, cycle_time=cycle, algorithm_info=calc.get_algorithm_info(),
            junction_id=body.junction_id,
        )

    @router.post("/vehicle-detection", status_code=status.HTTP_202_ACCEPTED)
    async def log_vehicle_detection(body: VehicleDetectionRequest, device_id: str = Depends(require_device)):
        """Device endpoint. The raw tag id is hashed before storage; repeats within 30 s are dropped (D12)."""
        enforce(device_limiter, f"dev:{device_id}")
        with service_errors():
            dbs = get_db_service()
            if await dbs.active_junction(body.junction_id) is None:
                raise HTTPException(status_code=404, detail="Junction not found")
            stored = await dbs.record_vehicle_detection(
                body.junction_id, body.lane_number, body.fastag_id, body.vehicle_type
            )
        return {"status": "stored" if stored else "duplicate", "junction_id": body.junction_id,
                "lane": body.lane_number}

    @router.get("/junctions")
    async def get_junctions(user: dict = Depends(get_current_user)):
        with service_errors():
            ids = await accessible_junction_ids(user)
            junctions = [] if ids == [] else await get_db_service().get_active_junctions(ids)
        return {"junctions": junctions}

    @router.get("/junction/{junction_id}/status")
    async def get_junction_status(junction_id: int, user: dict = Depends(require_junction_access(Role.OBSERVER))):
        with service_errors():
            dbs = get_db_service()
            junction = await dbs.get_junction(junction_id)
            if not junction:
                raise HTTPException(status_code=404, detail="Junction not found")
            today = datetime.now(ZoneInfo(settings.REPORT_TIMEZONE)).date()
            return {
                "junction_id": junction_id,
                "junction_name": junction["junction_name"],
                "current_lane_counts": await dbs.get_latest_lane_counts(junction_id, 5),
                "latest_cycle": await dbs.get_latest_cycle(junction_id),
                "total_vehicles_today": (await dbs.get_daily_totals(today, [junction_id])).get(junction_id, 0),
            }

    @router.get("/junction/{junction_id}/live-timing")
    async def get_live_timing(
        junction_id: int,
        time_window: int = Query(5, ge=1, le=60),
        user: dict = Depends(require_junction_access(Role.OBSERVER)),
    ):
        """Timing the controller would get now, from the same lane readings the MQTT pipeline stores (A5)."""
        from app.services.mqtt_handler import compute_plan

        with service_errors():
            dbs = get_db_service()
            junction = await dbs.get_junction(junction_id)
            if not junction:
                raise HTTPException(status_code=404, detail="Junction not found")
            lanes = await dbs.get_latest_lane_counts(junction_id, time_window)
            manual = await dbs.get_active_manual_config(junction_id)
        counts = [lane["count"] for lane in lanes]
        plan = compute_plan(junction, counts, manual)
        return {
            "junction_id": junction_id,
            "current_lane_counts": counts,
            "mode": plan["mode"],
            "recommended_green_times": plan["green_times"],
            "yellow_time": plan["yellow_time"],
            "total_cycle_time": plan["cycle_time"],
            "time_window_minutes": time_window,
            "data_available": any(c is not None for c in counts),
            "algorithm_info": calculator_for(junction).get_algorithm_info(),
        }

    @router.get("/junction/{junction_id}/history")
    async def get_junction_history(
        junction_id: int,
        limit: int = Query(10, ge=1, le=200),
        user: dict = Depends(require_junction_access(Role.OBSERVER)),
    ):
        """Recent cycles and detections (A1: replaces a call to a method that never existed)."""
        with service_errors():
            dbs = get_db_service()
            cycles = await dbs.get_recent_cycles(junction_id, limit)
            detections = await dbs.get_recent_detections(junction_id, limit * 2)
        return {
            "junction_id": junction_id,
            "recent_cycles": cycles,
            "recent_detections": detections,
            "latest_cycle": cycles[0] if cycles else None,
            "total_records": len(cycles) + len(detections),
        }

    @router.get("/analytics/daily-summary")
    async def get_daily_summary(target_date: Optional[date] = None, user: dict = Depends(get_current_user)):
        """Vehicles per junction for one local day (IST by default), one SQL query (A11, B15)."""
        day = target_date or datetime.now(ZoneInfo(settings.REPORT_TIMEZONE)).date()
        with service_errors():
            ids = await accessible_junction_ids(user)
            if ids == []:
                return {"date": day.isoformat(), "timezone": settings.REPORT_TIMEZONE,
                        "junction_summaries": [], "total_vehicles": 0}
            dbs = get_db_service()
            junctions = await dbs.get_active_junctions(ids)
            totals = await dbs.get_daily_totals(day, ids)
        summary = [
            {"junction_id": j["id"], "junction_name": j["junction_name"], "total_vehicles": totals.get(j["id"], 0)}
            for j in junctions
        ]
        return {
            "date": day.isoformat(),
            "timezone": settings.REPORT_TIMEZONE,
            "junction_summaries": summary,
            "total_vehicles": sum(s["total_vehicles"] for s in summary),
        }

    return router


router = build_router("/api/v1/traffic")
legacy_router = build_router("", deprecated=True)
