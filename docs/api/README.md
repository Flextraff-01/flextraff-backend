# FlexTraff API reference

Generated from the OpenAPI schema of version 2.0.0 by `scripts/generate_api_docs.py`. Do not edit by hand.

* Base path for new clients: `/api/v1/...`. Unversioned traffic paths are deprecated aliases.
* Auth: `Authorization: Bearer <access token>` unless noted. Devices use `X-Device-Key`.
* Errors always have the shape `{"detail": ...}` (a string, or a list for 422 validation errors).
* Interactive docs: `/docs` (disabled when APP_ENV=production).

## Two Factor

| Method | Path | Auth | Summary |
|---|---|---|---|
| POST | `/auth/2fa/disable` | bearer | Disable Two Factor |
| POST | `/auth/2fa/email/resend` | none | Resend Email Code |
| POST | `/auth/2fa/email/verify` | none | Verify Email Code |
| POST | `/auth/2fa/login` | none | Login With 2Fa |
| POST | `/auth/2fa/setup` | bearer | Setup Two Factor |
| POST | `/auth/2fa/verify` | bearer | Verify Two Factor |

## admin

| Method | Path | Auth | Summary |
|---|---|---|---|
| GET | `/api/v1/admin/audit-logs` | bearer | List Audit Logs |
| POST | `/api/v1/admin/junctions` | bearer | Create Junction |
| GET | `/api/v1/admin/junctions` | bearer | List Junctions |
| GET | `/api/v1/admin/junctions/{junction_id}` | bearer | Get Junction |
| PUT | `/api/v1/admin/junctions/{junction_id}` | bearer | Update Junction |
| DELETE | `/api/v1/admin/junctions/{junction_id}` | bearer | Decommission Junction |
| POST | `/api/v1/admin/users` | bearer | Create User |
| GET | `/api/v1/admin/users` | bearer | List Users |
| GET | `/api/v1/admin/users/{user_id}` | bearer | Get User |
| PUT | `/api/v1/admin/users/{user_id}` | bearer | Update User |
| GET | `/api/v1/admin/users/{user_id}/junctions` | bearer | Get User Junction Access |
| POST | `/api/v1/admin/users/{user_id}/junctions` | bearer | Grant Junction Access |
| POST | `/api/v1/admin/users/{user_id}/junctions/bulk` | bearer | Grant Bulk Junction Access |
| POST | `/api/v1/admin/users/{user_id}/junctions/revoke-bulk` | bearer | Revoke Bulk Junction Access |
| DELETE | `/api/v1/admin/users/{user_id}/junctions/{junction_id}` | bearer | Revoke Junction Access |
| POST | `/api/v1/admin/users/{user_id}/reset-2fa` | bearer | Reset Two Factor |
| POST | `/api/v1/admin/users/{user_id}/reset-password` | bearer | Reset Password |
| POST | `/api/v1/admin/users/{user_id}/revoke-sessions` | bearer | Revoke Sessions |

## controls

| Method | Path | Auth | Summary |
|---|---|---|---|
| GET | `/api/v1/controls/{junction_id}` | bearer | Get Junction Config |
| POST | `/api/v1/controls/{junction_id}/auto` | bearer | Set Auto Config |
| POST | `/api/v1/controls/{junction_id}/disable-manual` | bearer | Disable Manual |
| POST | `/api/v1/controls/{junction_id}/manual` | bearer | Set Manual Config |

## data

| Method | Path | Auth | Summary |
|---|---|---|---|
| GET | `/api/v1/data/detections` | bearer | List Detections |
| GET | `/api/v1/data/devices` | bearer | List Devices |
| GET | `/api/v1/data/junctions` | bearer | List Visible Junctions |
| GET | `/api/v1/data/junctions/{junction_id}/cycles` | bearer | Recent Cycles |
| GET | `/api/v1/data/junctions/{junction_id}/latest-cycle` | bearer | Latest Cycle |
| GET | `/api/v1/data/lane-summary` | bearer | Lane Summary |
| GET | `/api/v1/data/logs` | bearer | List Logs |
| GET | `/api/v1/data/scanners` | bearer | List Scanners |
| PATCH | `/api/v1/data/scanners/{scanner_id}/status` | bearer | Update Scanner Status |

## health

| Method | Path | Auth | Summary |
|---|---|---|---|
| GET | `/health/live` | none | Liveness |
| GET | `/health/ready` | none | Readiness |

## traffic

| Method | Path | Auth | Summary |
|---|---|---|---|
| GET | `/analytics/daily-summary` | bearer | **deprecated** Get Daily Summary |
| GET | `/api/v1/traffic/analytics/daily-summary` | bearer | Get Daily Summary |
| POST | `/api/v1/traffic/calculate-timing` | bearer | Calculate Traffic Timing |
| GET | `/api/v1/traffic/junction/{junction_id}/history` | bearer | Get Junction History |
| GET | `/api/v1/traffic/junction/{junction_id}/live-timing` | bearer | Get Live Timing |
| GET | `/api/v1/traffic/junction/{junction_id}/status` | bearer | Get Junction Status |
| GET | `/api/v1/traffic/junctions` | bearer | Get Junctions |
| POST | `/api/v1/traffic/vehicle-detection` | device key | Log Vehicle Detection |
| POST | `/calculate-timing` | bearer | **deprecated** Calculate Traffic Timing |
| GET | `/junction/{junction_id}/history` | bearer | **deprecated** Get Junction History |
| GET | `/junction/{junction_id}/live-timing` | bearer | **deprecated** Get Live Timing |
| GET | `/junction/{junction_id}/status` | bearer | **deprecated** Get Junction Status |
| GET | `/junctions` | bearer | **deprecated** Get Junctions |
| POST | `/vehicle-detection` | device key | **deprecated** Log Vehicle Detection |

## users

| Method | Path | Auth | Summary |
|---|---|---|---|
| POST | `/api/v1/users/login` | none | Login |
| POST | `/api/v1/users/logout` | bearer | Logout |
| GET | `/api/v1/users/me` | bearer | Me |
| POST | `/api/v1/users/me/change-password` | bearer | Change Own Password |
| POST | `/api/v1/users/refresh-token` | none | Refresh Token |
| POST | `/api/v1/users/ws-ticket` | bearer | Websocket Ticket |
