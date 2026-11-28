from app.services.token_service import create_token, decode_token, TokenType

def test_refresh_token_rejected_as_access():
    assert decode_token(create_token(TokenType.REFRESH, 1), TokenType.ACCESS) is None

def test_setup_token_rejected_as_access():
    assert decode_token(create_token(TokenType.TWO_FA_SETUP, 1), TokenType.ACCESS) is None

def test_access_token_roundtrip():
    p = decode_token(create_token(TokenType.ACCESS, 5, {"role": "ADMIN"}), TokenType.ACCESS)
    assert p["sub"] == "5" and p["role"] == "ADMIN"

def test_validate_rejects_default_secret(monkeypatch):
    from config import Settings
    monkeypatch.setattr(Settings, "JWT_SECRET_KEY", "your-secret-key-change-in-production")
    import pytest
    with pytest.raises(ValueError):
        Settings.validate()