"""
MQTT link between the cloud backend and the junction edge controllers.

Protocol v1 (see app/services/mqtt_protocol.py and docs/protocol/MQTT_PROTOCOL.md):

* The edge controller owns the signal phases. At every phase change it sends a
  signed plan request with the current queue snapshot per approach.
* The backend answers with a signed, retained plan for that junction. There is
  no independent 30 s conductor any more, so plans are never out of step with
  the cycle (M3, M15, B4) and a rebooted controller gets the last plan straight
  away from the retained message (M8).
* With a shared subscription several backend instances can run side by side and
  each request is answered exactly once (M7).

Robustness (B1, B2, B3)
-----------------------
* Junction ids must exist and be active (allow-list), payloads are validated
  with Pydantic, counts are bounded, signatures and timestamps are checked and
  request ids de-duplicated. Rejected messages are counted and logged at most
  once a minute per junction, never written to the database one by one.
* Background loops run under a supervisor that restarts them and keeps task
  references so they are cancelled cleanly on shutdown.
"""

import asyncio
import json
import logging
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from fastapi_mqtt import FastMQTT, MQTTConfig
from pydantic import ValidationError

from app import db
from app.core.ratelimit import SlidingWindowLimiter
from app.services import mqtt_protocol as proto
from app.services.database_service import get_db_service
from app.services.traffic_calculator import ALGORITHM_VERSION, TrafficCalculator
from app.websocket.ws_broadcast import manager
from config import settings

logger = logging.getLogger(__name__)

HEARTBEAT_TIMEOUT_SECS = 90      # 3 missed 30 s heartbeats before a device counts as offline (M11)
WATCHDOG_INTERVAL_SECS = 30
MAINTENANCE_INTERVAL_SECS = 3600


# ── Plan computation (pure, unit-tested) ─────────────────────────────────────


def compute_plan(
    junction: Dict[str, Any],
    lane_counts: List[Optional[int]],
    manual: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Decide the plan for one junction from its config, the counts and any manual override."""
    calc = TrafficCalculator(
        min_time=junction.get("min_time") or 15,
        max_time=junction.get("max_time") or 90,
        base_cycle_time=junction.get("base_cycle_time") or 120,
        yellow_time=junction.get("yellow_light_duration") or 5,
        static_green_time=junction.get("static_green_time") or 25,
    )
    fallback_green, _ = calc.fallback_plan()
    started = time.perf_counter()

    if manual:
        greens = [int(manual[f"lane_{i}_green_time"]) for i in range(1, 5)]
        yellow = int(manual.get("yellow_time") or calc.yellow_time)
        mode, status = "manual", "manual"
        cycle_time = sum(greens) + 4 * yellow
    elif all(c is None for c in lane_counts):
        greens, cycle_time = calc.fallback_plan()
        yellow = calc.yellow_time
        mode, status = "fallback", "fallback"
    else:
        # Approaches with a dead sensor run the junction's static green; the rest
        # are allocated around them so the totals stay consistent (M5).
        fixed = {i: calc.static_green_time for i, c in enumerate(lane_counts) if c is None}
        counts = [c if c is not None else 0 for c in lane_counts]
        greens, cycle_time = calc.calculate_green_times(counts, fixed_lanes=fixed)
        yellow = calc.yellow_time
        mode, status = "adaptive", "active"

    return {
        "mode": mode,
        "status": status,
        "green_times": greens,
        "yellow_time": yellow,
        "cycle_time": cycle_time,
        "fallback_green": fallback_green,
        "min_time": calc.min_time,
        "max_time": calc.max_time,
        "calc_ms": int((time.perf_counter() - started) * 1000),
        "algorithm_version": "manual" if mode == "manual" else ALGORITHM_VERSION,
    }


def signing_key(junction_id: int) -> Optional[str]:
    return settings.MQTT_DEVICE_KEYS.get(str(junction_id)) or settings.MQTT_SIGNING_KEY or None


# ── Edge link ────────────────────────────────────────────────────────────────


class EdgeLink:
    def __init__(self) -> None:
        self.prefix = settings.MQTT_TOPIC_PREFIX
        self.connected = False
        self.last_request_at: Dict[int, float] = {}
        self.devices: Dict[int, Dict[str, Any]] = {}  # junction_id -> {last_seen, online, ...}
        self._seen_requests: "OrderedDict[str, float]" = OrderedDict()
        self._limiter = SlidingWindowLimiter(limit=30, window=60, max_keys=5000)
        self._rejections: Dict[int, float] = {}
        self.stats = {"requests": 0, "plans": 0, "rejected": 0, "status": 0}

        config = MQTTConfig(
            host=settings.MQTT_BROKER,
            port=settings.MQTT_PORT,
            ssl=settings.MQTT_TLS,
            username=settings.MQTT_USERNAME,
            password=settings.MQTT_PASSWORD,
            keepalive=60,
            version=4,
        )
        # Fixed client id + persistent session so QoS 1 requests survive a restart (M8)
        self.mqtt = FastMQTT(config=config, client_id=settings.MQTT_CLIENT_ID, clean_session=False)
        self.mqtt.on_connect()(self._on_connect)
        self.mqtt.on_disconnect()(self._on_disconnect)
        self.mqtt.on_message()(self._on_message)

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        await self.mqtt.mqtt_startup()

    async def stop(self) -> None:
        try:
            self._publish(f"{self.prefix}/backend/status", {"online": False, "ts": int(time.time())}, retain=True)
            await self.mqtt.mqtt_shutdown()
        except Exception:
            logger.warning("MQTT shutdown did not complete cleanly", exc_info=True)

    def _on_connect(self, client, flags, rc, properties) -> None:
        self.connected = True
        request_topic = proto.topic(self.prefix, "+", "request")
        if settings.MQTT_SHARED_GROUP:
            request_topic = f"$share/{settings.MQTT_SHARED_GROUP}/{request_topic}"
        client.subscribe(request_topic, qos=1)
        client.subscribe(proto.topic(self.prefix, "+", "status"), qos=1)
        self._publish(f"{self.prefix}/backend/status", {"online": True, "ts": int(time.time())}, retain=True)
        logger.info("MQTT connected to %s:%s, prefix=%s", settings.MQTT_BROKER, settings.MQTT_PORT, self.prefix)

    def _on_disconnect(self, client, packet, exc=None) -> None:
        self.connected = False
        logger.warning("MQTT disconnected from broker")

    def _publish(self, topic: str, message: Dict[str, Any], retain: bool = False) -> None:
        self.mqtt.client.publish(topic, json.dumps(message, separators=(",", ":")), qos=1, retain=retain)

    # ── inbound ──────────────────────────────────────────────────────────────

    async def _on_message(self, client, topic: str, payload: bytes, qos, properties) -> int:
        parsed = proto.parse_topic(self.prefix, topic)
        if not parsed:
            return 0
        junction_id, kind = parsed
        try:
            if kind == "request":
                await self.handle_request(junction_id, payload)
            elif kind == "status":
                await self.handle_status(junction_id, payload)
        except db.DatabaseUnavailable:
            logger.error("Database unavailable while handling %s for junction %s", kind, junction_id)
        except Exception:
            logger.exception("Unhandled error on %s", topic)
        return 0

    def _reject(self, junction_id: int, reason: str) -> None:
        """Count and rate-limit rejection logs; never one DB write per bad message (B3)."""
        self.stats["rejected"] += 1
        now = time.monotonic()
        if now - self._rejections.get(junction_id, 0) > 60:
            self._rejections[junction_id] = now
            logger.warning("Rejected MQTT message for junction %s: %s", junction_id, reason)

    def _decode(self, payload: bytes) -> Optional[Dict[str, Any]]:
        if len(payload) > 4096:
            return None
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    async def handle_request(self, junction_id: int, payload: bytes) -> Optional[Dict[str, Any]]:
        self.stats["requests"] += 1
        if not self._limiter.hit(f"req:{junction_id}"):
            self._reject(junction_id, "rate limit")
            return None
        data = self._decode(payload)
        if data is None:
            self._reject(junction_id, "malformed JSON")
            return None
        try:
            req = proto.PlanRequest.model_validate(data)
        except ValidationError as exc:
            self._reject(junction_id, f"invalid payload ({exc.error_count()} errors)")
            return None
        if req.junction_id != junction_id:
            self._reject(junction_id, "topic/payload junction mismatch")
            return None
        if not proto.verify(data, signing_key(junction_id)):
            self._reject(junction_id, "bad signature")
            return None
        if not req.is_fresh():
            self._reject(junction_id, "stale timestamp")
            return None
        if req.request_id in self._seen_requests:
            self._reject(junction_id, "replayed request id")
            return None
        self._seen_requests[req.request_id] = time.monotonic()
        while len(self._seen_requests) > 10_000:
            self._seen_requests.popitem(last=False)

        dbs = get_db_service()
        junction = await dbs.active_junction(junction_id)
        if junction is None:
            self._reject(junction_id, "unknown or inactive junction")
            return None

        manual = await dbs.get_active_manual_config(junction_id)
        plan = compute_plan(junction, req.lane_counts, manual)
        message = proto.build_plan(
            junction_id=junction_id, request_id=req.request_id, mode=plan["mode"],
            green_times=plan["green_times"], yellow_time=plan["yellow_time"],
            fallback_green=plan["fallback_green"],
        )
        self._publish(proto.topic(self.prefix, junction_id, "plan"), proto.sign(message, signing_key(junction_id)),
                      retain=True)
        self.stats["plans"] += 1
        self.last_request_at[junction_id] = time.time()

        # Persist and broadcast after the plan is out, so DB latency never delays the edge
        cycle_id = await dbs.record_cycle(
            junction_id=junction_id, green_times=plan["green_times"], lane_counts=req.lane_counts,
            yellow_time=plan["yellow_time"], cycle_time=plan["cycle_time"], status=plan["status"],
            min_time=plan["min_time"], max_time=plan["max_time"],
            algorithm_version=plan["algorithm_version"], calc_ms=plan["calc_ms"], request_id=req.request_id,
        )
        await dbs.record_lane_readings(
            junction_id=junction_id, lane_counts=req.lane_counts, cycle_id=cycle_id, request_id=req.request_id,
        )
        now_iso = datetime.now(UTC).isoformat()
        await manager.broadcast(
            {"type": "mqtt_car_counts", "junction_id": junction_id, "lane_counts": req.lane_counts,
             "timestamp": now_iso},
            junction_id=junction_id,
        )
        await manager.broadcast(
            {"type": "calculation_result", "junction_id": junction_id, "mode": plan["mode"],
             "green_times": plan["green_times"], "cycle_time": plan["cycle_time"], "timestamp": now_iso},
            junction_id=junction_id,
        )
        return message

    async def handle_status(self, junction_id: int, payload: bytes) -> None:
        self.stats["status"] += 1
        if not payload:
            return  # retained message cleared
        data = self._decode(payload)
        if data is None:
            self._reject(junction_id, "malformed status")
            return
        try:
            status = proto.DeviceStatus.model_validate(data)
        except ValidationError:
            self._reject(junction_id, "invalid status")
            return
        if status.junction_id != junction_id or not proto.verify(data, signing_key(junction_id)):
            self._reject(junction_id, "bad status signature")
            return
        dbs = get_db_service()
        if await dbs.active_junction(junction_id) is None:
            self._reject(junction_id, "status for unknown junction")
            return

        previous = self.devices.get(junction_id, {})
        self.devices[junction_id] = {"last_seen": time.time(), "online": status.online}
        readers_ok = sum(1 for r in status.readers if r.connected)
        await dbs.upsert_device_status({
            "junction_id": junction_id, "device_id": status.device_id, "firmware_version": status.firmware,
            "online": status.online, "controller_state": status.state, "readers_ok": readers_ok,
            "lamp_fault": status.lamp_fault, "last_seen": datetime.now(UTC).isoformat(),
            "last_status": status.model_dump(exclude={"sig"}),
        })

        # Alert only on transitions (M11 hysteresis, M14 fault classes)
        if previous.get("online") != status.online:
            level = "INFO" if status.online else "WARNING"
            await dbs.log_event(f"Edge controller {'online' if status.online else 'OFFLINE'}",
                                level=level, component="edge", junction_id=junction_id)
        if status.lamp_fault or status.conflict or status.state in {"FLASH", "ALL_RED"}:
            if not previous.get("fault"):
                logger.critical("Junction %s signal fault: state=%s lamp_fault=%s conflict=%s",
                                junction_id, status.state, status.lamp_fault, status.conflict)
                await dbs.log_event(
                    f"SIGNAL FAULT state={status.state} lamp_fault={status.lamp_fault} conflict={status.conflict}",
                    level="CRITICAL", component="edge", junction_id=junction_id,
                )
            self.devices[junction_id]["fault"] = True
        await manager.broadcast({"type": "device_status", "junction_id": junction_id,
                                 **status.model_dump(exclude={"sig"})}, junction_id=junction_id)

    # ── background loops ─────────────────────────────────────────────────────

    async def watchdog_once(self) -> None:
        now = time.time()
        dbs = get_db_service()
        for junction_id, dev in list(self.devices.items()):  # copy: handlers may add entries (B1)
            if dev.get("online") and now - dev["last_seen"] > HEARTBEAT_TIMEOUT_SECS:
                dev["online"] = False
                await dbs.mark_device_offline(junction_id)
                await dbs.log_event(
                    f"No heartbeat for {int(now - dev['last_seen'])}s; controller considered offline "
                    "(it keeps running its local fallback plan)",
                    level="WARNING", component="watchdog", junction_id=junction_id,
                )

    def health(self) -> Dict[str, Any]:
        now = time.time()
        return {
            "connected": self.connected,
            "topic_prefix": self.prefix,
            "devices_online": sum(1 for d in self.devices.values() if d.get("online")),
            "devices_known": len(self.devices),
            "last_plan_age_s": {
                str(j): int(now - t) for j, t in self.last_request_at.items()
            },
            "stats": dict(self.stats),
        }


async def maintenance_once() -> None:
    from app.services.user_management_service import get_user_service

    await get_user_service().purge_expired_sessions()
    result = await get_db_service().purge_old_data()
    logger.info("Retention purge: %s", result)


# ── Task supervision (B1, B2) ────────────────────────────────────────────────


class TaskSupervisor:
    def __init__(self) -> None:
        self.tasks: Set[asyncio.Task] = set()
        self.last_tick: Dict[str, float] = {}

    def every(self, name: str, interval: float, fn: Callable[[], Awaitable[None]]) -> None:
        async def loop() -> None:
            backoff = 1.0
            while True:
                try:
                    await fn()
                    self.last_tick[name] = time.time()
                    backoff = 1.0
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Background task %s failed; restarting in %.0fs", name, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 300)

        task = asyncio.create_task(loop(), name=name)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def stop(self) -> None:
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def health(self) -> Dict[str, Any]:
        now = time.time()
        return {
            "running": sorted(t.get_name() for t in self.tasks if not t.done()),
            "last_tick_age_s": {k: int(now - v) for k, v in self.last_tick.items()},
        }


_link: Optional[EdgeLink] = None


def get_edge_link() -> EdgeLink:
    global _link
    if _link is None:
        _link = EdgeLink()
    return _link
