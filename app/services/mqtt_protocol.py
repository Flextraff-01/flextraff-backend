"""
FlexTraff edge <-> cloud MQTT protocol, version 1.

The full spec lives in docs/protocol/MQTT_PROTOCOL.md and the Raspberry Pi
repository carries a byte-for-byte compatible implementation of the signing
rules below. Summary:

  {prefix}/junction/{id}/request   edge -> cloud  QoS 1, not retained
  {prefix}/junction/{id}/plan      cloud -> edge  QoS 1, retained
  {prefix}/junction/{id}/status    edge -> cloud  QoS 1, retained, also the edge LWT

One controller per junction owns the signal phases (I2, M3, M13). The cloud
only sends an advisory plan; the edge validates it and falls back to its local
fixed-time plan when no fresh, correctly signed plan is available.

Every message carries `sig` = hex HMAC-SHA256 over the canonical JSON of the
message without `sig` (keys sorted, no whitespace, UTF-8).
"""

import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

PROTOCOL_VERSION = 1
MAX_LANE_COUNT = 500          # B3: a physical approach cannot queue more than this
MAX_CLOCK_SKEW_SECS = 120     # requests older/newer than this are rejected (replay)
PLAN_TTL_SECS = 300           # edge must not use a plan after expires_at
ALL_RED_SECS = 2              # clearance between phases


# ── Topics ───────────────────────────────────────────────────────────────────


def topic(prefix: str, junction_id: Any, kind: str) -> str:
    return f"{prefix}/junction/{junction_id}/{kind}"


def parse_topic(prefix: str, value: str) -> Optional[tuple]:
    """Return (junction_id, kind) for a topic under `prefix`, else None."""
    if not value.startswith(prefix + "/"):
        return None
    parts = value[len(prefix) + 1:].split("/")
    if len(parts) != 3 or parts[0] != "junction" or parts[2] not in {"request", "plan", "status"}:
        return None
    try:
        junction_id = int(parts[1])
    except ValueError:
        return None
    if junction_id <= 0:
        return None
    return junction_id, parts[2]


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


class PlanRequest(BaseModel):
    """Edge -> cloud. Sent at every phase change so plans are just-in-time (M15).

    lane_counts[i] is the queue snapshot for approach i+1 (N, S, E, W): the
    number of distinct tagged vehicles currently waiting on that approach while
    it is not green (C10, M6). null means that approach's sensor is down.
    """

    v: Literal[1]
    junction_id: int = Field(..., ge=1)
    device_id: str = Field(..., min_length=1, max_length=64)
    request_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    seq: int = Field(..., ge=0)
    ts: float
    lane_counts: List[Optional[int]] = Field(..., min_length=4, max_length=4)
    sig: str

    @field_validator("lane_counts")
    @classmethod
    def _bounded(cls, v: List[Optional[int]]) -> List[Optional[int]]:
        for c in v:
            if c is not None and not (0 <= c <= MAX_LANE_COUNT):
                raise ValueError(f"lane count out of range 0..{MAX_LANE_COUNT}")
        return v

    def is_fresh(self, now: Optional[float] = None) -> bool:
        return abs((now or time.time()) - self.ts) <= MAX_CLOCK_SKEW_SECS


class ReaderStatus(BaseModel):
    lane: int = Field(..., ge=1, le=4)
    connected: bool


class DeviceStatus(BaseModel):
    """Edge -> cloud heartbeat, retained. The LWT is the same shape with online=false (E18)."""

    v: Literal[1]
    junction_id: int = Field(..., ge=1)
    device_id: str = Field(..., min_length=1, max_length=64)
    online: bool
    ts: float
    firmware: Optional[str] = Field(None, max_length=32)
    # RUNNING (adaptive plan) | FALLBACK (local fixed plan) | FLASH | ALL_RED (fault states)
    state: Optional[Literal["STARTING", "RUNNING", "FALLBACK", "FLASH", "ALL_RED", "STOPPED"]] = None
    readers: List[ReaderStatus] = Field(default_factory=list, max_length=4)
    lamp_fault: bool = False
    conflict: bool = False
    uptime_s: Optional[float] = None
    sig: Optional[str] = None  # the LWT is pre-signed when the edge connects


def build_plan(
    *,
    junction_id: int,
    request_id: Optional[str],
    mode: Literal["adaptive", "manual", "fallback"],
    green_times: List[int],
    yellow_time: int,
    fallback_green: List[int],
    plan_id: Optional[int] = None,
    now: Optional[float] = None,
    ttl: int = PLAN_TTL_SECS,
) -> Dict[str, Any]:
    issued = int(now or time.time())
    return {
        "v": PROTOCOL_VERSION,
        "junction_id": junction_id,
        "request_id": request_id,
        "plan_id": plan_id,
        "mode": mode,
        "green_times": [int(g) for g in green_times],
        "yellow_time": int(yellow_time),
        "all_red_time": ALL_RED_SECS,
        "cycle_time": int(sum(green_times) + 4 * (yellow_time + ALL_RED_SECS)),
        "issued_at": issued,
        "expires_at": issued + ttl,
        "fallback": {"green_times": [int(g) for g in fallback_green], "yellow_time": int(yellow_time)},
    }
