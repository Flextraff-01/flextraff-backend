"""MQTT protocol v1 and the plan responder (I1, M1-M9, B3, E4)."""

import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import mqtt_handler
from app.services import mqtt_protocol as proto
from config import settings

JUNCTION = {"id": 1, "junction_name": "J1", "status": "active", "min_time": 15, "max_time": 90,
            "base_cycle_time": 120, "yellow_light_duration": 5, "static_green_time": 25}
KEY = settings.MQTT_SIGNING_KEY
PREFIX = settings.MQTT_TOPIC_PREFIX


def request(**overrides):
    msg = {"v": 1, "junction_id": 1, "device_id": "pi-j1", "request_id": f"req{time.time_ns()}",
           "seq": 1, "ts": time.time(), "lane_counts": [20, 10, None, 0]}
    msg.update(overrides)
    return proto.sign(msg, KEY)


# ── protocol ────────────────────────────────────────────────────────────────


def test_topics_are_namespaced_per_environment():
    assert PREFIX == "flextraff/test"
    assert proto.topic(PREFIX, 3, "plan") == "flextraff/test/junction/3/plan"
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/3/request") == (3, "request")
    assert proto.parse_topic(PREFIX, "flextraff/production/junction/3/request") is None  # M2
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/abc/request") is None
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/-1/request") is None


def test_signature_covers_every_field():
    msg = request()
    assert proto.verify(msg, KEY)
    assert not proto.verify({**msg, "lane_counts": [99, 10, None, 0]}, KEY)
    assert not proto.verify(msg, "wrong-key")
    assert not proto.verify({k: v for k, v in msg.items() if k != "sig"}, KEY)


def test_counts_are_bounded():
    with pytest.raises(Exception):
        proto.PlanRequest.model_validate(request(lane_counts=[10**9, 0, 0, 0]))


# ── plan computation ────────────────────────────────────────────────────────


def test_dead_sensor_lane_runs_static_time_and_totals_agree():
    plan = mqtt_handler.compute_plan(JUNCTION, [20, 10, None, 0], None)
    assert plan["mode"] == "adaptive"
    assert plan["green_times"][2] == 25
    assert plan["cycle_time"] == sum(plan["green_times"]) + 20


def test_no_sensor_data_at_all_uses_fallback_plan():
    plan = mqtt_handler.compute_plan(JUNCTION, [None] * 4, None)
    assert plan["mode"] == "fallback" and plan["green_times"] == [25, 25, 25, 25]


def test_manual_override_wins():
    manual = {"lane_1_green_time": 40, "lane_2_green_time": 30, "lane_3_green_time": 20,
              "lane_4_green_time": 10, "yellow_time": 4}
    plan = mqtt_handler.compute_plan(JUNCTION, [1, 2, 3, 4], manual)
    assert plan["mode"] == "manual" and plan["green_times"] == [40, 30, 20, 10]
    assert plan["cycle_time"] == 100 + 16


# ── responder ───────────────────────────────────────────────────────────────


@pytest.fixture
def link(monkeypatch):
    dbs = MagicMock()
    dbs.active_junction = AsyncMock(side_effect=lambda j: JUNCTION if j == 1 else None)
    dbs.get_active_manual_config = AsyncMock(return_value=None)
    dbs.record_cycle = AsyncMock(return_value=77)
    dbs.record_lane_readings = AsyncMock()
    dbs.upsert_device_status = AsyncMock()
    dbs.log_event = AsyncMock()
    monkeypatch.setattr(mqtt_handler, "get_db_service", lambda: dbs)
    monkeypatch.setattr(mqtt_handler.manager, "broadcast", AsyncMock())
    edge = mqtt_handler.EdgeLink()
    edge.mqtt.client.publish = MagicMock()
    return edge, dbs


async def test_valid_request_gets_signed_retained_plan(link):
    edge, dbs = link
    req = request()
    plan = await edge.handle_request(1, json.dumps(req).encode())
    assert plan["request_id"] == req["request_id"]
    topic, payload = edge.mqtt.client.publish.call_args.args[:2]
    assert topic == f"{PREFIX}/junction/1/plan"
    assert edge.mqtt.client.publish.call_args.kwargs["retain"] is True  # M8
    sent = json.loads(payload)
    assert proto.verify(sent, KEY) and sent["expires_at"] > sent["issued_at"]
    dbs.record_lane_readings.assert_awaited_once()  # A5: the live pipeline now feeds lane_readings


@pytest.mark.parametrize("mutate,reason", [
    (lambda r: {**r, "sig": "0" * 64}, "bad signature"),
    (lambda r: proto.sign({**r, "ts": time.time() - 3600}, KEY), "stale"),
    (lambda r: proto.sign({**r, "junction_id": 2}, KEY), "mismatch"),
])
async def test_forged_or_stale_requests_are_dropped_without_db_writes(link, mutate, reason):
    edge, dbs = link
    assert await edge.handle_request(1, json.dumps(mutate(request())).encode()) is None
    edge.mqtt.client.publish.assert_not_called()
    dbs.record_cycle.assert_not_awaited()
    dbs.log_event.assert_not_awaited()  # B3: no per-message DB log flooding


async def test_replay_and_unknown_junction_rejected(link):
    edge, _ = link
    req = request()
    assert await edge.handle_request(1, json.dumps(req).encode()) is not None
    assert await edge.handle_request(1, json.dumps(req).encode()) is None  # replay
    other = proto.sign({**request(), "junction_id": 999}, KEY)
    assert await edge.handle_request(999, json.dumps(other).encode()) is None  # allow-list


async def test_malformed_payload_is_ignored(link):
    edge, _ = link
    assert await edge.handle_request(1, b"not json") is None
    assert await edge.handle_request(1, b"x" * 10000) is None


async def test_status_heartbeat_and_watchdog_hysteresis(link, monkeypatch):
    edge, dbs = link
    status = proto.sign({"v": 1, "junction_id": 1, "device_id": "pi-j1", "online": True, "ts": time.time(),
                         "state": "RUNNING", "readers": [{"lane": 1, "connected": True}]}, KEY)
    await edge.handle_status(1, json.dumps(status).encode())
    dbs.upsert_device_status.assert_awaited_once()
    dbs.mark_device_offline = AsyncMock()

    await edge.watchdog_once()
    dbs.mark_device_offline.assert_not_awaited()  # one missed beat is not an outage (M11)

    edge.devices[1]["last_seen"] -= mqtt_handler.HEARTBEAT_TIMEOUT_SECS + 1
    await edge.watchdog_once()
    await edge.watchdog_once()
    dbs.mark_device_offline.assert_awaited_once()  # logged once, no flapping
