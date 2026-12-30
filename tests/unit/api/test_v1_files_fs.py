"""HTTP surface of /v1/files/find, /grep and /read, and their MCP tools."""

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import dependencies
from api.v1 import files as v1_files
from app.routes.public_v1 import register_public_v1_routes
from mcp_http.server import create_mcp_server
from services.knowledge_fs_service import KnowledgeFsError
from session_manager import User


def _user_dependency(handler):
    return handler.__defaults__[-1].dependency


@pytest.fixture
def service():
    return AsyncMock()


@pytest.fixture
def filter_service():
    mock = AsyncMock()
    mock.get_knowledge_filter.return_value = {
        "success": True,
        "filter": {
            "query_data": {"filters": {"data_sources": ["a.md"], "owners": ["*"], "labels": ["c"]}}
        },
    }
    return mock


@pytest.fixture
def client(service, filter_service):
    app = FastAPI()
    register_public_v1_routes(app)
    app.dependency_overrides[dependencies.get_knowledge_fs_service] = lambda: service
    app.dependency_overrides[dependencies.get_knowledge_filter_service] = lambda: filter_service
    user = User(user_id="u1", email="u@example.com", name="U")
    user.jwt_token = "jwt"
    for handler in (v1_files.find_files, v1_files.grep_files, v1_files.read_file):
        app.dependency_overrides[_user_dependency(handler)] = lambda: user
    return TestClient(app)


@pytest.mark.parametrize(
    ("handler", "permission"),
    [
        (v1_files.find_files, "knowledge:read:own"),
        (v1_files.grep_files, "search:use"),
        (v1_files.read_file, "search:use"),
    ],
)
def test_permissions(handler, permission):
    cells = [cell.cell_contents for cell in _user_dependency(handler).__closure__]
    assert cells == [permission]


def test_grep_passes_identity_and_merged_filters(client, service):
    service.grep.return_value = {"matches": []}
    response = client.post(
        "/v1/files/grep",
        json={
            "pattern": "x",
            "regex": True,
            "filter_id": "f1",
            "filters": {"data_sources": ["b.md"]},
        },
    )
    assert response.status_code == 200
    kwargs = service.grep.await_args.kwargs
    assert (kwargs["user_id"], kwargs["jwt_token"], kwargs["is_regex"]) == ("u1", "jwt", True)
    assert kwargs["filters"] == {"data_sources": ["b.md"], "labels": ["c"]}


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, {"data_sources": ["a.md"], "labels": ["c"]}),
        ({"filters": {}}, {}),
        ({"filters": None}, {}),
    ],
)
def test_explicit_empty_filters_clear_the_saved_ones(client, service, extra, expected):
    service.find.return_value = {"files": []}
    client.post("/v1/files/find", json={"pattern": "*", "filter_id": "f1", **extra})
    assert service.find.await_args.kwargs["filters"] == expected


def test_unknown_filter_is_404(client, filter_service):
    filter_service.get_knowledge_filter.return_value = {"success": False}
    response = client.post("/v1/files/find", json={"pattern": "*", "filter_id": "nope"})
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("find", {"pattern": ""}),
        ("find", {"pattern": "*", "limit": 201}),
        ("grep", {"pattern": "x", "context": 11}),
        ("grep", {"pattern": "x", "max_matches": 0}),
        ("grep", {"pattern": "x", "filters": {"created_after": "yesterday"}}),
        ("read", {}),
        ("read", {"filename": "a", "start_line": 5, "end_line": 4}),
    ],
)
def test_invalid_bodies_are_422(client, path, body):
    assert client.post(f"/v1/files/{path}", json=body).status_code == 422


@pytest.mark.parametrize(
    ("error", "status", "payload"),
    [
        (
            KnowledgeFsError("Ambiguous", 409, candidates=[1]),
            409,
            {"error": "Ambiguous", "candidates": [1]},
        ),
        (RuntimeError("AuthenticationException(401)"), 401, None),
        (RuntimeError("secret host detail"), 500, {"error": "Failed to read file"}),
    ],
)
def test_errors(client, service, error, status, payload):
    service.read.side_effect = error
    response = client.post("/v1/files/read", json={"filename": "a"})
    assert response.status_code == status
    if payload:
        assert response.json() == payload


@pytest.mark.asyncio
async def test_mcp_tools_are_named(client):
    tools = {tool.name for tool in await create_mcp_server(client.app).list_tools()}
    assert {"openrag_find_files", "openrag_grep", "openrag_read_file"} <= tools
