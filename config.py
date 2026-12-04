"""
Application Configuration
Manages environment variables and configuration settings
"""

import base64
import json
import logging
import os
from typing import List, Optional

from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


def _split_csv(value: Optional[str], default: List[str]) -> List[str]:
    """Parse a comma-separated env var into a clean list, falling back to default."""
    if not value:
        return list(default)
    items = [item.strip().rstrip("/") for item in value.split(",")]
    return [item for item in items if item]


class Settings:
    """Application settings from environment variables"""

    # Supabase Configuration
    SUPABASE_URL: str = os.getenv("SUPABASE_URL", "")
    SUPABASE_SERVICE_KEY: str = os.getenv("SUPABASE_SERVICE_KEY", "")
    SUPABASE_ANON_KEY: str = os.getenv("SUPABASE_ANON_KEY", "")

    # JWT Configuration
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "")
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Application Configuration
    APP_NAME: str = "FlexTraff ATCS API"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "False").lower() == "true"
    # Railway injects PORT; 8001 is the local default the admin panel expects
    PORT: int = int(os.getenv("PORT", "8001"))

    # CORS Configuration (ALLOWED_ORIGINS is a comma-separated list)
    CORS_ORIGINS: List[str] = _split_csv(
        os.getenv("ALLOWED_ORIGINS"),
        default=[
            "https://flextraff-admin-panel.vercel.app",
            "https://flextraff-admin-panel-black.vercel.app",
        ],
    )

    # MQTT Configuration (defaults match the broker the Pi currently uses)
    MQTT_BROKER: str = os.getenv("MQTT_BROKER", "broker.hivemq.com")
    MQTT_PORT: int = int(os.getenv("MQTT_PORT", "1883"))
    MQTT_USERNAME: Optional[str] = os.getenv("MQTT_USERNAME") or None
    MQTT_PASSWORD: Optional[str] = os.getenv("MQTT_PASSWORD") or None

    # Logging Configuration
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

    # Two-factor authentication
    # TWO_FA_ENABLED=false skips email OTP and the authenticator code entirely
    # (password only). Meant for local development; keep it true in production.
    TWO_FA_ENABLED: bool = os.getenv("TWO_FA_ENABLED", "true").lower() != "false"

    # Email OTP (sent once, before authenticator-app setup) via Brevo's HTTP API.
    # Railway blocks outbound SMTP on non-Pro plans, so SMTP is not an option.
    BREVO_API_KEY: str = os.getenv("BREVO_API_KEY", "")
    EMAIL_SENDER_ADDRESS: str = os.getenv("EMAIL_SENDER_ADDRESS", "")
    EMAIL_SENDER_NAME: str = os.getenv("EMAIL_SENDER_NAME", "FlexTraff")
    EMAIL_OTP_TTL_MINUTES: int = int(os.getenv("EMAIL_OTP_TTL_MINUTES", "10"))

    @classmethod
    def validate(cls) -> None:
        """Validate critical settings"""
        
        if not cls.SUPABASE_URL:
            raise ValueError("SUPABASE_URL environment variable is required")
        if not cls.SUPABASE_SERVICE_KEY:
            raise ValueError("SUPABASE_SERVICE_KEY environment variable is required")

        _INSECURE_SECRETS = {
            "", "your-secret-key-change-in-production",
            "your_super_secret_key_here", "changeme", "secret",
        }
        if cls.JWT_SECRET_KEY in _INSECURE_SECRETS or len(cls.JWT_SECRET_KEY) < 32:
            raise ValueError("JWT_SECRET_KEY must be set to a random value of at least 32 characters")

        log = logging.getLogger(__name__)
        if not cls.TWO_FA_ENABLED:
            log.warning("TWO_FA_ENABLED=false: logins skip 2FA. Never use this in production.")
        elif not (cls.BREVO_API_KEY and cls.EMAIL_SENDER_ADDRESS):
            log.warning(
                "BREVO_API_KEY / EMAIL_SENDER_ADDRESS not set: first-time 2FA setup emails "
                "cannot be sent%s.",
                " (DEBUG is on, so codes are written to the log instead)" if cls.DEBUG else "",
            )

        role = _supabase_key_role(cls.SUPABASE_SERVICE_KEY)
        if role is not None and role != "service_role":
            # Warn rather than crash: with RLS enabled this key cannot read or write anything
            logging.getLogger(__name__).warning(
                "SUPABASE_SERVICE_KEY is a '%s' key, not service_role. "
                "Backend database access will fail once RLS is enabled.",
                role,
            )


def _supabase_key_role(key: str) -> Optional[str]:
    """Return the role claim of a legacy Supabase JWT key (no signature check), else None."""
    try:
        payload = key.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("role")
    except Exception:
        return None  # new-style sb_secret_ keys and anything unparseable


# Create settings instance
settings = Settings()
