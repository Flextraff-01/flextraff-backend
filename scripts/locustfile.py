"""
Load test for the read API (O11). Run against STAGING, never production:

    pip install locust==2.32.4
    FLEXTRAFF_TOKEN=<access token of a staging observer> \
      locust -f scripts/locustfile.py --host https://<staging-api> -u 50 -r 5 -t 10m

Record p50/p95/p99 and error rate from the Locust report before quoting any
performance numbers in documentation.
"""

import os
import random

from locust import HttpUser, between, task

TOKEN = os.environ.get("FLEXTRAFF_TOKEN", "")
JUNCTIONS = [int(j) for j in os.environ.get("FLEXTRAFF_JUNCTIONS", "1").split(",")]


class PanelUser(HttpUser):
    wait_time = between(1, 5)

    def on_start(self):
        self.client.headers["Authorization"] = f"Bearer {TOKEN}"

    @task(4)
    def dashboard(self):
        j = random.choice(JUNCTIONS)  # noqa: S311
        self.client.get(f"/api/v1/data/lane-summary?junction_id={j}&minutes=60", name="lane-summary")
        self.client.get(f"/api/v1/data/junctions/{j}/latest-cycle", name="latest-cycle")

    @task(2)
    def logs(self):
        self.client.get("/api/v1/data/logs?limit=100", name="logs")

    @task(1)
    def live_timing(self):
        j = random.choice(JUNCTIONS)  # noqa: S311
        self.client.get(f"/api/v1/traffic/junction/{j}/live-timing", name="live-timing")

    @task(1)
    def health(self):
        self.client.get("/health/ready", name="health")
