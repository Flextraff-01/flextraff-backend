"""
FlexTraff edge <-> cloud MQTT protocol, version 2.

One Raspberry Pi per approach (North, South, East, West = 1..4). The full spec
is docs/protocol/MQTT_PROTOCOL.md; the Pi repository carries a byte-for-byte
compatible implementation of the signing rules below. Summary:

  {prefix}/junction/{j}/approach/{a}/count    Pi -> cloud  QoS 1, not retained
  {prefix}/junction/{j}/approach/{a}/plan     cloud -> Pi  QoS 1, retained
  {prefix}/junction/{j}/approach/{a}/status   Pi -> cloud  QoS 1, retained, also the Pi's LWT

Every Pi sends its own queue count when the last approach's yellow starts. The
backend combines the four counts of the junction, computes the next cycle and
sends each Pi only its own slot in it, in wall-clock time.

Every message carries `sig` = hex HMAC-SHA256 over the canonical JSON of the
message without `sig` (keys sorted, no whitespace, UTF-8).
"""

import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

PROTOCOL_VERSION = 2
NUM_APPROACHES = 4
MAX_LANE_COUNT = 500          # a physical approach cannot queue more than this
MAX_CLOCK_SKEW_SECS = 120     # counts older/newer than this are rejected (replay)
ALL_RED_SECS = 2              # clearance between approaches
MIN_GREEN, MAX_GREEN = 5, 180  # limits the Pi enforces; plans outside them are rejected there
MIN_YELLOW, MAX_YELLOW = 3, 10
KINDS = {"count", "plan", "status"}


# ── Topics ───────────────────────────────────────────────────────────────────


def topic(prefix: str, junction_id: Any, approach: Any, kind: str) -> str:
    return f"{prefix}/junction/{junction_id}/approach/{approach}/{kind}"


def parse_topic(prefix: str, value: str) -> Optional[Tuple[int, int, str]]:
    """Return (junction_id, approach, kind) for a topic under `prefix`, else None."""
    if not value.startswith(prefix + "/"):
        return None
    parts = value[len(prefix) + 1:].split("/")
    if len(parts) != 5 or parts[0] != "junction" or parts[2] != "approach" or parts[4] not in KINDS:
        return None
    try:
        junction_id, approach = int(parts[1]), int(parts[3])
    except ValueError:
        return None
    if junction_id <= 0 or not (1 <= approach <= NUM_APPROACHES):
        return None
    return junction_id, approach, parts[4]


# ── Signing ──────────────────────────────────────────────────────────────────


def canonical(message: Dict[str, Any]) -> bytes:
    body = {k: v for k, v in message.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign(message: Dict[str, Any], key: str) -> Dict[str, Any]:
    signed = dict(message)
    signed["sig"] = hmac.new(key.encode(), canonical(message), hashlib.sha256).hexdigest()
    return signed


def verify(message: Dict[str, Any], key: Optional[str]) -> bool:
    sig = message.get("sig")
    if not key or not isinstance(sig, str):
        return False
    expected = hmac.new(key.encode(), canonical(message), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


# ── Messages ─────────────────────────────────────────────────────────────────


class CountRequest(BaseModel):
    """Pi -> cloud: this approach's queue for the next cycle.

    Sent when the last approach's yellow starts (`count_at` in the plan).
    `count` is the number of distinct tagged vehicles waiting on the approach;
    null means the Pi's reader is down. `next_cycle_start` is the start of the
    cycle the count is for (the end of the running cycle); null means the Pi has
    no schedule yet and asks the backend for one.
    """

    v: Literal[2]
    junction_id: int = Field(..., ge=1)
    approach: int = Field(..., ge=1, le=NUM_APPROACHES)
    device_id: str = Field(..., min_length=1, max_length=64)
    request_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    seq: int = Field(..., ge=0)
    ts: float
    count: Optional[int] = Field(None, ge=0, le=MAX_LANE_COUNT)
    next_cycle_start: Optional[float] = None
    sig: str

    def is_fresh(self, now: Optional[float] = None) -> bool:
        return abs((now or time.time()) - self.ts) <= MAX_CLOCK_SKEW_SECS


class DeviceStatus(BaseModel):
    """Pi -> cloud heartbeat, retained. The LWT is the same shape with online=false."""

    v: Literal[2]
    junction_id: int = Field(..., ge=1)
    approach: int = Field(..., ge=1, le=NUM_APPROACHES)
    device_id: str = Field(..., min_length=1, max_length=64)
    online: bool
    ts: float
    firmware: Optional[str] = Field(None, max_length=32)
    # RUNNING (inside a schedule) | NO_PLAN / CLOCK_UNSYNCED (holding red) | FAULT (latched red)
    state: Optional[Literal["STARTING", "RUNNING", "NO_PLAN", "CLOCK_UNSYNCED", "FAULT", "STOPPED"]] = None
    signal: Optional[Literal["RED", "YELLOW", "GREEN"]] = None
    reader_connected: Optional[bool] = None
    clock_synced: Optional[bool] = None
    lamp_fault: bool = False
    fault: Optional[str] = Field(None, max_length=300)
    cycle_start: Optional[float] = None
    uptime_s: Optional[float] = None
    sig: Optional[str] = None  # the LWT is pre-signed when the Pi connects


def build_cycle_plans(
    *,
    junction_id: int,
    mode: Literal["adaptive", "manual", "fallback"],
    green_times: List[int],
    yellow_time: int,
    cycle_start: float,
    plan_id: Optional[int] = None,
    now: Optional[float] = None,
    all_red: int = ALL_RED_SECS,
) -> Dict[int, Dict[str, Any]]:
    """The unsigned plan for each approach of one cycle.

    Approaches run in order 1..4; each gets green, yellow, then all-red. Every Pi
    sends its count for the following cycle when the last approach's yellow
    starts, which leaves yellow + all-red seconds to compute and deliver the
    next plans.
    """
    greens = [int(g) for g in green_times]
    slot = int(yellow_time) + all_red
    cycle_time = sum(greens) + NUM_APPROACHES * slot
    count_at = sum(greens) + (NUM_APPROACHES - 1) * slot
    issued = round(now or time.time(), 3)
    start = round(cycle_start, 3)
    plans = {}
    for i, green in enumerate(greens):
        plans[i + 1] = {
            "v": PROTOCOL_VERSION,
            "junction_id": junction_id,
            "approach": i + 1,
            "plan_id": plan_id,
            "mode": mode,
            "cycle_start": start,
            "cycle_time": cycle_time,
            "green_start": sum(greens[:i]) + i * slot,
            "green_time": green,
            "yellow_time": int(yellow_time),
            "all_red_time": all_red,
            "count_at": count_at,
            "green_times": greens,
            "issued_at": issued,
            "expires_at": start + cycle_time,
        }
    return plans
