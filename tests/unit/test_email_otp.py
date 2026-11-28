"""Email OTP: code issuing/verification and the /auth/2fa/email endpoints."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import two_factor_api
from app.services import email_otp_service as svc
from app.services.token_service import TokenType, create_token, decode_token


# ── service ─────────────────────────────────────────────────────────────────


def test_issue_and_verify_round_trip():
    token, code = svc.issue_code(42)
    assert len(code) == 6 and code.isdigit()
    assert svc.verify_code(token, code) == 42


def test_wrong_code_rejected():
    token, code = svc.issue_code(42)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    assert svc.verify_code(token, wrong) is None


def test_token_does_not_contain_code():
    token, code = svc.issue_code(7)
    payload = decode_token(token, TokenType.EMAIL_OTP)
    assert code not in str(payload)


def test_other_token_types_are_not_accepted():
    setup_token = create_token(TokenType.TWO_FA_SETUP, 42)
    assert svc.verify_code(setup_token, "123456") is None
    assert svc.user_id_from_token(setup_token) is None


@pytest.mark.parametrize(
    "email,masked",
    [("mananbagga0310@gmail.com", "m************0@gmail.com"), ("ab@x.io", "a*@x.io")],
)
def test_mask_email(email, masked):
    assert svc.mask_email(email) == masked


@pytest.mark.asyncio
async def test_start_requires_email():
    with pytest.raises(svc.EmailDeliveryError):
        await svc.start_for_user({"id": 1, "username": "u", "email": ""})


# ── endpoints ───────────────────────────────────────────────────────────────

USER = {"id": 42, "username": "manan.bagga", "full_name": "Manan", "email": "m@x.io",
        "is_active": True, "is_2fa_enabled": False}


@pytest.fixture
def client():
    two_factor_api._FAILED.clear()
    auth = MagicMock()
    chain = auth.supabase.table.return_value.select.return_value.eq.return_value.eq.return_value
    chain.execute.return_value.data = [dict(USER)]
    app = FastAPI()
    app.include_router(two_factor_api.router)
    with patch.object(two_factor_api, "get_auth_service", return_value=auth):
        yield TestClient(app)


def test_verify_correct_code_returns_setup_token(client):
    token, code = svc.issue_code(42)
    r = client.post("/auth/2fa/email/verify", json={"email_otp_token": token, "code": code})
    assert r.status_code == 200
    body = r.json()
    assert body["requires_2fa_setup"] is True
    assert decode_token(body["temp_token"], TokenType.TWO_FA_SETUP)["sub"] == "42"


def test_verify_wrong_code_then_rate_limited(client):
    token, code = svc.issue_code(42)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(5):
        assert client.post("/auth/2fa/email/verify",
                           json={"email_otp_token": token, "code": wrong}).status_code == 401
    # Even the right code is refused once the limit is hit
    r = client.post("/auth/2fa/email/verify", json={"email_otp_token": token, "code": code})
    assert r.status_code == 429


def test_resend_issues_new_token(client):
    token, _ = svc.issue_code(42)
    with patch.object(svc, "send_code", new=AsyncMock()) as send:
        r = client.post("/auth/2fa/email/resend", json={"email_otp_token": token})
    assert r.status_code == 200
    assert r.json()["email_otp_token"] != token
    send.assert_awaited_once()
    assert send.await_args.args[0] == "m@x.io"


# ── login routing ───────────────────────────────────────────────────────────


@pytest.fixture
def login_client():
    from app.api import user_api

    users = MagicMock()
    users.authenticate_user = AsyncMock()
    auth = MagicMock()
    auth.create_session = AsyncMock(return_value={"access_token": "a", "refresh_token": "r"})
    app = FastAPI()
    app.include_router(user_api.router)
    app.dependency_overrides[user_api.get_user_service] = lambda: users
    with patch.object(user_api, "get_auth_service", return_value=auth):
        yield TestClient(app), users, auth, user_api


def _login(c):
    return c.post("/api/v1/users/login", json={"username": "manan.bagga", "password": "pw-123456"})


def test_first_login_emails_a_code(login_client):
    c, users, _, user_api = login_client
    users.authenticate_user.return_value = dict(USER)
    with patch.object(svc, "send_code", new=AsyncMock()) as send:
        r = _login(c)
    assert r.status_code == 200
    assert r.json()["requires_email_otp"] is True and "temp_token" not in r.json()
    send.assert_awaited_once()


def test_enrolled_user_skips_email(login_client):
    c, users, _, _ = login_client
    users.authenticate_user.return_value = {**USER, "is_2fa_enabled": True}
    with patch.object(svc, "send_code", new=AsyncMock()) as send:
        r = _login(c)
    assert r.json()["requires_2fa"] is True
    send.assert_not_awaited()


def test_flag_off_logs_straight_in(login_client):
    c, users, auth, user_api = login_client
    users.authenticate_user.return_value = dict(USER)
    with patch.object(user_api.settings, "TWO_FA_ENABLED", False):
        r = _login(c)
    assert r.json()["access_token"] == "a"
    auth.create_session.assert_awaited_once()


def test_email_failure_returns_503(login_client):
    c, users, _, _ = login_client
    users.authenticate_user.return_value = dict(USER)
    with patch.object(svc, "send_code", new=AsyncMock(side_effect=svc.EmailDeliveryError("down"))):
        r = _login(c)
    assert r.status_code == 503
