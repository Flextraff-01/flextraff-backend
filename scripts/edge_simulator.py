"""
Edge controller simulator speaking MQTT protocol v1 (M2, M12).

It plays the part of one junction controller: sends signed plan requests at
each phase change with realistic queue sizes, prints the plan it receives and
sends heartbeats. It always publishes under flextraff/<env>/..., so pointing it
at the same broker as production cannot touch production topics unless you
pass --env production explicitly.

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


def queue_sizes(rng: random.Random, t: float, profile: str) -> list:
    """Poisson arrivals with a daily peak shape, one busier approach, occasional dead sensor."""
    hour = (t / 3600) % 24
    peak = 1 + 1.5 * math.exp(-((hour - 9) ** 2) / 2) + 1.2 * math.exp(-((hour - 18) ** 2) / 2)
    base = {"light": 3, "normal": 10, "heavy": 30}[profile] * peak
    weights = [1.6, 1.0, 0.8, 0.6]
    counts = []
    for w in weights:
        lam = base * w
        # Knuth's Poisson sampler is fine for these small means
        L, k, p = math.exp(-min(lam, 600)), 0, 1.0
        while p > L:
            k += 1
            p *= rng.random()
        counts.append(min(k - 1, 500))
    if rng.random() < 0.05:
        counts[rng.randrange(4)] = None  # simulated sensor fault
    return counts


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
    ap.add_argument("--phase-seconds", type=float, default=10, help="simulated time per phase")
    args = ap.parse_args()

    if args.env == "production" and input("Publish to PRODUCTION topics? type yes: ") != "yes":
        sys.exit(1)
    if not args.key:
        sys.exit("--key (or MQTT_SIGNING_KEY) is required: unsigned requests are rejected")

    prefix = f"flextraff/{args.env}"
    device_id = f"sim-j{args.junction}"
    rng = random.Random()  # noqa: S311 (simulated traffic, not security)
    got_plan = threading.Event()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=device_id, clean_session=False)
    if args.username:
        client.username_pw_set(args.username, args.password)
    if args.tls:
        client.tls_set()
    status = {"v": 1, "junction_id": args.junction, "device_id": device_id, "online": False,
              "ts": time.time(), "state": "STOPPED"}
    client.will_set(topic(prefix, args.junction, "status"), json.dumps(sign(status, args.key)), qos=1, retain=True)

    def on_connect(c, userdata, flags, reason, props):
        print(f"connected ({reason}); subscribing to plans")
        c.subscribe(topic(prefix, args.junction, "plan"), qos=1)

    def on_message(c, userdata, msg):
        plan = json.loads(msg.payload or b"{}")
        ok = verify(plan, args.key)
        print(f"plan {'OK ' if ok else 'BAD'} mode={plan.get('mode')} green={plan.get('green_times')} "
              f"cycle={plan.get('cycle_time')}")
        got_plan.set()

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(args.broker, args.port, keepalive=30)
    client.loop_start()

    seq = 0
    started = time.time()
    try:
        while True:
            seq += 1
            beat = {**status, "online": True, "ts": time.time(), "state": "RUNNING",
                    "readers": [{"lane": i, "connected": True} for i in range(1, 5)],
                    "uptime_s": time.time() - started, "firmware": "sim-1.0"}
            client.publish(topic(prefix, args.junction, "status"), json.dumps(sign(beat, args.key)), qos=1, retain=True)
            req = {"v": 1, "junction_id": args.junction, "device_id": device_id, "request_id": uuid.uuid4().hex,
                   "seq": seq, "ts": time.time(), "lane_counts": queue_sizes(rng, time.time(), args.profile)}
            got_plan.clear()
            client.publish(topic(prefix, args.junction, "request"), json.dumps(sign(req, args.key)), qos=1)
            print(f"request #{seq} counts={req['lane_counts']}")
            if not got_plan.wait(timeout=3):
                print("no plan within 3 s -> controller would run its fallback plan")
            time.sleep(args.phase_seconds)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
