"""
Application Configuration
Manages environment variables and configuration settings
"""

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


# Create settings instance
settings = Settings()
