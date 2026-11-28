"""Junction-scoping rules for the /api/v1/data endpoints."""

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.api import data_api


def _fake_sb(junction_ids):
    sb = MagicMock()
    chain = sb.table.return_value.select.return_value.eq.return_value
    chain.execute.return_value.data = [{"junction_id": j} for j in junction_ids]
    return sb


def test_admin_sees_all_junctions():
    sb = _fake_sb([])
    assert data_api.accessible_junction_ids({"id": 1, "role": "ADMIN"}, sb) is None
    sb.table.assert_not_called()


def test_operator_limited_to_assigned_junctions():
    sb = _fake_sb([3, 7])
    assert data_api.accessible_junction_ids({"id": 2, "role": "OPERATOR"}, sb) == [3, 7]


def test_unassigned_junction_is_forbidden():
    sb = _fake_sb([3])
    with pytest.raises(HTTPException) as exc:
        data_api._assert_junction_access({"id": 2, "role": "OBSERVER"}, sb, 9)
    assert exc.value.status_code == 403


def test_scope_query_without_access_returns_no_rows():
    sb = _fake_sb([])
    query = MagicMock()
    _, has_access = data_api._scope_query(query, {"id": 2, "role": "OPERATOR"}, sb, None)
    assert has_access is False
    query.in_.assert_not_called()


def test_scope_query_filters_to_allowed_ids():
    sb = _fake_sb([4, 5])
    query = MagicMock()
    scoped, has_access = data_api._scope_query(query, {"id": 2, "role": "OPERATOR"}, sb, None)
    assert has_access is True
    query.in_.assert_called_once_with("junction_id", [4, 5])
    assert scoped is query.in_.return_value
