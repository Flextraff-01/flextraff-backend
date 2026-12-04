"""
Shared test setup.

Environment variables are set before any app module is imported, so no test
ever talks to the real Supabase project or MQTT broker (T3, T5).
"""

import os

os.environ.update({
    "APP_ENV": "test",
    "JWT_SECRET_KEY": "test-only-secret-" + "x" * 40,
    "SUPABASE_URL": "https://test-placeholder.supabase.co",
    # JWT-shaped dummy ({"role":"service_role"}); supabase-py validates the shape at import
    "SUPABASE_SERVICE_KEY": "eyJhbGciOiAiSFMyNTYifQ.eyJyb2xlIjogInNlcnZpY2Vfcm9sZSJ9.sig",
    "MQTT_ENABLED": "false",
    "MQTT_SIGNING_KEY": "test-signing-key-" + "y" * 32,
    "TOTP_ENCRYPTION_KEY": "ofaS3xPss0hp7gPDkjbcH3i5U1Z0edYTScyFlKqS7fo=",
    "DEVICE_API_KEYS": '{"pi-test": "device-key-123"}',
    "TWO_FA_ENABLED": "true",
    # Empty = use the built-in default list, regardless of a developer's local .env
    "ALLOWED_ORIGINS": "",
})

import pytest  # noqa: E402

from app.core import ratelimit  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """Lockout state is process-global; isolate tests from each other."""
    ratelimit.login_guard._state.clear()
    ratelimit.otp_guard._state.clear()
    ratelimit.public_limiter._events.clear()
    ratelimit.device_limiter._events.clear()
    yield


def make_user(**overrides):
    user = {
        "id": 42, "username": "manan.bagga", "full_name": "Manan", "email": "m@x.io",
        "role": "OPERATOR", "is_active": True, "is_2fa_enabled": False, "must_change_password": False,
        "last_login": None, "created_at": "2026-01-01T00:00:00+00:00", "updated_at": "2026-01-01T00:00:00+00:00",
    }
    user.update(overrides)
    return user
