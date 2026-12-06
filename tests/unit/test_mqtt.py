"""MQTT protocol v2 (one Pi per approach) and the cycle planner."""

import asyncio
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


def count(approach, n=10, next_cycle_start=None, **overrides):
    msg = {"v": 2, "junction_id": 1, "approach": approach, "device_id": f"pi-j1-a{approach}",
           "request_id": f"req{time.time_ns()}", "seq": 1, "ts": time.time(), "count": n,
           "next_cycle_start": next_cycle_start}
    msg.update(overrides)
    return json.dumps(proto.sign(msg, KEY)).encode()


# ── protocol ────────────────────────────────────────────────────────────────


def test_topics_are_per_approach_and_namespaced_per_environment():
    assert PREFIX == "flextraff/test"
    assert proto.topic(PREFIX, 3, 2, "plan") == "flextraff/test/junction/3/approach/2/plan"
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/3/approach/2/count") == (3, 2, "count")
    assert proto.parse_topic(PREFIX, "flextraff/production/junction/3/approach/2/count") is None
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/3/approach/5/count") is None
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/3/request") is None  # protocol v1
    assert proto.parse_topic(PREFIX, "flextraff/test/junction/-1/approach/1/count") is None


def test_signature_covers_every_field():
    msg = json.loads(count(1))
    assert proto.verify(msg, KEY)
    assert not proto.verify({**msg, "count": 99}, KEY)
    assert not proto.verify(msg, "wrong-key")


def test_counts_are_bounded():
    with pytest.raises(Exception):
        proto.CountRequest.model_validate(json.loads(count(1, n=10**9)))


def test_cycle_plans_give_each_approach_a_disjoint_slot():
    plans = proto.build_cycle_plans(junction_id=1, mode="adaptive", green_times=[30, 15, 20, 15],
                                    yellow_time=5, cycle_start=1000.0, now=997.0)
    slots = []
    for a in range(1, 5):
        p = plans[a]
        assert p["cycle_time"] == 80 + 4 * 7 and p["expires_at"] == 1108
        assert p["count_at"] == 80 + 3 * 7          # the last approach's yellow
        slots.append((p["green_start"], p["green_start"] + p["green_time"] + p["yellow_time"]))
    for (_, end), (nxt, _) in zip(slots, slots[1:], strict=False):
        assert nxt - end == proto.ALL_RED_SECS      # all-red clearance between approaches
    assert slots[-1][1] + proto.ALL_RED_SECS == 108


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


def test_per_pi_key_overrides_junction_key(monkeypatch):
    monkeypatch.setattr(settings, "MQTT_DEVICE_KEYS", {"1:2": "pi-key", "1": "junction-key"})
    assert mqtt_handler.signing_key(1, 2) == "pi-key"
    assert mqtt_handler.signing_key(1, 3) == "junction-key"
    assert mqtt_handler.signing_key(2, 1) == KEY


# ── planner ─────────────────────────────────────────────────────────────────


@pytest.fixture
def link(monkeypatch):
    dbs = MagicMock()
    dbs.active_junction = AsyncMock(side_effect=lambda j: JUNCTION if j == 1 else None)
    dbs.get_active_manual_config = AsyncMock(return_value=None)
    dbs.record_cycle = AsyncMock(return_value=77)
    dbs.record_lane_readings = AsyncMock()
    dbs.upsert_device_status = AsyncMock()
    dbs.log_event = AsyncMock()
    dbs.mark_device_offline = AsyncMock()
    monkeypatch.setattr(mqtt_handler, "get_db_service", lambda: dbs)
    monkeypatch.setattr(mqtt_handler.manager, "broadcast", AsyncMock())
    monkeypatch.setattr(mqtt_handler, "COLLECT_WINDOW_SECS", 0.05)
    edge = mqtt_handler.EdgeLink()
    edge.mqtt.client.publish = MagicMock()
    return edge, dbs


def published_plans(edge):
    out = {}
    for call in edge.mqtt.client.publish.call_args_list:
        topic, payload = call.args[:2]
        parsed = proto.parse_topic(PREFIX, topic)
        if parsed and parsed[2] == "plan":
            assert call.kwargs["retain"] is True
            out.setdefault(parsed[1], []).append(json.loads(payload))
    return out


async def test_four_counts_produce_one_cycle_with_a_signed_plan_per_pi(link):
    edge, dbs = link
    nxt = round(time.time() + 7, 3)
    results = [await edge.handle_count(1, a, count(a, n=c, next_cycle_start=nxt))
               for a, c in zip(range(1, 5), [40, 5, 20, 0], strict=True)]
    assert results == ["collecting"] * 3 + ["planned"]
    plans = published_plans(edge)
    assert sorted(plans) == [1, 2, 3, 4]
    for a, [p] in plans.items():
        assert proto.verify(p, KEY) and p["approach"] == a and p["cycle_start"] == nxt
    greens = plans[1][0]["green_times"]
    assert greens[0] > greens[1]                       # the busier approach gets more green
    dbs.record_cycle.assert_awaited_once()
    assert dbs.record_lane_readings.await_args.kwargs["lane_counts"] == [40, 5, 20, 0]


async def test_missing_approach_gets_static_green_after_the_collect_window(link):
    edge, dbs = link
    nxt = round(time.time() + 7, 3)
    for a in (1, 2, 4):
        assert await edge.handle_count(1, a, count(a, next_cycle_start=nxt)) == "collecting"
    await asyncio.sleep(0.15)
    plans = published_plans(edge)
    assert sorted(plans) == [1, 2, 3, 4]
    assert plans[3][0]["green_time"] == 25
    assert dbs.record_lane_readings.await_args.kwargs["lane_counts"][2] is None


async def test_pi_without_schedule_joins_the_running_cycle_never_a_parallel_one(link):
    edge, _ = link
    nxt = round(time.time() + 7, 3)
    for a in range(1, 5):
        await edge.handle_count(1, a, count(a, next_cycle_start=nxt))
    edge.mqtt.client.publish.reset_mock()

    assert await edge.handle_count(1, 3, count(3)) == "resent"   # rebooted Pi asks for a schedule
    plans = published_plans(edge)
    assert list(plans) == [3] and plans[3][0]["cycle_start"] == nxt


async def test_first_schedule_starts_after_the_collect_window_and_cycles_chain(link):
    edge, _ = link
    before = time.time()
    for a in range(1, 5):
        await edge.handle_count(1, a, count(a))
    first = published_plans(edge)[1][0]
    assert first["cycle_start"] >= before + mqtt_handler.NEW_CYCLE_LEAD_SECS - 0.1

    # A count for a start that would overlap the scheduled cycle is pushed to its end
    edge.mqtt.client.publish.reset_mock()
    early = round(first["cycle_start"] + 10, 3)
    for a in range(1, 5):
        await edge.handle_count(1, a, count(a, next_cycle_start=early))
    second = published_plans(edge)[1][0]
    assert second["cycle_start"] == first["expires_at"]
    # A straggler count for that shifted cycle gets the plan again, not an extra cycle
    assert await edge.handle_count(1, 2, count(2, next_cycle_start=early)) == "resent"


async def test_late_count_for_a_planned_cycle_resends_instead_of_replanning(link):
    edge, dbs = link
    nxt = round(time.time() + 7, 3)
    for a in range(1, 5):
        await edge.handle_count(1, a, count(a, next_cycle_start=nxt))
    assert await edge.handle_count(1, 2, count(2, next_cycle_start=nxt)) == "resent"
    dbs.record_cycle.assert_awaited_once()


async def test_restart_recovers_schedule_from_retained_plans(link):
    edge, _ = link
    nxt = round(time.time() + 7, 3)
    for a in range(1, 5):
        await edge.handle_count(1, a, count(a, next_cycle_start=nxt))
    retained = [(c.args[0], c.args[1]) for c in edge.mqtt.client.publish.call_args_list]

    fresh = mqtt_handler.EdgeLink()
    fresh.mqtt.client.publish = MagicMock()
    for topic, payload in retained:
        _, a, _ = proto.parse_topic(PREFIX, topic)
        fresh.remember_plan(1, a, payload.encode())
    assert fresh.scheduled_until(1, time.time()) == published_plans(edge)[1][0]["expires_at"]


@pytest.mark.parametrize("payload", [
    lambda: json.dumps({**json.loads(count(1)), "sig": "0" * 64}).encode(),           # bad signature
    lambda: count(1, ts=time.time() - 3600),                                           # stale
    lambda: count(2),                                                                  # approach mismatch
    lambda: count(1, next_cycle_start=time.time() + 3600),                             # absurd start
    lambda: b"not json",
    lambda: b"x" * 10000,
])
async def test_forged_stale_or_malformed_counts_are_dropped_without_db_writes(link, payload):
    edge, dbs = link
    assert await edge.handle_count(1, 1, payload()) is None
    edge.mqtt.client.publish.assert_not_called()
    dbs.log_event.assert_not_awaited()  # no per-message DB log flooding


async def test_replay_and_unknown_junction_rejected(link):
    edge, _ = link
    req = count(1, next_cycle_start=round(time.time() + 7, 3))
    assert await edge.handle_count(1, 1, req) == "collecting"
    assert await edge.handle_count(1, 1, req) is None  # replay
    other = json.dumps(proto.sign({**json.loads(count(1)), "junction_id": 999}, KEY)).encode()
    assert await edge.handle_count(999, 1, other) is None


async def test_status_per_pi_and_watchdog_hysteresis(link):
    edge, dbs = link
    status = proto.sign({"v": 2, "junction_id": 1, "approach": 2, "device_id": "pi-j1-a2", "online": True,
                         "ts": time.time(), "state": "RUNNING", "signal": "GREEN", "reader_connected": True,
                         "clock_synced": True}, KEY)
    await edge.handle_status(1, 2, json.dumps(status).encode())
    row = dbs.upsert_device_status.await_args.args[0]
    assert row["approach"] == 2 and row["signal"] == "GREEN" and row["readers_ok"] == 1

    await edge.watchdog_once()
    dbs.mark_device_offline.assert_not_awaited()  # one missed beat is not an outage

    edge.devices[(1, 2)]["last_seen"] -= mqtt_handler.HEARTBEAT_TIMEOUT_SECS + 1
    await edge.watchdog_once()
    await edge.watchdog_once()
    dbs.mark_device_offline.assert_awaited_once_with(1, 2)  # logged once, no flapping


async def test_fault_status_raises_one_critical_event(link):
    edge, dbs = link
    status = proto.sign({"v": 2, "junction_id": 1, "approach": 1, "device_id": "pi-j1-a1", "online": True,
                         "ts": time.time(), "state": "FAULT", "lamp_fault": True, "fault": "lamp fault"}, KEY)
    await edge.handle_status(1, 1, json.dumps(status).encode())
    await edge.handle_status(1, 1, json.dumps(status).encode())
    levels = [c.kwargs.get("level") for c in dbs.log_event.await_args_list]
    assert levels.count("CRITICAL") == 1
