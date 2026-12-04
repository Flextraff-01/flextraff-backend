"""
The one Supabase client for the whole process (A10, B19, B20).

All table access goes through repositories built on `get_client()` and runs the
synchronous supabase-py call in a worker thread via `run()` so a slow database
never blocks the event loop that also drives MQTT and WebSockets (A9).
"""

import asyncio
import logging
from typing import Any, Callable, Optional, TypeVar

from supabase import Client, create_client

from config import settings

logger = logging.getLogger(__name__)
T = TypeVar("T")

_client: Optional[Client] = None


class DatabaseUnavailable(RuntimeError):
    """The database could not be reached or returned an error (A3)."""


def get_client() -> Client:
    """Return the process-wide service-role client, creating it on first use."""
    global _client
    if _client is None:
        if not (settings.SUPABASE_URL and settings.SUPABASE_SERVICE_KEY):
            # No silent mock mode outside tests (B11)
            raise DatabaseUnavailable("Supabase is not configured (SUPABASE_URL / SUPABASE_SERVICE_KEY)")
        _client = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_KEY)
    return _client


def set_client(client: Any) -> None:
    """Install a fake client (tests only)."""
    global _client
    _client = client


class DatabaseConflict(RuntimeError):
    """A unique or foreign-key constraint rejected the write (maps to HTTP 409)."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


# Postgres SQLSTATEs that are the caller's fault, not an outage
_CONFLICT_CODES = {"23505": "unique_violation", "23503": "foreign_key_violation", "23514": "check_violation"}


async def run(fn: Callable[[Client], T]) -> T:
    """Run a blocking supabase-py call off the event loop, mapping failures to typed errors."""
    client = get_client()
    try:
        return await asyncio.to_thread(fn, client)
    except (DatabaseUnavailable, DatabaseConflict):
        raise
    except Exception as exc:  # postgrest APIError / httpx errors
        code = str(getattr(exc, "code", "") or "")
        if code in _CONFLICT_CODES:
            raise DatabaseConflict(getattr(exc, "message", str(exc)), _CONFLICT_CODES[code]) from exc
        logger.exception("Database call failed")
        raise DatabaseUnavailable(str(exc)) from exc
