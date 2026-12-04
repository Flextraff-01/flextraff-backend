"""
Signal control API: manual override and adaptive-mode parameters per junction.

These are the settings the MQTT plan responder reads (I3). Permissions follow
app.core.permissions: observers may read, operators with an OPERATOR grant on
the junction (and admins) may change them (S7).

Manual overrides always expire (M9) so a forgotten override cannot run for ever,
and every change is audited. A change applies at the next phase change of the
junction controller, i.e. within one phase rather than up to 30 s later.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from app import db
from app.api.errors import service_errors
from app.core.permissions import Role
from app.middleware.auth_middleware import require_junction_access
from app.services.database_service import get_db_service
from app.services.user_management_service import UserManagementService, get_user_service

router = APIRouter(prefix="/api/v1/controls", tags=["controls"])
logger = logging.getLogger(__name__)

MAX_MANUAL_CYCLE = 600


class ManualConfig(BaseModel):
    lane_1_green_time: int = Field(..., ge=5, le=180)
    lane_2_green_time: int = Field(..., ge=5, le=180)
    lane_3_green_time: int = Field(..., ge=5, le=180)
    lane_4_green_time: int = Field(..., ge=5, le=180)
    yellow_time: int = Field(5, ge=3, le=10)
    expires_in_minutes: int = Field(60, ge=5, le=24 * 60)

    @model_validator(mode="after")
    def _cycle_bound(self):
        greens = [self.lane_1_green_time, self.lane_2_green_time, self.lane_3_green_time, self.lane_4_green_time]
        if sum(greens) + 4 * self.yellow_time > MAX_MANUAL_CYCLE:
            raise ValueError(f"Cycle (greens + 4 x yellow) must not exceed {MAX_MANUAL_CYCLE} s")
        return self


class AutoConfig(BaseModel):
    min_lane_time: int = Field(15, ge=5, le=120)
    max_lane_time: int = Field(90, ge=10, le=180)
    base_cycle_time: Optional[int] = Field(None, ge=20, le=600)
    yellow_time: Optional[int] = Field(None, ge=3, le=10)
    static_green_time: Optional[int] = Field(None, ge=5, le=180)

    @model_validator(mode="after")
    def _consistent(self):
        if self.min_lane_time >= self.max_lane_time:
            raise ValueError("min_lane_time must be less than max_lane_time")
        if self.base_cycle_time is not None and self.base_cycle_time < 4 * self.min_lane_time:
            raise ValueError("base_cycle_time must be at least 4 x min_lane_time")
        if self.static_green_time is not None and not (
            self.min_lane_time <= self.static_green_time <= self.max_lane_time
        ):
            raise ValueError("static_green_time must be between min and max lane time")
        return self


def _now() -> datetime:
    return datetime.now(UTC)


async def _require_junction(junction_id: int) -> dict:
    junction = await get_db_service().get_junction(junction_id)
    if not junction or junction.get("status") == "decommissioned":
        raise HTTPException(status_code=404, detail="Junction not found")
    return junction


@router.get("/{junction_id}")
async def get_junction_config(junction_id: int, user: dict = Depends(require_junction_access(Role.OBSERVER))) -> dict:
    with service_errors():
        junction = await _require_junction(junction_id)
        manual = await db.run(
            lambda sb: sb.table("manual_signal_configs").select("*").eq("junction_id", junction_id).limit(1).execute()
        )
    manual_row = manual.data[0] if manual.data else None
    active = await get_db_service().get_active_manual_config(junction_id) if manual_row else None
    return {
        "junction_id": junction_id,
        "mode": "manual" if active else "automatic",
        "manual_config": manual_row,
        "auto_config": {
            k: junction.get(k) for k in
            ("id", "min_time", "max_time", "base_cycle_time", "yellow_light_duration", "static_green_time")
        },
    }


@router.post("/{junction_id}/manual")
async def set_manual_config(
    junction_id: int,
    config: ManualConfig,
    user: dict = Depends(require_junction_access(Role.OPERATOR)),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    expires_at = _now() + timedelta(minutes=config.expires_in_minutes)
    row = {
        "junction_id": junction_id,
        "is_manual_mode": True,
        "lane_1_green_time": config.lane_1_green_time,
        "lane_2_green_time": config.lane_2_green_time,
        "lane_3_green_time": config.lane_3_green_time,
        "lane_4_green_time": config.lane_4_green_time,
        "yellow_time": config.yellow_time,
        "expires_at": expires_at.isoformat(),
        "updated_by": user["id"],
        "updated_at": _now().isoformat(),
    }
    with service_errors():
        await _require_junction(junction_id)
        # Atomic upsert on the UNIQUE(junction_id) constraint (D2)
        await db.run(lambda sb: sb.table("manual_signal_configs").upsert(row, on_conflict="junction_id").execute())
        await users.log_audit(user["id"], "SET_MANUAL_OVERRIDE", f"junction_{junction_id}",
                              junction_id=junction_id, details=config.model_dump())
    return {"message": f"Manual override set for junction {junction_id}", "config": row}


@router.post("/{junction_id}/auto")
async def set_auto_config(
    junction_id: int,
    config: AutoConfig,
    user: dict = Depends(require_junction_access(Role.OPERATOR)),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    update = {"min_time": config.min_lane_time, "max_time": config.max_lane_time, "updated_at": _now().isoformat()}
    if config.base_cycle_time is not None:
        update["base_cycle_time"] = config.base_cycle_time
    if config.yellow_time is not None:
        update["yellow_light_duration"] = config.yellow_time
    if config.static_green_time is not None:
        update["static_green_time"] = config.static_green_time

    with service_errors():
        junction = await _require_junction(junction_id)
        base = update.get("base_cycle_time", junction.get("base_cycle_time") or 120)
        static = update.get("static_green_time", junction.get("static_green_time") or 25)
        if base < 4 * config.min_lane_time:
            update["base_cycle_time"] = 4 * config.min_lane_time
        update["static_green_time"] = min(max(static, config.min_lane_time), config.max_lane_time)

        await db.run(lambda sb: sb.table("traffic_junctions").update(update).eq("id", junction_id).execute())
        await db.run(
            lambda sb: sb.table("manual_signal_configs")
            .update({"is_manual_mode": False, "updated_by": user["id"], "updated_at": _now().isoformat()})
            .eq("junction_id", junction_id).execute()
        )
        await users.log_audit(user["id"], "SET_AUTO_MODE", f"junction_{junction_id}",
                              junction_id=junction_id, details={k: v for k, v in update.items() if k != "updated_at"})
    get_db_service().invalidate_junction_cache()
    return {"message": f"Automatic mode set for junction {junction_id}", "config": update}


@router.post("/{junction_id}/disable-manual")
async def disable_manual(
    junction_id: int,
    user: dict = Depends(require_junction_access(Role.OPERATOR)),
    users: UserManagementService = Depends(get_user_service),
) -> dict:
    with service_errors():
        await _require_junction(junction_id)
        res = await db.run(
            lambda sb: sb.table("manual_signal_configs")
            .update({"is_manual_mode": False, "updated_by": user["id"], "updated_at": _now().isoformat()})
            .eq("junction_id", junction_id).eq("is_manual_mode", True).execute()
        )
        if not res.data:
            raise HTTPException(status_code=404, detail="No active manual override for this junction")
        await users.log_audit(user["id"], "DISABLE_MANUAL_OVERRIDE", f"junction_{junction_id}", junction_id=junction_id)
    return {"message": f"Manual override disabled for junction {junction_id}"}
