"""HTTP layer: auth on every route, error envelope, lockout, validation (S6, S11, S14, I6, M9, B9)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import main
from app.services import email_otp_service
from app.services.token_service import TokenType, create_token
from app.services.user_management_service import get_user_service
from tests.conftest import make_user


@pytest.fixture
def users():
    svc = MagicMock()
    svc.authenticate = AsyncMock(return_value=None)
    svc.verify_access_token = AsyncMock(return_value=None)
    svc.create_session = AsyncMock(return_value={
        "access_token": "acc", "refresh_token": "ref", "token_type": "bearer", "expires_in": 900,
        "user": {"id": 42}})
    svc.logout = AsyncMock()
    main.app.dependency_overrides[get_user_service] = lambda: svc
    with patch("app.middleware.auth_middleware.get_user_service", return_value=svc):
        yield svc
    main.app.dependency_overrides.clear()


@pytest.fixture
def client(users):
    return TestClient(main.app)  # no context manager: lifespan (DB, MQTT) does not run


def login(c, password="Correct-Horse-9"):
    return c.post("/api/v1/users/login", json={"username": "Manan.Bagga", "password": password})


# ── S6: nothing traffic-related is public any more ──────────────────────────


@pytest.mark.parametrize("method,path", [
    ("get", "/junctions"),
    ("get", "/junction/1/status"),
    ("get", "/junction/1/live-timing"),
    ("get", "/junction/1/history"),
    ("get", "/analytics/daily-summary"),
    ("post", "/calculate-timing"),
    ("get", "/api/v1/traffic/junctions"),
    ("get", "/api/v1/controls/1"),
    ("get", "/api/v1/data/logs"),
    ("get", "/api/v1/admin/users"),
])
def test_routes_require_a_token(client, method, path):
    kwargs = {"json": {"lane_counts": [1, 2, 3, 4]}} if method == "post" else {}
    r = getattr(client, method)(path, **kwargs)
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid or expired token"}  # I6: one error envelope


def test_device_endpoint_requires_device_key(client):
    body = {"junction_id": 1, "lane_number": 1, "fastag_id": "34161FA8203286D4"}
    assert client.post("/vehicle-detection", json=body).status_code == 401
    assert client.post("/vehicle-detection", json=body, headers={"X-Device-Key": "nope"}).status_code == 401


def test_validation_errors_use_detail(client):
    r = client.post("/api/v1/users/login", json={"username": "x"})
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)


# ── S11: lockout ─────────────────────────────────────────────────────────────


def test_login_lockout_after_repeated_failures(client, users):
    for _ in range(5):
        assert login(client, "wrong").status_code == 401
    users.authenticate.return_value = make_user()
    r = login(client)
    assert r.status_code == 429 and "Retry-After" in r.headers


# ── login routing ────────────────────────────────────────────────────────────


def test_enrolled_user_gets_pre_2fa_token_only(client, users):
    users.authenticate.return_value = make_user(is_2fa_enabled=True)
    body = login(client).json()
    assert body["requires_2fa"] is True and "access_token" not in body
    users.create_session.assert_not_awaited()  # B18: no session before 2FA


def test_first_login_emails_a_code(client, users):
    users.authenticate.return_value = make_user()
    with patch.object(email_otp_service, "send_code", new=AsyncMock()) as send:
        body = login(client).json()
    assert body["requires_email_otp"] is True
    send.assert_awaited_once()


def test_session_refresh_token_goes_to_httponly_cookie(client, users, monkeypatch):
    from config import Settings

    monkeypatch.setattr(Settings, "TWO_FA_ENABLED", False)
    users.authenticate.return_value = make_user()
    r = login(client)
    assert r.status_code == 200
    assert "refresh_token" not in r.json()  # F4: never visible to JavaScript
    cookie = r.headers["set-cookie"]
    assert "flextraff_refresh=ref" in cookie and "HttpOnly" in cookie and "Path=/api/v1/users" in cookie


# ── authenticated routes ─────────────────────────────────────────────────────


def auth(users, **user):
    users.verify_access_token.return_value = make_user(token_data={"sid": 1}, **user)
    return {"Authorization": "Bearer " + create_token(TokenType.ACCESS, 42, {"sid": 1})}


def test_observer_cannot_change_signal_controls(client, users, monkeypatch):
    from app.core import permissions

    monkeypatch.setattr(permissions, "effective_level", AsyncMock(return_value=permissions.Role.OBSERVER))
    import app.middleware.auth_middleware as am
    monkeypatch.setattr(am, "effective_level", permissions.effective_level)
    body = {"lane_1_green_time": 30, "lane_2_green_time": 30, "lane_3_green_time": 30, "lane_4_green_time": 30}
    r = client.post("/api/v1/controls/1/manual", json=body, headers=auth(users, role="OBSERVER"))
    assert r.status_code == 403


@pytest.mark.parametrize("body", [
    {"lane_1_green_time": 0, "lane_2_green_time": 30, "lane_3_green_time": 30, "lane_4_green_time": 30},
    {"lane_1_green_time": 30, "lane_2_green_time": 30, "lane_3_green_time": 30, "lane_4_green_time": 30,
     "yellow_time": 0},
    {"lane_1_green_time": 180, "lane_2_green_time": 180, "lane_3_green_time": 180, "lane_4_green_time": 180},
    {"lane_1_green_time": 30, "lane_2_green_time": 30, "lane_3_green_time": 30, "lane_4_green_time": 30,
     "expires_in_minutes": 999999},
])
def test_manual_override_bounds(client, users, body, monkeypatch):
    import app.middleware.auth_middleware as am
    from app.core.permissions import Role

    monkeypatch.setattr(am, "effective_level", AsyncMock(return_value=Role.ADMIN))
    r = client.post("/api/v1/controls/1/manual", json=body, headers=auth(users, role="ADMIN"))
    assert r.status_code == 422  # M9


def test_junction_body_is_validated(client, users):
    r = client.post("/api/v1/admin/junctions", headers=auth(users, role="ADMIN"),
                    json={"junction_name": "J", "city": "Jaipur", "latitude": 123})
    assert r.status_code == 422  # B9


def test_non_admin_cannot_use_admin_api(client, users):
    r = client.get("/api/v1/admin/users", headers=auth(users, role="OPERATOR"))
    assert r.status_code == 403


def test_logout_revokes_server_session(client, users):
    r = client.post("/api/v1/users/logout", headers=auth(users))
    assert r.status_code == 200
    users.logout.assert_awaited_once()


def test_calculate_timing_does_not_write_to_db(client, users):
    with patch("app.api.traffic_api.get_db_service") as dbs:
        r = client.post("/api/v1/traffic/calculate-timing", json={"lane_counts": [0, 0, 0, 0]},
                        headers=auth(users))
    assert r.status_code == 200 and r.json()["green_times"] == [15, 15, 15, 15]
    dbs.assert_not_called()


# ── S14: WebSocket ───────────────────────────────────────────────────────────


def test_websocket_rejects_missing_ticket_and_bad_origin(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/logs", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_text()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/logs", headers={"origin": "https://flextraff-admin-panel-black.vercel.app"}) as ws:
            ws.receive_text()


def test_old_panel_domain_is_not_allowed(client):
    """The stale panel copy on flextraff-admin-panel.vercel.app must not reach the API."""
    from config import settings

    old = "https://flextraff-admin-panel.vercel.app"
    current = "https://flextraff-admin-panel-black.vercel.app"
    assert old not in settings.CORS_ORIGINS and current in settings.CORS_ORIGINS

    def preflight(origin):
        return client.options("/api/v1/users/login", headers={
            "origin": origin, "access-control-request-method": "POST"})

    assert preflight(old).headers.get("access-control-allow-origin") is None
    assert preflight(current).headers.get("access-control-allow-origin") == current
