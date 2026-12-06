# FlexTraff backend

FastAPI service for the FlexTraff adaptive traffic control system. It answers
plan requests from junction controllers over MQTT, stores traffic data in
Supabase (Postgres) and serves the admin panel.

## Architecture

```
 Junction controller (Raspberry Pi)          Backend (this repo)                 Admin panel
 ─────────────────────────────────           ───────────────────                 ───────────
 RFID reader per approach                    MQTT plan responder ── Supabase ── REST /api/v1
 phase state machine + conflict monitor  ⇄   (signed, retained plans)          WebSocket /ws/logs
 local fixed-time fallback plan              watchdog, retention purge
```

* The controller owns the signal phases and keeps running on its local plan if
  the cloud is unreachable. The cloud sends advisory green times only.
* Protocol: [docs/protocol/MQTT_PROTOCOL.md](docs/protocol/MQTT_PROTOCOL.md).
* Database: [docs/database/SCHEMA.md](docs/database/SCHEMA.md).
* API reference (generated): [docs/api/README.md](docs/api/README.md).

## Quick start (local)

Requires Python 3.13.

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                               # fill in a DEVELOPMENT Supabase project
uvicorn main:app --reload --port 8001
```

* API on http://127.0.0.1:8001, interactive docs at `/docs` (outside production).
* Authentication is the backend's own JWT (username + password + TOTP), not
  Supabase Auth. Set `TWO_FA_ENABLED=false` in your local `.env` to skip 2FA
  while developing; it is refused in production.
* Local MQTT: run Mosquitto (`docker run -p 1883:1883 eclipse-mosquitto:2`),
  set `MQTT_TLS=false`, then `python scripts/edge_simulator.py --junction 1 --key <MQTT_SIGNING_KEY>`
  (it plays the four Pis of a junction, one per approach).

## Tests and lint

```bash
pytest          # unit + API tests; never touch a real database or broker
ruff check .
```

CI runs lint, tests with coverage, `pip-audit` and a Docker build on every PR.

## Deployment

The `Dockerfile` runs `infra/scripts/start.sh` (uvicorn with proxy headers, one
worker). Before deploying this version:

1. Apply `database/005_schema_alignment.sql` and `database/006_per_approach_pis.sql`
   (staging first).
2. Set the new variables from `.env.example`: `APP_ENV=production`,
   `TOTP_ENCRYPTION_KEY`, `MQTT_*` for a private TLS broker, `MQTT_SIGNING_KEY`
   (or per-Pi / per-junction `MQTT_DEVICE_KEYS`), `ALLOWED_ORIGINS`. Enable MQTT on
   exactly one instance: it combines each junction's four counts in memory.
3. Configure the broker ACLs described in `docs/protocol/MQTT_PROTOCOL.md`
   (protocol v2: one Pi per approach). Protocol v1 controllers are not accepted.

Health: `/health/live` (process up) and `/health/ready` (database, MQTT and
background tasks). Metrics in Prometheus format at `/metrics`. Set `SENTRY_DSN`
for error tracking.

## Algorithm (v2.1)

Defaults per junction: min green 15 s, max green 90 s, base green cycle 120 s,
yellow 5 s, all-red 2 s on the edge.

* Approaches with ≤ 15 queued vehicles get the minimum green.
* If every approach is light the cycle is short (4 × min green).
* Up to 100 vehicles the green cycle is the base; above that it grows by 10 s
  per started block of 10 vehicles, up to 180 s.
* Heavy approaches share the remaining time in proportion to their queues,
  bounded to [min, max]; if all of them hit the maximum the cycle is shortened.
* Approaches with a failed sensor get the junction's `static_green_time` (25 s).

Details and tests: `app/services/traffic_calculator.py`, `tests/unit/test_traffic_algorithm.py`.

## Known limitations

* Four approaches per junction, one phase per approach: no overlapping phases,
  protected turns, pedestrian phases, emergency pre-emption or coordination
  between junctions.
* RFID only counts FASTag-equipped vehicles.
