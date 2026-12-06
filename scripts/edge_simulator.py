"""
Simulates the four Raspberry Pis of one junction speaking MQTT protocol v2.

Each simulated Pi is its own MQTT client (sim-j<junction>-a<approach>): it
subscribes to its own plan topic, sends its own queue count when the last
approach's yellow starts, asks for a schedule when it has none, and sends
heartbeats. The script prints which approach is green, so you can watch the
backend run the junction. It always publishes under flextraff/<env>/..., so it
cannot touch production topics unless you pass --env production explicitly.

    pip install paho-mqtt==2.1.0
    python scripts/edge_simulator.py --junction 1 --env development --key "$MQTT_SIGNING_KEY"
"""

import argparse
import json
import math
import os
import random
import sys
import threading
import time
import uuid

import paho.mqtt.client as mqtt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.services.mqtt_protocol import sign, topic, verify  # noqa: E402

NAMES = ["North", "South", "East", "West"]
WEIGHTS = [1.6, 1.0, 0.8, 0.6]  # one busier approach


def queue_size(rng: random.Random, t: float, profile: str, weight: float):
    """Poisson arrivals with a daily peak shape; occasionally a dead reader (None)."""
    if rng.random() < 0.03:
        return None
    hour = (t / 3600) % 24
    peak = 1 + 1.5 * math.exp(-((hour - 9) ** 2) / 2) + 1.2 * math.exp(-((hour - 18) ** 2) / 2)
    lam = {"light": 3, "normal": 10, "heavy": 30}[profile] * peak * weight
    limit, k, p = math.exp(-min(lam, 600)), 0, 1.0  # Knuth's sampler is fine for small means
    while p > limit:
        k += 1
        p *= rng.random()
    return min(k - 1, 500)


class SimPi:
    def __init__(self, args, approach: int) -> None:
        self.args, self.approach = args, approach
        self.prefix = f"flextraff/{args.env}"
        self.device_id = f"sim-j{args.junction}-a{approach}"
        self.plans = {}            # cycle_start -> plan
        self.counted = set()
        self.seq = 0
        self.last_boot = 0.0
        self.lock = threading.Lock()
        self.rng = random.Random()  # noqa: S311 (simulated traffic, not security)
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.device_id, clean_session=False)
        if args.username:
            self.client.username_pw_set(args.username, args.password)
        if args.tls:
            self.client.tls_set()
        will = self._body(online=False, state="STOPPED")
        self.client.will_set(self._topic("status"), json.dumps(sign(will, args.key)), qos=1, retain=True)
        self.client.on_connect = lambda c, *_: c.subscribe(self._topic("plan"), qos=1)
        self.client.on_message = self._on_plan

    def _topic(self, kind):
        return topic(self.prefix, self.args.junction, self.approach, kind)

    def _body(self, **extra):
        return {"v": 2, "junction_id": self.args.junction, "approach": self.approach,
                "device_id": self.device_id, "ts": time.time(), **extra}

    def _on_plan(self, client, userdata, msg):
        plan = json.loads(msg.payload or b"{}")
        if not plan or not verify(plan, self.args.key) or plan.get("expires_at", 0) <= time.time():
            return
        with self.lock:
            self.plans[plan["cycle_start"]] = plan

    def start(self):
        self.client.connect_async(self.args.broker, self.args.port, keepalive=30)
        self.client.loop_start()

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()

    def current(self, now):
        with self.lock:
            self.plans = {s: p for s, p in self.plans.items() if p["expires_at"] > now}
            return next((p for p in self.plans.values() if p["cycle_start"] <= now < p["expires_at"]), None), \
                list(self.plans.values())

    def signal(self, now):
        plan, _ = self.current(now)
        if not plan:
            return "RED"
        green_on = plan["cycle_start"] + plan["green_start"]
        if green_on <= now < green_on + plan["green_time"]:
            return "GREEN"
        if now < green_on + plan["green_time"] + plan["yellow_time"] and now >= green_on:
            return "YELLOW"
        return "RED"

    def send_count(self, next_cycle_start):
        self.seq += 1
        count = queue_size(self.rng, time.time(), self.args.profile, WEIGHTS[self.approach - 1])
        msg = self._body(request_id=uuid.uuid4().hex, seq=self.seq, count=count, next_cycle_start=next_cycle_start)
        self.client.publish(self._topic("count"), json.dumps(sign(msg, self.args.key)), qos=1)
        print(f"  {NAMES[self.approach - 1]:5} count={count}")

    def tick(self, now):
        _, upcoming = self.current(now)
        for p in upcoming:
            if p["cycle_start"] not in self.counted and p["cycle_start"] + p["count_at"] <= now:
                self.counted.add(p["cycle_start"])
                self.send_count(p["expires_at"])
        if not upcoming and now - self.last_boot >= 5 and self.client.is_connected():
            self.last_boot = now
            self.send_count(None)

    def heartbeat(self, now):
        beat = self._body(online=True, state="RUNNING" if self.current(now)[0] else "NO_PLAN",
                          signal=self.signal(now), reader_connected=True, clock_synced=True, firmware="sim-2.0")
        self.client.publish(self._topic("status"), json.dumps(sign(beat, self.args.key)), qos=1, retain=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", default=os.getenv("MQTT_BROKER", "localhost"))
    ap.add_argument("--port", type=int, default=int(os.getenv("MQTT_PORT", "1883")))
    ap.add_argument("--tls", action="store_true", default=os.getenv("MQTT_TLS", "false") == "true")
    ap.add_argument("--username", default=os.getenv("MQTT_USERNAME"))
    ap.add_argument("--password", default=os.getenv("MQTT_PASSWORD"))
    ap.add_argument("--env", default=os.getenv("APP_ENV", "development"))
    ap.add_argument("--junction", type=int, default=1)
    ap.add_argument("--key", default=os.getenv("MQTT_SIGNING_KEY", ""))
    ap.add_argument("--profile", choices=["light", "normal", "heavy"], default="normal")
    args = ap.parse_args()

    if args.env == "production" and input("Publish to PRODUCTION topics? type yes: ") != "yes":
        sys.exit(1)
    if not args.key:
        sys.exit("--key (or MQTT_SIGNING_KEY) is required: unsigned counts are rejected")

    pis = [SimPi(args, a) for a in range(1, 5)]
    for pi in pis:
        pi.start()
    shown, next_beat = None, 0.0
    try:
        while True:
            now = time.time()
            for pi in pis:
                pi.tick(now)
            signals = [pi.signal(now) for pi in pis]
            if sum(s != "RED" for s in signals) > 1:
                print(f"!! CONFLICT {signals}")
            if signals != shown:
                shown = signals
                print(time.strftime("%H:%M:%S"), " ".join(f"{n[0]}={s:6}" for n, s in zip(NAMES, signals, strict=True)))
            if now >= next_beat:
                next_beat = now + 30
                for pi in pis:
                    pi.heartbeat(now)
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        for pi in pis:
            pi.stop()


if __name__ == "__main__":
    main()
