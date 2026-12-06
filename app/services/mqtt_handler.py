"""
MQTT link between the cloud backend and the junction Pis (protocol v2).

One Raspberry Pi per approach (see app/services/mqtt_protocol.py and
docs/protocol/MQTT_PROTOCOL.md):

* When the last approach's yellow starts, every Pi of the junction sends its
  own signed queue count for the next cycle.
* The backend collects the junction's counts (all four, or whatever arrived
  within COLLECT_WINDOW_SECS; a missing approach gets the static green),
  computes the next cycle once, and sends each Pi only its own slot, signed and
  retained, in wall-clock time.
* A Pi without a schedule asks with next_cycle_start = null. If the junction
  is already cycling it gets its plans for that schedule again; otherwise a new
  cycle starts. Cycles never overlap.

Counts are combined in memory, so only one backend instance may have MQTT
enabled. After a restart, the retained plan topics tell it which cycles are
already scheduled.

Robustness
----------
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
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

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

HEARTBEAT_TIMEOUT_SECS = 90      # 3 missed 30 s heartbeats before a Pi counts as offline
COLLECT_WINDOW_SECS = 1.5        # wait this long for the other approaches' counts of a cycle
NEW_CYCLE_LEAD_SECS = 3.0        # a brand-new schedule starts this far ahead
MIN_LEAD_SECS = 1.0              # never schedule a cycle closer than this to now
MAX_LATE_SECS = 5.0              # a count for a cycle that started longer ago is rejected
MAX_LEAD_SECS = 120.0            # ... or for one this far in the future
LANE_NAMES = ["North", "South", "East", "West"]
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


def signing_key(junction_id: int, approach: Optional[int] = None) -> Optional[str]:
    """Per-Pi key ("<junction>:<approach>"), else per-junction key ("<junction>"), else the shared default."""
    keys = settings.MQTT_DEVICE_KEYS
    return (
        (keys.get(f"{junction_id}:{approach}") if approach is not None else None)
        or keys.get(str(junction_id))
        or settings.MQTT_SIGNING_KEY
        or None
    )


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


# ── Edge link ────────────────────────────────────────────────────────────────


class EdgeLink:
    def __init__(self) -> None:
        self.prefix = settings.MQTT_TOPIC_PREFIX
        self.connected = False
        self.last_plan_at: Dict[int, float] = {}
        self.devices: Dict[Tuple[int, int], Dict[str, Any]] = {}  # (junction, approach) -> {last_seen, online}
        # Scheduled cycles per junction: cycle_start -> {"end": float, "plans": {approach: signed plan}}.
        # Rebuilt from the retained plan topics after a restart.
        self.cycles: Dict[int, Dict[float, Dict[str, Any]]] = {}
        # Counts being collected for one cycle: (junction, cycle key) -> {"counts", "first", "task"}
        self.pending: Dict[Tuple[int, Any], Dict[str, Any]] = {}
        self._seen_requests: "OrderedDict[str, float]" = OrderedDict()
        self._limiter = SlidingWindowLimiter(limit=30, window=60, max_keys=5000)
        self._rejections: Dict[int, float] = {}
        self.stats = {"counts": 0, "plans": 0, "rejected": 0, "status": 0}

        config = MQTTConfig(
            host=settings.MQTT_BROKER,
            port=settings.MQTT_PORT,
            ssl=settings.MQTT_TLS,
            username=settings.MQTT_USERNAME,
            password=settings.MQTT_PASSWORD,
            keepalive=60,
            version=4,
        )
        # Fixed client id + persistent session so QoS 1 counts survive a restart
        self.mqtt = FastMQTT(config=config, client_id=settings.MQTT_CLIENT_ID, clean_session=False)
        self.mqtt.on_connect()(self._on_connect)
        self.mqtt.on_disconnect()(self._on_disconnect)
        self.mqtt.on_message()(self._on_message)

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        await self.mqtt.mqtt_startup()

    async def stop(self) -> None:
        for entry in list(self.pending.values()):
            if entry.get("task"):
                entry["task"].cancel()
        try:
            self._publish(f"{self.prefix}/backend/status", {"online": False, "ts": int(time.time())}, retain=True)
            await self.mqtt.mqtt_shutdown()
        except Exception:
            logger.warning("MQTT shutdown did not complete cleanly", exc_info=True)

    def _on_connect(self, client, flags, rc, properties) -> None:
        self.connected = True
        # Counts are combined per junction in memory, so exactly one backend
        # instance may subscribe to them (no shared subscription).
        client.subscribe(proto.topic(self.prefix, "+", "+", "count"), qos=1)
        client.subscribe(proto.topic(self.prefix, "+", "+", "status"), qos=1)
        # Our own retained plans: after a restart they tell us which cycles are already scheduled
        client.subscribe(proto.topic(self.prefix, "+", "+", "plan"), qos=1)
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
        junction_id, approach, kind = parsed
        try:
            if kind == "count":
                await self.handle_count(junction_id, approach, payload)
            elif kind == "status":
                await self.handle_status(junction_id, approach, payload)
            elif kind == "plan":
                self.remember_plan(junction_id, approach, payload)
        except db.DatabaseUnavailable:
            logger.error("Database unavailable while handling %s for junction %s", kind, junction_id)
        except Exception:
            logger.exception("Unhandled error on %s", topic)
        return 0

    def _reject(self, junction_id: int, reason: str) -> None:
        """Count and rate-limit rejection logs; never one DB write per bad message."""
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

    # ── schedule bookkeeping ────────────────────────────────────────────────

    def _live_cycles(self, junction_id: int, now: float) -> Dict[float, Dict[str, Any]]:
        cycles = self.cycles.setdefault(junction_id, {})
        for start in [s for s, c in cycles.items() if c["end"] <= now]:
            del cycles[start]
        return cycles

    def scheduled_until(self, junction_id: int, now: float) -> float:
        return max((c["end"] for c in self._live_cycles(junction_id, now).values()), default=0.0)

    def remember_plan(self, junction_id: int, approach: int, payload: bytes) -> None:
        """Record a retained plan we published earlier (seen again after a restart)."""
        data = self._decode(payload) if payload else None
        if not data or not proto.verify(data, signing_key(junction_id, approach)):
            return
        start, end = data.get("cycle_start"), data.get("expires_at")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end <= time.time():
            return
        entry = self._live_cycles(junction_id, time.time()).setdefault(float(start), {"end": float(end), "plans": {}})
        entry["plans"].setdefault(approach, data)

    def _resend(self, junction_id: int, approach: int, now: float) -> bool:
        """Send a Pi its plans for the running and upcoming cycles again. False if none exist."""
        cycles = self._live_cycles(junction_id, now)
        sent = False
        for start in sorted(cycles):
            plan = cycles[start]["plans"].get(approach)
            if plan:
                self._publish(proto.topic(self.prefix, junction_id, approach, "plan"), plan, retain=True)
                sent = True
        return sent

    # ── counts ──────────────────────────────────────────────────────────────

    async def handle_count(self, junction_id: int, approach: int, payload: bytes) -> Optional[str]:
        """Validate one Pi's count and add it to its junction's next cycle. Returns the outcome."""
        self.stats["counts"] += 1
        if not self._limiter.hit(f"count:{junction_id}:{approach}"):
            self._reject(junction_id, "rate limit")
            return None
        data = self._decode(payload)
        if data is None:
            self._reject(junction_id, "malformed JSON")
            return None
        try:
            req = proto.CountRequest.model_validate(data)
        except ValidationError as exc:
            self._reject(junction_id, f"invalid payload ({exc.error_count()} errors)")
            return None
        if req.junction_id != junction_id or req.approach != approach:
            self._reject(junction_id, "topic/payload junction or approach mismatch")
            return None
        if not proto.verify(data, signing_key(junction_id, approach)):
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
        if await dbs.active_junction(junction_id) is None:
            self._reject(junction_id, "unknown or inactive junction")
            return None

        now = time.time()
        cycles = self._live_cycles(junction_id, now)
        if req.next_cycle_start is None:
            # A Pi without a schedule (boot, missed plan). If the junction is already
            # cycling, it must join that schedule, never start a parallel one.
            if self._resend(junction_id, approach, now):
                return "resent"
            key: Any = "new"
        else:
            start = round(req.next_cycle_start, 3)
            if start in cycles or any(c.get("key") == start for c in cycles.values()):
                # Late or repeated count: this cycle is already planned (possibly shifted later)
                self._resend(junction_id, approach, now)
                return "resent"
            if not (now - MAX_LATE_SECS <= start <= now + MAX_LEAD_SECS):
                self._reject(junction_id, "next_cycle_start out of range")
                return None
            key = start

        entry = self.pending.get((junction_id, key))
        if entry is None:
            entry = {"counts": {}, "first": now}
            self.pending[(junction_id, key)] = entry
            entry["task"] = asyncio.create_task(self._finalize_later(junction_id, key))
        entry["counts"][approach] = req.count
        await manager.broadcast(
            {"type": "approach_count", "junction_id": junction_id, "approach": approach, "count": req.count,
             "timestamp": datetime.now(UTC).isoformat()},
            junction_id=junction_id,
        )
        if len(entry["counts"]) == proto.NUM_APPROACHES:
            entry["task"].cancel()
            await self.finalize(junction_id, key)
            return "planned"
        return "collecting"

    async def _finalize_later(self, junction_id: int, key: Any) -> None:
        await asyncio.sleep(COLLECT_WINDOW_SECS)
        try:
            await self.finalize(junction_id, key)
        except Exception:
            logger.exception("Could not plan the next cycle for junction %s", junction_id)

    async def finalize(self, junction_id: int, key: Any) -> Optional[Dict[int, Dict[str, Any]]]:
        """Compute the next cycle from the counts collected so far and send each Pi its slot."""
        entry = self.pending.pop((junction_id, key), None)
        if entry is None:
            return None
        lane_counts: List[Optional[int]] = [entry["counts"].get(a) for a in range(1, proto.NUM_APPROACHES + 1)]
        dbs = get_db_service()
        junction = await dbs.active_junction(junction_id)
        if junction is None:
            return None
        manual = await dbs.get_active_manual_config(junction_id)
        plan = compute_plan(junction, lane_counts, manual)

        now = time.time()
        # Never overlap a cycle that is already scheduled; leave time for delivery.
        wanted = now + NEW_CYCLE_LEAD_SECS if key == "new" else key
        start = max(wanted, self.scheduled_until(junction_id, now), now + MIN_LEAD_SECS)
        greens = [_clamp(g, proto.MIN_GREEN, proto.MAX_GREEN) for g in plan["green_times"]]
        yellow = _clamp(plan["yellow_time"], proto.MIN_YELLOW, proto.MAX_YELLOW)
        if greens != list(plan["green_times"]) or yellow != plan["yellow_time"]:
            logger.warning("Junction %s plan clamped to edge limits: %s -> %s", junction_id, plan["green_times"], greens)
        plans = proto.build_cycle_plans(
            junction_id=junction_id, mode=plan["mode"], green_times=greens, yellow_time=yellow,
            cycle_start=start, now=now,
        )
        signed = {a: proto.sign(p, signing_key(junction_id, a)) for a, p in plans.items()}
        for a, message in signed.items():
            self._publish(proto.topic(self.prefix, junction_id, a, "plan"), message, retain=True)
        first = signed[1]
        self._live_cycles(junction_id, now)[first["cycle_start"]] = {
            "end": first["expires_at"], "plans": signed, "key": key,
        }
        self.stats["plans"] += 1
        self.last_plan_at[junction_id] = now

        # Persist and broadcast after the plans are out, so DB latency never delays the Pis
        cycle_ref = f"c{junction_id}-{int(first['cycle_start'] * 1000)}"
        cycle_id = await dbs.record_cycle(
            junction_id=junction_id, green_times=greens, lane_counts=lane_counts,
            yellow_time=yellow, cycle_time=first["cycle_time"], status=plan["status"],
            min_time=plan["min_time"], max_time=plan["max_time"],
            algorithm_version=plan["algorithm_version"], calc_ms=plan["calc_ms"], request_id=cycle_ref,
        )
        await dbs.record_lane_readings(
            junction_id=junction_id, lane_counts=lane_counts, cycle_id=cycle_id, request_id=cycle_ref,
        )
        now_iso = datetime.now(UTC).isoformat()
        await manager.broadcast(
            {"type": "mqtt_car_counts", "junction_id": junction_id, "lane_counts": lane_counts,
             "timestamp": now_iso},
            junction_id=junction_id,
        )
        await manager.broadcast(
            {"type": "calculation_result", "junction_id": junction_id, "mode": plan["mode"],
             "green_times": greens, "cycle_time": first["cycle_time"], "cycle_start": first["cycle_start"],
             "timestamp": now_iso},
            junction_id=junction_id,
        )
        return signed

    # ── status ──────────────────────────────────────────────────────────────

    async def handle_status(self, junction_id: int, approach: int, payload: bytes) -> None:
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
        if (status.junction_id, status.approach) != (junction_id, approach) or not proto.verify(
                data, signing_key(junction_id, approach)):
            self._reject(junction_id, "bad status signature")
            return
        dbs = get_db_service()
        if await dbs.active_junction(junction_id) is None:
            self._reject(junction_id, "status for unknown junction")
            return

        key = (junction_id, approach)
        previous = self.devices.get(key, {})
        self.devices[key] = {"last_seen": time.time(), "online": status.online, "fault": previous.get("fault")}
        await dbs.upsert_device_status({
            "junction_id": junction_id, "approach": approach, "device_id": status.device_id,
            "firmware_version": status.firmware, "online": status.online, "controller_state": status.state,
            "signal": status.signal, "reader_connected": status.reader_connected,
            "readers_ok": int(bool(status.reader_connected)), "clock_synced": status.clock_synced,
            "lamp_fault": status.lamp_fault, "fault": status.fault, "last_seen": datetime.now(UTC).isoformat(),
            "last_status": status.model_dump(exclude={"sig"}),
        })

        # Alert only on transitions
        where = f"approach {approach} ({LANE_NAMES[approach - 1]})"
        if previous.get("online") != status.online:
            level = "INFO" if status.online else "WARNING"
            await dbs.log_event(f"Pi for {where} {'online' if status.online else 'OFFLINE'}",
                                level=level, component="edge", junction_id=junction_id)
        faulty = status.lamp_fault or status.state in {"FAULT", "CLOCK_UNSYNCED"}
        if faulty and not previous.get("fault"):
            logger.critical("Junction %s %s signal fault: state=%s lamp_fault=%s fault=%s",
                            junction_id, where, status.state, status.lamp_fault, status.fault)
            await dbs.log_event(
                f"SIGNAL FAULT on {where}: state={status.state} lamp_fault={status.lamp_fault} fault={status.fault}",
                level="CRITICAL", component="edge", junction_id=junction_id,
            )
        self.devices[key]["fault"] = faulty
        await manager.broadcast({"type": "device_status", **status.model_dump(exclude={"sig"})},
                                junction_id=junction_id)

    # ── background loops ─────────────────────────────────────────────────────

    async def watchdog_once(self) -> None:
        now = time.time()
        dbs = get_db_service()
        for (junction_id, approach), dev in list(self.devices.items()):  # copy: handlers may add entries
            if dev.get("online") and now - dev["last_seen"] > HEARTBEAT_TIMEOUT_SECS:
                dev["online"] = False
                await dbs.mark_device_offline(junction_id, approach)
                await dbs.log_event(
                    f"No heartbeat for {int(now - dev['last_seen'])}s from the Pi for approach {approach}; "
                    "considered offline (its approach holds red without a schedule)",
                    level="WARNING", component="watchdog", junction_id=junction_id,
                )

    def health(self) -> Dict[str, Any]:
        now = time.time()
        return {
            "connected": self.connected,
            "topic_prefix": self.prefix,
            "devices_online": sum(1 for d in self.devices.values() if d.get("online")),
            "devices_known": len(self.devices),
            "last_plan_age_s": {str(j): int(now - t) for j, t in self.last_plan_at.items()},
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
