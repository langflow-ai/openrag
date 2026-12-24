"""Offline tests for the connectors client."""

import json

import httpx
import pytest

from openrag_sdk import OpenRAGClient
from openrag_sdk.exceptions import NotFoundError, OpenRAGError, ValidationError
from openrag_sdk.models import ConnectorSyncResponse


class _Server:
    """Answers each request from a {(method, path): (status, payload)} table."""

    def __init__(self, routes: dict[tuple[str, str], tuple[int, dict]]):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0]
        status, payload = self.routes[(request.method, path)]
        return httpx.Response(status, json=payload)

    def body(self, index: int = -1) -> dict:
        return json.loads(self.requests[index].content)


def _client(server: _Server) -> OpenRAGClient:
    return OpenRAGClient(
        api_key="orag_test",
        base_url="http://openrag.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)),
    )


async def test_list_parses_capabilities_connections_and_fields():
    server = _Server(
        {
            ("GET", "/api/v1/connectors"): (
                200,
                {
                    "connectors": [
                        {
                            "type": "sharepoint_onprem",
                            "name": "SharePoint (on-prem)",
                            "kind": "bucket",
                            "available": True,
                            "capabilities": {
                                "sync_scopes": ["indexed", "files"],
                                "sync_modes": ["full"],
                                "connection_api": True,
                            },
                            "connections": [
                                {
                                    "connection_id": "c1",
                                    "name": "Intranet",
                                    "is_active": True,
                                    "created_at": "2026-12-01T10:00:00",
                                    "last_sync": None,
                                }
                            ],
                            "config_fields": [
                                {"name": "root_url", "type": "text", "required": True},
                                {
                                    "name": "username",
                                    "type": "secret",
                                    "required": True,
                                },
                                {
                                    "name": "password",
                                    "type": "secret",
                                    "required": True,
                                },
                                {"name": "domain", "type": "text", "required": False},
                                {
                                    "name": "site_paths",
                                    "type": "text",
                                    "required": True,
                                },
                            ],
                        },
                        {
                            "type": "google_drive",
                            "kind": "oauth",
                            "capabilities": {
                                "sync_scopes": ["indexed", "files", "all"]
                            },
                            "connections": [],
                        },
                    ]
                },
            )
        }
    )
    async with _client(server) as client:
        result = await client.connectors.list()

    onprem, drive = result.connectors
    assert onprem.capabilities.connection_api is True
    assert onprem.connections[0].connection_id == "c1"
    assert [field["name"] for field in onprem.config_fields] == [
        "root_url",
        "username",
        "password",
        "domain",
        "site_paths",
    ]
    assert drive.capabilities.connection_api is False
    assert drive.config_fields is None


async def test_sync_sends_only_the_options_given():
    server = _Server(
        {
            ("POST", "/api/v1/connectors/sharepoint_onprem/sync"): (
                202,
                {"status": "sync_started", "task_ids": ["t1", "t2"]},
            )
        }
    )
    async with _client(server) as client:
        result = await client.connectors.sync(
            "sharepoint_onprem",
            connection_id="c1",
            selected_files=["f1", {"id": "f2", "name": "b.pdf"}],
            filter_ids=["kf-1"],
        )
        await client.connectors.sync("sharepoint_onprem")

    assert result.task_ids == ["t1", "t2"]
    assert server.body(0) == {
        "connection_id": "c1",
        "selected_files": ["f1", {"id": "f2", "name": "b.pdf"}],
        "filter_ids": ["kf-1"],
    }
    assert server.body(1) == {}


@pytest.mark.parametrize("field", ["selected_files", "bucket_filter"])
async def test_empty_scope_list_is_rejected_before_the_request(field):
    server = _Server({})
    async with _client(server) as client:
        with pytest.raises(ValidationError, match=field):
            await client.connectors.sync("sharepoint_onprem", **{field: []})
    assert server.requests == []


async def test_sync_with_nothing_to_do_returns_no_files():
    server = _Server(
        {
            ("POST", "/api/v1/connectors/s3/sync"): (
                200,
                {"status": "no_files", "message": "No files to sync"},
            )
        }
    )
    async with _client(server) as client:
        result = await client.connectors.sync("s3", sync_all=True, max_files=5)
        assert await client.connectors.wait(result) == []

    assert result.status == "no_files" and result.task_ids == []
    assert server.body() == {"sync_all": True, "max_files": 5}


async def test_sync_reports_filter_membership():
    server = _Server(
        {
            ("POST", "/api/v1/connectors/s3/sync"): (
                200,
                {
                    "status": "no_files",
                    "message": "All indexed s3 files are up to date.",
                    "filter_ids": ["kf-1"],
                    "filters_applied": True,
                    "filters_skipped": 2,
                },
            )
        }
    )
    async with _client(server) as client:
        result = await client.connectors.sync("s3", filter_ids=["kf-1"])

    assert result.filters_applied is True
    assert result.filter_ids == ["kf-1"]
    assert result.filters_skipped == 2


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, ValidationError),
        (404, NotFoundError),
        (409, OpenRAGError),
        (422, ValidationError),
    ],
)
async def test_errors_map_to_sdk_exceptions(status, error):
    server = _Server(
        {("POST", "/api/v1/connectors/x/sync"): (status, {"error": "nope"})}
    )
    async with _client(server) as client:
        with pytest.raises(error, match="nope") as raised:
            await client.connectors.sync("x")
    assert raised.value.status_code == status
    assert raised.value.connection_id is None


async def test_create_conflict_keeps_the_connection_id():
    server = _Server(
        {
            ("POST", "/api/v1/connectors/installed_demo/connections"): (
                409,
                {
                    "error": "A installed_demo connection already exists",
                    "connection_id": "first",
                },
            )
        }
    )
    async with _client(server) as client:
        with pytest.raises(OpenRAGError, match="already exists") as raised:
            await client.connectors.create_connection(
                "installed_demo",
                config={
                    "endpoint": "https://intranet",
                    "username": "a",
                    "password": "p",
                },
            )

    assert raised.value.status_code == 409
    assert raised.value.connection_id == "first"


async def test_wait_polls_every_task():
    server = _Server(
        {
            ("GET", "/api/v1/tasks/t1"): (
                200,
                {"task_id": "t1", "status": "completed"},
            ),
            ("GET", "/api/v1/tasks/t2"): (200, {"task_id": "t2", "status": "failed"}),
        }
    )
    async with _client(server) as client:
        statuses = await client.connectors.wait(
            ConnectorSyncResponse(status="sync_started", task_ids=["t1", "t2"]),
            poll_interval=0,
        )

    assert [s.status for s in statuses] == ["completed", "failed"]


async def test_wait_times_out_across_all_tasks():
    server = _Server(
        {("GET", "/api/v1/tasks/t1"): (200, {"task_id": "t1", "status": "running"})}
    )
    async with _client(server) as client:
        with pytest.raises(TimeoutError):
            await client.connectors.wait(
                ConnectorSyncResponse(status="sync_started", task_ids=["t1", "t2"]),
                poll_interval=0.01,
                timeout=0.03,
            )


async def test_connection_methods_hit_the_connection_routes():
    base = "/api/v1/connectors/sharepoint_onprem/connections"
    server = _Server(
        {
            ("POST", base): (201, {"connection_id": "c1", "status": "connected"}),
            ("PATCH", base + "/c1"): (
                200,
                {"connection_id": "c1", "status": "connected"},
            ),
            ("POST", base + "/test"): (200, {"status": "ok"}),
        }
    )
    config = {"endpoint": "https://intranet", "username": "u", "password": "p"}
    async with _client(server) as client:
        created = await client.connectors.create_connection(
            "sharepoint_onprem", config=config, name="Intranet"
        )
        updated = await client.connectors.update_connection(
            "sharepoint_onprem", "c1", name="Renamed"
        )
        checked = await client.connectors.test_connection(
            "sharepoint_onprem", connection_id="c1"
        )

    assert created.connection_id == "c1" and updated.status == "connected"
    assert checked.status == "ok"
    assert server.body(0) == {"config": config, "name": "Intranet"}
    assert server.body(1) == {"name": "Renamed"}
    assert server.body(2) == {"config": {}, "connection_id": "c1"}


async def test_path_segments_are_escaped():
    server = _Server(
        {("PATCH", "/api/v1/connectors/a%2Fb/connections/c%2F1"): (404, {"error": "x"})}
    )
    async with _client(server) as client:
        with pytest.raises(NotFoundError):
            await client.connectors.update_connection("a/b", "c/1", name="n")
    assert (
        server.requests[0].url.raw_path == b"/api/v1/connectors/a%2Fb/connections/c%2F1"
    )
