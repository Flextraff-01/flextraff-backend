"""JWT scoping (S3, S4, S15) and config validation (S5)."""

import jwt
import pytest

from app.services.token_service import ALGORITHM, TokenType, create_token, decode_token
from config import Settings, settings


@pytest.mark.parametrize("other", [TokenType.REFRESH, TokenType.TWO_FA_SETUP, TokenType.TWO_FA_VERIFY,
                                   TokenType.EMAIL_OTP, TokenType.WS])
def test_only_access_tokens_are_access_tokens(other):
    assert decode_token(create_token(other, 1), TokenType.ACCESS) is None


def test_access_token_roundtrip_and_reserved_claims_win():
    token = create_token(TokenType.ACCESS, 5, {"role": "ADMIN", "sid": 9, "type": "refresh", "sub": "1"})
    payload = decode_token(token, TokenType.ACCESS)
    assert payload["sub"] == "5" and payload["sid"] == 9 and payload["type"] == "access"


def test_alg_none_and_wrong_key_rejected():
    claims = jwt.decode(create_token(TokenType.ACCESS, 5), options={"verify_signature": False})
    forged_none = jwt.encode(claims, key=None, algorithm="none")
    assert decode_token(forged_none, TokenType.ACCESS) is None
    forged_key = jwt.encode(claims, "another-secret-" + "z" * 40, algorithm=ALGORITHM)
    assert decode_token(forged_key, TokenType.ACCESS) is None


def test_validate_rejects_default_secret(monkeypatch):
    monkeypatch.setattr(Settings, "JWT_SECRET_KEY", "your-secret-key-change-in-production")
    with pytest.raises(ValueError):
        Settings.validate()


def test_production_rejects_public_broker_and_no_2fa(monkeypatch):
    monkeypatch.setattr(Settings, "APP_ENV", "production")
    monkeypatch.setattr(Settings, "MQTT_ENABLED", True)
    monkeypatch.setattr(Settings, "MQTT_USERNAME", "u")
    monkeypatch.setattr(Settings, "MQTT_PASSWORD", "p")
    monkeypatch.setattr(Settings, "MQTT_BROKER", "broker.hivemq.com")
    with pytest.raises(ValueError, match="Public MQTT"):
        Settings.validate()
    monkeypatch.setattr(Settings, "MQTT_BROKER", "mqtt.internal")
    monkeypatch.setattr(Settings, "TWO_FA_ENABLED", False)
    with pytest.raises(ValueError, match="TWO_FA_ENABLED"):
        Settings.validate()


def test_test_settings_are_valid():
    Settings.validate()
    assert settings.APP_ENV == "test"
