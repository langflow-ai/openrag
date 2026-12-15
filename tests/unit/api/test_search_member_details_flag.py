"""Internal `POST /search`: the SharePoint group-member details flag reaches the UI.

Document Details only expands SharePoint on-prem groups when the top-level
`sharepoint_group_member_details_enabled` flag in the search response is `true`.
The connector tests stop at ACL creation and the frontend tests mock the flag,
so this is the one place that pins the backend half of that contract.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from api import search
from utils.opensearch_utils import DISK_SPACE_ERROR_MESSAGE, OpenSearchDiskSpaceError

FLAG_ENV = "OPENRAG_SHAREPOINT_GROUP_MEMBER_DETAILS_ENABLED"
FLAG_KEY = "sharepoint_group_member_details_enabled"

_RESULTS = [
    {
        "filename": "plan.docx",
        "text": "quarterly plan",
        "allowed_groups": ["Alpha Members"],
        "allowed_principal_labels": [{"principal": "group:alpha", "label": "Alpha Members"}],
    }
]
_WARNINGS = [{"code": "embedding_space_degraded", "message": "Semantic search is degraded."}]


def _set_flag(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(FLAG_ENV, raising=False)
    else:
        monkeypatch.setenv(FLAG_ENV, value)


def _search_service(*, result=None, raises=None):
    service = MagicMock()
    if raises is not None:
        service.search = AsyncMock(side_effect=raises)
    else:
        service.search = AsyncMock(return_value=result)
    return service


def _user():
    user = MagicMock()
    user.user_id = "user-1"
    user.jwt_token = "jwt"
    return user


async def _call(service, body=None):
    response = await search.search(
        body or search.SearchBody(query="plan"),
        search_service=service,
        session_manager=MagicMock(),
        user=_user(),
    )
    return response.status_code, json.loads(response.body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        pytest.param(None, False, id="unset"),
        pytest.param("false", False, id="disabled"),
        pytest.param("true", True, id="enabled"),
        pytest.param(" TRUE ", True, id="enabled-padded-uppercase"),
        pytest.param("1", True, id="enabled-1"),
        pytest.param("on", True, id="enabled-on"),
        pytest.param("not-a-bool", False, id="unrecognised"),
    ],
)
async def test_flag_reflects_setting_and_preserves_results(monkeypatch, env_value, expected):
    _set_flag(monkeypatch, env_value)
    service = _search_service(result={"results": list(_RESULTS), "warnings": list(_WARNINGS)})
    body = search.SearchBody(
        query="plan",
        filters={"connector_types": ["sharepoint_onprem"]},
        limit=5,
        scoreThreshold=0.2,
    )

    status_code, payload = await _call(service, body)

    assert status_code == 200
    # Identity check: the UI compares with `=== true`, so a truthy string would hide members.
    assert payload[FLAG_KEY] is expected
    assert payload["results"] == _RESULTS
    assert payload["warnings"] == _WARNINGS
    service.search.assert_awaited_once_with(
        "plan",
        user_id="user-1",
        jwt_token="jwt",
        filters={"connector_types": ["sharepoint_onprem"]},
        limit=5,
        score_threshold=0.2,
    )


@pytest.mark.asyncio
async def test_flag_added_when_service_reports_an_error_result(monkeypatch):
    _set_flag(monkeypatch, "true")
    service = _search_service(result={"results": [], "error": "Search service not available"})

    status_code, payload = await _call(service)

    assert status_code == 200
    assert payload == {
        "results": [],
        "error": "Search service not available",
        FLAG_KEY: True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_error"),
    [
        pytest.param(OpenSearchDiskSpaceError("full"), 507, DISK_SPACE_ERROR_MESSAGE, id="disk"),
        pytest.param(RuntimeError("boom"), 500, "boom", id="unexpected"),
    ],
)
async def test_failures_do_not_carry_the_flag(monkeypatch, exc, expected_status, expected_error):
    _set_flag(monkeypatch, "true")
    service = _search_service(raises=exc)

    status_code, payload = await _call(service)

    assert status_code == expected_status
    assert payload == {"error": expected_error}
