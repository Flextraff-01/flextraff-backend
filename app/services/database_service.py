"""
Traffic data access: junctions, cycles, lane readings, detections, system logs.

Read methods raise `db.DatabaseUnavailable` on failure instead of returning an
empty result, so an outage is reported as an outage rather than as "no traffic"
(A3). Only `log_event` swallows errors, because logging must never take down
the caller.
"""

import hashlib
import hmac
import logging
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any, Dict, List, Optional

from app import db
from config import settings

logger = logging.getLogger(__name__)

LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
LANE_NAMES = ["North", "South", "East", "West"]
JUNCTION_FIELDS = (
    "id,junction_name,location,status,min_time,max_time,base_cycle_time,"
    "yellow_light_duration,static_green_time"
)
DETECTION_DEDUPE_SECS = 30


def _now() -> datetime:
    return datetime.now(UTC)


def hash_vehicle_id(raw: str) -> str:
    """Keyed hash of a FASTag/EPC so raw identifiers are never stored (D12, O12)."""
    digest = hmac.new(settings.JWT_SECRET_KEY.encode(), raw.strip().upper().encode(), hashlib.sha256)
    return "h:" + digest.hexdigest()


class DatabaseService:
    def __init__(self) -> None:
        self._junction_cache: Dict[int, Dict[str, Any]] = {}
        self._junction_cache_at = 0.0

    # ── System logs ──────────────────────────────────────────────────────────

    async def log_event(
        self, message: str, *, level: str = "INFO", component: str = "backend",
        junction_id: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        level = level.upper() if level.upper() in LOG_LEVELS else "INFO"
        row = {
            "log_level": level, "component": component, "message": message[:2000],
            "junction_id": junction_id, "metadata": metadata,
        }
        try:
            await db.run(lambda sb: sb.table("system_logs").insert(row).execute())
        except Exception:
            logger.error("Failed to write system log: %s", message[:200])

    # Back-compat names used across the codebase
    async def log_system_event(self, message: str, log_level: str = "INFO", component: str = "backend",
                               junction_id: Optional[int] = None) -> None:
        await self.log_event(message, level=log_level, component=component, junction_id=junction_id)

    async def log_system_error(self, error_message: str, error_type: str = "SYSTEM_ERROR",
                               component: str = "backend", junction_id: Optional[int] = None,
                               metadata: Optional[Dict[str, Any]] = None) -> None:
        await self.log_event(f"{error_type}: {error_message}", level="ERROR", component=component,
                             junction_id=junction_id, metadata=metadata)

    # ── Junctions ────────────────────────────────────────────────────────────

    async def get_active_junctions(self, junction_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        def q(sb):
            query = sb.table("traffic_junctions").select(JUNCTION_FIELDS).eq("status", "active")
            if junction_ids is not None:
                query = query.in_("id", junction_ids)
            return query.order("junction_name").execute()

        return (await db.run(q)).data or []

    async def get_junction(self, junction_id: int) -> Optional[Dict[str, Any]]:
        res = await db.run(
            lambda sb: sb.table("traffic_junctions").select(JUNCTION_FIELDS).eq("id", junction_id).limit(1).execute()
        )
        return res.data[0] if res.data else None

    async def active_junction(self, junction_id: int, max_age: float = 60.0) -> Optional[Dict[str, Any]]:
        """Cached lookup used on the MQTT hot path; doubles as the junction allow-list (B3, M7)."""
        now = time.monotonic()
        if now - self._junction_cache_at > max_age:
            rows = await self.get_active_junctions()
            self._junction_cache = {r["id"]: r for r in rows}
            self._junction_cache_at = now
        return self._junction_cache.get(junction_id)

    def invalidate_junction_cache(self) -> None:
        self._junction_cache_at = 0.0

    # ── Signal configuration ─────────────────────────────────────────────────

    async def get_active_manual_config(self, junction_id: int) -> Optional[Dict[str, Any]]:
        """Manual override if on and not expired (M9)."""
        res = await db.run(
            lambda sb: sb.table("manual_signal_configs").select("*").eq("junction_id", junction_id)
            .eq("is_manual_mode", True).limit(1).execute()
        )
        if not res.data:
            return None
        row = res.data[0]
        expires = row.get("expires_at")
        if expires and datetime.fromisoformat(expires) <= _now():
            return None
        return row

    # ── Cycles and lane readings ─────────────────────────────────────────────

    async def record_cycle(
        self, *, junction_id: int, green_times: List[int], lane_counts: List[Optional[int]],
        yellow_time: int, cycle_time: int, status: str, min_time: int, max_time: int,
        algorithm_version: str, calc_ms: int, request_id: Optional[str],
    ) -> Optional[int]:
        counts = [c or 0 for c in lane_counts]
        row = {
            "junction_id": junction_id,
            "total_cycle_time": cycle_time,
            **{f"lane_{i + 1}_green_time": green_times[i] for i in range(4)},
            **{f"lane_{i + 1}_vehicle_count": counts[i] for i in range(4)},
            **{f"lane_{i + 1}_yellow_time": yellow_time for i in range(4)},
            "total_vehicles_detected": sum(counts),
            "algorithm_version": algorithm_version,
            "calculation_time_ms": calc_ms,
            "status": status,
            "min_lane_time": min_time,
            "max_lane_time": max_time,
            "request_id": request_id,
        }
        res = await db.run(lambda sb: sb.table("traffic_cycles").insert(row).execute())
        return res.data[0]["id"] if res.data else None

    async def record_lane_readings(
        self, *, junction_id: int, lane_counts: List[Optional[int]], cycle_id: Optional[int],
        request_id: Optional[str],
    ) -> None:
        ts = _now().isoformat()
        rows = [
            {
                "junction_id": junction_id, "cycle_id": cycle_id, "request_id": request_id,
                "lane_number": i + 1, "vehicle_count": c, "sensor_ok": c is not None, "reading_ts": ts,
            }
            for i, c in enumerate(lane_counts)
        ]
        await db.run(lambda sb: sb.table("lane_readings").insert(rows).execute())

    async def get_latest_lane_counts(self, junction_id: int, window_minutes: int = 5) -> List[Dict[str, Any]]:
        """Most recent reading per approach inside the window (A5: same source as the live pipeline)."""
        since = (_now() - timedelta(minutes=window_minutes)).isoformat()
        res = await db.run(
            lambda sb: sb.table("lane_readings").select("lane_number,vehicle_count,sensor_ok,reading_ts")
            .eq("junction_id", junction_id).gte("reading_ts", since)
            .order("reading_ts", desc=True).limit(40).execute()
        )
        latest: Dict[int, Dict[str, Any]] = {}
        for row in res.data or []:
            latest.setdefault(row["lane_number"], row)
        return [
            {
                "lane": LANE_NAMES[i - 1],
                "lane_number": i,
                "count": (latest.get(i) or {}).get("vehicle_count"),
                "sensor_ok": (latest.get(i) or {}).get("sensor_ok", False),
                "reading_ts": (latest.get(i) or {}).get("reading_ts"),
            }
            for i in range(1, 5)
        ]

    async def get_lane_totals(self, junction_ids: Optional[List[int]], since: datetime) -> List[Dict[str, Any]]:
        """Vehicles per (junction, lane) since a time, aggregated in SQL (A4)."""
        res = await db.run(
            lambda sb: sb.rpc("lane_reading_totals", {"p_junction_ids": junction_ids, "p_since": since.isoformat()})
            .execute()
        )
        return res.data or []

    async def get_daily_totals(self, day: date, junction_ids: Optional[List[int]] = None) -> Dict[int, int]:
        """Vehicles per junction for one local day (B15: IST boundaries, A11: one query)."""
        res = await db.run(
            lambda sb: sb.rpc(
                "daily_vehicle_totals",
                {"p_day": day.isoformat(), "p_tz": settings.REPORT_TIMEZONE, "p_junction_ids": junction_ids},
            ).execute()
        )
        return {r["junction_id"]: r["vehicles"] for r in res.data or []}

    async def get_latest_cycle(self, junction_id: int) -> Optional[Dict[str, Any]]:
        res = await db.run(
            lambda sb: sb.table("traffic_cycles").select("*").eq("junction_id", junction_id)
            .order("id", desc=True).limit(1).execute()
        )
        return res.data[0] if res.data else None

    async def get_recent_cycles(self, junction_id: int, limit: int) -> List[Dict[str, Any]]:
        res = await db.run(
            lambda sb: sb.table("traffic_cycles").select("*").eq("junction_id", junction_id)
            .order("id", desc=True).limit(limit).execute()
        )
        return res.data or []

    # ── Raw detections (REST device endpoint) ────────────────────────────────

    async def record_vehicle_detection(
        self, junction_id: int, lane_number: int, vehicle_id: str, vehicle_type: str,
    ) -> bool:
        """Store one detection; returns False if it was a duplicate within the dedupe window (D12)."""
        hashed = hash_vehicle_id(vehicle_id)
        since = (_now() - timedelta(seconds=DETECTION_DEDUPE_SECS)).isoformat()
        dup = await db.run(
            lambda sb: sb.table("vehicle_detections").select("id").eq("junction_id", junction_id)
            .eq("lane_number", lane_number).eq("fastag_id", hashed).gte("detection_timestamp", since)
            .limit(1).execute()
        )
        if dup.data:
            return False
        row = {
            "junction_id": junction_id, "lane_number": lane_number, "fastag_id": hashed,
            "vehicle_type": vehicle_type, "processing_status": "processed",
        }
        await db.run(lambda sb: sb.table("vehicle_detections").insert(row).execute())
        return True

    async def get_recent_detections(self, junction_id: int, limit: int) -> List[Dict[str, Any]]:
        res = await db.run(
            lambda sb: sb.table("vehicle_detections")
            .select("id,junction_id,lane_number,vehicle_type,detection_timestamp")
            .eq("junction_id", junction_id).order("detection_timestamp", desc=True).limit(limit).execute()
        )
        return res.data or []

    # ── Edge devices ─────────────────────────────────────────────────────────

    async def upsert_device_status(self, row: Dict[str, Any]) -> None:
        await db.run(
            lambda sb: sb.table("edge_devices").upsert(row, on_conflict="junction_id,approach").execute()
        )

    async def mark_device_offline(self, junction_id: int, approach: int) -> None:
        await db.run(
            lambda sb: sb.table("edge_devices").update({"online": False})
            .eq("junction_id", junction_id).eq("approach", approach).execute()
        )

    async def list_devices(self, junction_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        def q(sb):
            query = sb.table("edge_devices").select("*")
            if junction_ids is not None:
                query = query.in_("junction_id", junction_ids)
            return query.order("junction_id").order("approach").execute()

        return (await db.run(q)).data or []

    # ── Maintenance ──────────────────────────────────────────────────────────

    async def purge_old_data(self) -> Dict[str, Any]:
        res = await db.run(
            lambda sb: sb.rpc(
                "purge_old_data",
                {"p_log_days": settings.LOG_RETENTION_DAYS, "p_reading_days": settings.READINGS_RETENTION_DAYS},
            ).execute()
        )
        return res.data or {}

    async def health_check(self) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            await db.run(lambda sb: sb.table("traffic_junctions").select("id").limit(1).execute())
            return {"database_connected": True, "latency_ms": int((time.monotonic() - started) * 1000)}
        except Exception as exc:
            return {"database_connected": False, "error": type(exc).__name__}


_service: Optional[DatabaseService] = None


def get_db_service() -> DatabaseService:
    """Process-wide singleton (A10)."""
    global _service
    if _service is None:
        _service = DatabaseService()
    return _service
