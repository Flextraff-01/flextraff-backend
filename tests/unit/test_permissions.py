"""Role hierarchy and junction-level access (S7, S8, B7, A7)."""

from types import SimpleNamespace

import pytest

from app.core import permissions
from app.core.permissions import Role, effective_level, grant_allowed_for_role


def _fake_db(monkeypatch, rows):
    async def run(fn):
        return SimpleNamespace(data=rows)

    monkeypatch.setattr(permissions.db, "run", run)


@pytest.mark.parametrize("role,level,ok", [
    ("OPERATOR", "OPERATOR", True),
    ("OPERATOR", "OBSERVER", True),
    ("OBSERVER", "OBSERVER", True),
    ("OBSERVER", "OPERATOR", False),  # A7
    ("ADMIN", "OPERATOR", False),     # admins need no grants
    ("operator", "operator", True),   # case-insensitive (B7)
])
def test_grant_allowed_for_role(role, level, ok):
    assert grant_allowed_for_role(role, level) is ok


async def test_admin_has_admin_level_everywhere(monkeypatch):
    _fake_db(monkeypatch, [])
    assert await effective_level({"id": 1, "role": "admin"}, 99) == Role.ADMIN  # S8: admins never denied


async def test_operator_without_grant_has_no_access(monkeypatch):
    _fake_db(monkeypatch, [])
    assert await effective_level({"id": 2, "role": "OPERATOR"}, 5) is None


async def test_effective_level_is_capped_by_role(monkeypatch):
    _fake_db(monkeypatch, [{"access_level": "OPERATOR"}])
    assert await effective_level({"id": 3, "role": "OBSERVER"}, 5) == Role.OBSERVER
    assert await effective_level({"id": 3, "role": "OPERATOR"}, 5) == Role.OPERATOR


async def test_accessible_ids(monkeypatch):
    _fake_db(monkeypatch, [{"junction_id": 3}, {"junction_id": 7}])
    assert await permissions.accessible_junction_ids({"id": 2, "role": "OBSERVER"}) == [3, 7]
    assert await permissions.accessible_junction_ids({"id": 1, "role": "ADMIN"}) is None
