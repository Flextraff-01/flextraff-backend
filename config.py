"""
Application configuration.

The single source of settings for the backend (B25, I8, T8). Every module reads
`settings` from here; nothing else calls os.getenv. `.env.example` documents
every variable below.
"""

import base64
import json
import logging
import os
import socket
from typing import Dict, List, Optional

from dotenv import load_dotenv

load_dotenv()


def _split_csv(value: Optional[str], default: List[str]) -> List[str]:
    """Parse a comma-separated env var into a clean list, falling back to default."""
    if not value:
        return list(default)
    items = [item.strip().rstrip("/") for item in value.split(",")]
    return [item for item in items if item]


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _json_dict(name: str) -> Dict[str, str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} must be a JSON object") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return {str(k): str(v) for k, v in value.items()}


class Settings:
    """Application settings from environment variables."""

    # ── Environment ──────────────────────────────────────────────────────────
    # development | staging | production | test
    APP_ENV: str = os.getenv("APP_ENV", "development").strip().lower()
    APP_NAME: str = "FlexTraff ATCS API"
    APP_VERSION: str = "2.0.0"
    APP_DESCRIPTION: str = "Adaptive Traffic Control System for intelligent traffic management"
    DEBUG: bool = _bool("DEBUG", False)
    PORT: int = int(os.getenv("PORT", "8001"))
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()
    # json in production (one object per line for the platform log viewer), text locally
    LOG_FORMAT: str = os.getenv("LOG_FORMAT", "json" if APP_ENV == "production" else "text")
    # Display timezone for "today" and daily reports (B15)
    REPORT_TIMEZONE: str = os.getenv("REPORT_TIMEZONE", "Asia/Kolkata")

    # ── Supabase ─────────────────────────────────────────────────────────────
    SUPABASE_URL: str = os.getenv("SUPABASE_URL", "")
    SUPABASE_SERVICE_KEY: str = os.getenv("SUPABASE_SERVICE_KEY", "")

    # ── Auth ─────────────────────────────────────────────────────────────────
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "15"))
    REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
    # Fernet key used to encrypt TOTP secrets at rest (S10). Generate with:
    # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    TOTP_ENCRYPTION_KEY: str = os.getenv("TOTP_ENCRYPTION_KEY", "")
    # Refresh token cookie (F4). The admin panel and API are on different sites
    # unless you put them on one domain, so SameSite=None + Secure is the default.
    REFRESH_COOKIE_NAME: str = "flextraff_refresh"
    COOKIE_SECURE: bool = _bool("COOKIE_SECURE", APP_ENV != "development")
    COOKIE_SAMESITE: str = os.getenv("COOKIE_SAMESITE", "none" if APP_ENV != "development" else "lax").lower()
    COOKIE_DOMAIN: Optional[str] = os.getenv("COOKIE_DOMAIN") or None

    # Login brute-force protection (S11)
    LOGIN_MAX_FAILURES: int = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
    LOGIN_LOCKOUT_SECONDS: int = int(os.getenv("LOGIN_LOCKOUT_SECONDS", "300"))

    # Two-factor authentication
    # TWO_FA_ENABLED=false skips email OTP and the authenticator code entirely
    # (password only). Only honoured outside production.
    TWO_FA_ENABLED: bool = _bool("TWO_FA_ENABLED", True)
    BREVO_API_KEY: str = os.getenv("BREVO_API_KEY", "")
    EMAIL_SENDER_ADDRESS: str = os.getenv("EMAIL_SENDER_ADDRESS", "")
    EMAIL_SENDER_NAME: str = os.getenv("EMAIL_SENDER_NAME", "FlexTraff")
    EMAIL_OTP_TTL_MINUTES: int = int(os.getenv("EMAIL_OTP_TTL_MINUTES", "10"))

    # ── HTTP ─────────────────────────────────────────────────────────────────
    CORS_ORIGINS: List[str] = _split_csv(
        os.getenv("ALLOWED_ORIGINS"),
        # flextraff-admin-panel.vercel.app is an old copy of the panel in another
        # Vercel account (pre-2FA, fakes logins); it must not reach the API.
        default=["https://flextraff-admin-panel-black.vercel.app"],
    )
    # Regex for Vercel preview deployments (F30), e.g. ^https://flextraff-admin-panel-[a-z0-9-]+\.vercel\.app$
    CORS_ORIGIN_REGEX: Optional[str] = os.getenv("ALLOWED_ORIGIN_REGEX") or None
    # Device endpoints (/api/v1/traffic/vehicle-detection) authenticate with this
    # header value (S6). Map of device id -> key, JSON: {"pi-j1": "..."}.
    DEVICE_API_KEYS: Dict[str, str] = _json_dict("DEVICE_API_KEYS")

    # ── MQTT ─────────────────────────────────────────────────────────────────
    MQTT_BROKER: str = os.getenv("MQTT_BROKER", "localhost")
    MQTT_PORT: int = int(os.getenv("MQTT_PORT", "8883"))
    MQTT_TLS: bool = _bool("MQTT_TLS", True)
    MQTT_USERNAME: Optional[str] = os.getenv("MQTT_USERNAME") or None
    MQTT_PASSWORD: Optional[str] = os.getenv("MQTT_PASSWORD") or None
    # Fixed per instance so a restart resumes the same session (M8)
    MQTT_CLIENT_ID: str = os.getenv("MQTT_CLIENT_ID") or f"flextraff-backend-{APP_ENV}-{socket.gethostname()}"
    # Per-environment namespace (M2): flextraff/production/..., flextraff/staging/...
    MQTT_TOPIC_PREFIX: str = os.getenv("MQTT_TOPIC_PREFIX", f"flextraff/{APP_ENV}").strip("/")
    # Several backend instances share the request topic so each request is answered once (M7)
    MQTT_SHARED_GROUP: Optional[str] = os.getenv("MQTT_SHARED_GROUP", "flextraff-backend") or None
    # HMAC key(s) signing every plan sent to and every request received from the edge (M1, E4).
    # MQTT_DEVICE_KEYS overrides per junction: {"1": "key-for-junction-1"}.
    MQTT_SIGNING_KEY: str = os.getenv("MQTT_SIGNING_KEY", "")
    MQTT_DEVICE_KEYS: Dict[str, str] = _json_dict("MQTT_DEVICE_KEYS")
    MQTT_ENABLED: bool = _bool("MQTT_ENABLED", True)

    # ── Observability ────────────────────────────────────────────────────────
    SENTRY_DSN: str = os.getenv("SENTRY_DSN", "")
    # Days of system_logs / lane_readings to keep (D11)
    LOG_RETENTION_DAYS: int = int(os.getenv("LOG_RETENTION_DAYS", "30"))
    READINGS_RETENTION_DAYS: int = int(os.getenv("READINGS_RETENTION_DAYS", "180"))

    @classmethod
    def is_production(cls) -> bool:
        return cls.APP_ENV == "production"

    @classmethod
    def validate(cls) -> None:
        """Fail fast on unsafe or incomplete configuration (S5, B11)."""
        log = logging.getLogger(__name__)
        if cls.APP_ENV not in {"development", "staging", "production", "test"}:
            raise ValueError("APP_ENV must be development, staging, production or test")

        if not cls.SUPABASE_URL:
            raise ValueError("SUPABASE_URL environment variable is required")
        if not cls.SUPABASE_SERVICE_KEY:
            raise ValueError("SUPABASE_SERVICE_KEY environment variable is required")

        insecure = {
            "", "your-secret-key-change-in-production", "your_super_secret_key_here",
            "changeme", "secret", "change-me-to-a-long-random-value",
        }
        if cls.JWT_SECRET_KEY in insecure or len(cls.JWT_SECRET_KEY) < 32:
            raise ValueError("JWT_SECRET_KEY must be set to a random value of at least 32 characters")

        if cls.COOKIE_SAMESITE not in {"lax", "strict", "none"}:
            raise ValueError("COOKIE_SAMESITE must be lax, strict or none")
        if cls.COOKIE_SAMESITE == "none" and not cls.COOKIE_SECURE:
            raise ValueError("COOKIE_SAMESITE=none requires COOKIE_SECURE=true")

        if cls.is_production():
            if not cls.TWO_FA_ENABLED:
                raise ValueError("TWO_FA_ENABLED=false is not allowed in production")
            if not cls.TOTP_ENCRYPTION_KEY:
                raise ValueError("TOTP_ENCRYPTION_KEY is required in production")
            if cls.MQTT_ENABLED:
                if not cls.MQTT_TLS:
                    raise ValueError("MQTT_TLS must be true in production")
                if not (cls.MQTT_USERNAME and cls.MQTT_PASSWORD):
                    raise ValueError("MQTT_USERNAME and MQTT_PASSWORD are required in production")
                if len(cls.MQTT_SIGNING_KEY) < 32 and not cls.MQTT_DEVICE_KEYS:
                    raise ValueError("MQTT_SIGNING_KEY (>= 32 chars) or MQTT_DEVICE_KEYS is required in production")
                if cls.MQTT_BROKER in {"broker.hivemq.com", "test.mosquitto.org", "broker.emqx.io"}:
                    raise ValueError("Public MQTT brokers are not allowed in production")
            if any(o.startswith("http://localhost") for o in cls.CORS_ORIGINS):
                log.warning("ALLOWED_ORIGINS contains localhost in production")
        else:
            if not cls.TWO_FA_ENABLED:
                log.warning("TWO_FA_ENABLED=false: logins skip 2FA. Never use this in production.")
            if not cls.TOTP_ENCRYPTION_KEY:
                log.warning("TOTP_ENCRYPTION_KEY not set: TOTP secrets are stored unencrypted.")

        if cls.TWO_FA_ENABLED and not (cls.BREVO_API_KEY and cls.EMAIL_SENDER_ADDRESS):
            log.warning(
                "BREVO_API_KEY / EMAIL_SENDER_ADDRESS not set: first-time 2FA setup emails "
                "cannot be sent%s.",
                " (DEBUG is on, so codes are written to the log instead)" if cls.DEBUG else "",
            )

        role = _supabase_key_role(cls.SUPABASE_SERVICE_KEY)
        if role is not None and role != "service_role":
            log.warning(
                "SUPABASE_SERVICE_KEY is a '%s' key, not service_role. "
                "Backend database access fails while RLS is enabled.",
                role,
            )

    @classmethod
    def two_fa_required(cls) -> bool:
        return cls.TWO_FA_ENABLED or cls.is_production()


def _supabase_key_role(key: str) -> Optional[str]:
    """Return the role claim of a legacy Supabase JWT key (no signature check), else None."""
    try:
        payload = key.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("role")
    except Exception:
        return None  # new-style sb_secret_ keys and anything unparseable


settings = Settings()
