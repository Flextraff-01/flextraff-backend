# Database schema

The schema is defined only by the SQL files in `database/`, applied in order.
Older documents that described a UUID-based schema (`junctions`, `lanes`,
`edge_devices`, `lane_cycle_data`, `epc_ids`) were removed: that schema never
existed in the live database.

| File | What it does |
|---|---|
| `supabase_setup.sql` | Core tables: `traffic_junctions`, `rfid_scanners`, `vehicle_detections`, `traffic_cycles`, `system_logs`, `demo_scenarios` |
| `001_add_user_management.sql` | `users`, `user_junctions`, `user_sessions`, `user_audit_logs` |
| `002_add_rfid_logging_fields.sql` | Historical; its columns are dropped again by 005 |
| `003_enable_rls.sql` | RLS on every table, no policies: only the backend's service-role key can read or write |
| `004_hardening.sql` | Trigger `search_path`, `system_logs (junction_id, timestamp)` index |
| `005_schema_alignment.sql` | Columns the code uses, `manual_signal_configs`, `lane_readings`, `edge_devices`, constraints, append-only audit log, aggregate and retention functions |
| `supabase_sample_data.sql` | Demo data for a fresh development project only |

## Applying migrations

Every file is idempotent. Apply new files to **staging first**, then production:

* Supabase dashboard → SQL editor → paste the file → Run, or
* `psql "$DATABASE_URL" -f database/005_schema_alignment.sql`

Record the date each file was applied to production at the top of the file
(see 004). Never change a file that has been applied; add a new numbered one.

## Where data comes from

| Table | Written by | Read by |
|---|---|---|
| `lane_readings` | MQTT plan responder (every edge request) | dashboard lane chart, `/live-timing`, `/status`, daily summary |
| `traffic_cycles` | MQTT plan responder | dashboard light distribution, cycle history |
| `edge_devices` | MQTT heartbeat handler | `/api/v1/data/devices`, readiness |
| `vehicle_detections` | `POST /api/v1/traffic/vehicle-detection` (device key) | history; raw tag ids are stored only as keyed hashes |
| `manual_signal_configs` | `/api/v1/controls/{id}/manual` | plan responder |
| `system_logs` | backend events | Logs page; purged after `LOG_RETENTION_DAYS` |
| `user_audit_logs` | every admin and auth action | `/api/v1/admin/audit-logs`; append-only |

## Retention

The backend calls `purge_old_data(LOG_RETENTION_DAYS, READINGS_RETENTION_DAYS)`
once an hour (30 and 180 days by default) and deletes expired sessions.

## Known limitation

Approaches are fixed at four (`lane_1..4` columns, `lane_number between 1 and 4`).
Three-way, five-way and multi-lane approaches need a normalised
`approaches` / `cycle_approach_data` model; that is a larger redesign and is not
part of this migration.
