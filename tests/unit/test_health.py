"""Smoke test: a request goes through the full ASGI stack without errors.

Catches dependency drift that breaks every request (for example FastAPI's
built-in telemetry against a newer opentelemetry-api), which unit tests that
call functions directly would miss.
"""

from fastapi.testclient import TestClient

import main


def test_liveness_returns_200():
    client = TestClient(main.app, raise_server_exceptions=False)
    response = client.get("/health/live")
    assert response.status_code == 200, response.text


def test_unknown_path_is_404_not_500():
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/definitely-not-a-route").status_code == 404
