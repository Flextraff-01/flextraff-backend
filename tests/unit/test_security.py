"""Password policy, hashing, secret encryption and log redaction (S1, S10, S11, B14, B16)."""

import logging

import pytest

from app.core import security
from app.core.logging_setup import RedactionFilter, redact
from app.core.ratelimit import LoginGuard


@pytest.mark.parametrize("pw,ok", [
    ("short", False),
    ("password123", False),
    ("x" * 73, False),            # bcrypt would silently truncate
    ("manan.bagga-rules", False),  # contains username
    ("Correct-Horse-9", True),
])
def test_password_policy(pw, ok):
    assert (security.password_problem(pw, "manan.bagga") is None) is ok


async def test_hash_and_verify():
    hashed = await security.hash_password("Correct-Horse-9")
    assert await security.verify_password("Correct-Horse-9", hashed)
    assert not await security.verify_password("wrong-password", hashed)
    # Unknown user: still runs bcrypt, still False (timing side channel, S11)
    assert not await security.verify_password("anything", None)


def test_totp_secret_encrypted_at_rest():
    enc = security.encrypt_secret("JBSWY3DPEHPK3PXP")
    assert enc.startswith("enc:v1:") and "JBSWY3DPEHPK3PXP" not in enc
    assert security.decrypt_secret(enc) == "JBSWY3DPEHPK3PXP"
    assert security.decrypt_secret("LEGACYPLAINTEXT") == "LEGACYPLAINTEXT"


def test_recovery_codes_are_unique_and_hash_normalised():
    codes = security.new_recovery_codes()
    assert len(set(codes)) == 10
    assert security.hash_recovery_code(codes[0]) == security.hash_recovery_code(" " + codes[0].upper())


def test_redaction():
    text = redact('login password="hunter2" token=abc.def Authorization: Bearer eyJhbGciOi.eyJzdWIi.sig status_code=500')
    assert "hunter2" not in text and "abc.def" not in text and "eyJhbGciOi" not in text
    assert "status_code=500" in text

    record = logging.LogRecord("x", logging.INFO, __file__, 1, "secret=%s", ("s3cr3t",), None)
    RedactionFilter().filter(record)
    assert "s3cr3t" not in record.getMessage()


def test_login_guard_locks_out_with_backoff():
    guard = LoginGuard(max_failures=3, base_lockout=60)
    for _ in range(2):
        guard.failure("user:a")
    guard.check("user:a")
    guard.failure("user:a")
    with pytest.raises(Exception) as exc:
        guard.check("user:a")
    assert exc.value.status_code == 429
    guard.success("user:a")
    guard.check("user:a")
