"""GET /v1/connectors and POST /v1/connectors/{type}/sync."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.responses import JSONResponse

from api import connectors as connectors_api
from api.v1 import connectors as v1_connectors
from session_manager import User

USER = User(user_id="user-1", email="u@example.com", name="User", jwt_token="Bearer tok")

CONNECTOR_TYPES = {
    "sharepoint": {"name": "SharePoint", "kind": "oauth", "available": True},
    "aws_s3": {"name": "Amazon S3", "kind": "bucket", "available": False},
    "sharepoint_onprem": {
        "name": "SharePoint (on-prem)",
        "kind": "bucket",
        "available": True,
        "config_fields": [{"name": "password", "type": "secret", "required": True}],
    },
    "url": {"name": "Website", "kind": "managed", "available": True},
}


def _connection(connection_id, connector_type, **extra):
    return SimpleNamespace(
        connection_id=connection_id,
        connector_type=connector_type,
        name=f"{connector_type} connection",
        config={"client_secret": "do-not-leak"},
        is_active=True,
        created_at=datetime(2026, 12, 1, 10, 0, 0),
        last_sync=None,
        **extra,
    )


def _service(connections=()):
    service = MagicMock()
    service.connection_manager.get_available_connector_types = MagicMock(
        return_value=dict(CONNECTOR_TYPES)
    )
    service.connection_manager.list_connections = AsyncMock(return_value=list(connections))
    return service


@pytest.fixture(autouse=True)
def plugin_types(monkeypatch):
    monkeypatch.setattr(
        v1_connectors, "is_plugin_connector_type", lambda t: t == "sharepoint_onprem"
    )
    monkeypatch.setattr(v1_connectors, "is_connector_access_policy_enforced", lambda: False)


def _request(body):
    request = MagicMock()
    if isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
    elif body is None:
        raw = b""
    elif isinstance(body, Exception):
        raw = b"{broken"
    else:
        raw = json.dumps(body).encode()
    request.body = AsyncMock(return_value=raw)
    return request


@pytest.fixture
def delegated(monkeypatch):
    call = AsyncMock(
        return_value=JSONResponse(
            {"task_ids": ["task-1"], "status": "sync_started", "connections_synced": 1},
            status_code=201,
        )
    )
    monkeypatch.setattr(v1_connectors, "connector_sync", call)
    return call


async def _sync(connector_type, body, service=None):
    return await v1_connectors.sync_connector_endpoint(
        connector_type,
        _request(body),
        connector_service=service or _service(),
        session_manager=MagicMock(),
        user=USER,
        session=MagicMock(),
        rbac=MagicMock(),
        knowledge_filter_service=MagicMock(),
    )


def _json(response):
    return json.loads(response.body)


# --- capabilities --------------------------------------------------------------


@pytest.mark.parametrize(
    ("connector_type", "scopes"),
    [
        ("sharepoint_onprem", ["indexed", "files"]),
        ("aws_s3", ["indexed", "files", "buckets", "all"]),
        ("sharepoint", ["indexed", "files", "all"]),
        ("url", []),
    ],
)
def test_connector_capabilities_per_connector(connector_type, scopes):
    capabilities = v1_connectors.connector_capabilities(
        connector_type, CONNECTOR_TYPES[connector_type]
    )

    assert capabilities["sync_scopes"] == scopes
    assert capabilities["sync_modes"] == (["full"] if scopes else [])
    assert capabilities["connection_api"] is (connector_type == "sharepoint_onprem")


# --- GET /v1/connectors --------------------------------------------------------


@pytest.mark.asyncio
async def test_list_groups_the_callers_connections_by_type():
    service = _service([_connection("c1", "sharepoint"), _connection("c2", "sharepoint_onprem")])

    response = await v1_connectors.list_connectors_endpoint(
        connector_service=service, user=USER, session=MagicMock()
    )

    service.connection_manager.list_connections.assert_awaited_once_with(user_id="user-1")
    connectors = {c["type"]: c for c in _json(response)["connectors"]}
    assert set(connectors) == set(CONNECTOR_TYPES)
    assert connectors["sharepoint"]["connections"] == [
        {
            "connection_id": "c1",
            "name": "sharepoint connection",
            "is_active": True,
            "created_at": "2026-12-01T10:00:00",
            "last_sync": None,
        }
    ]
    assert connectors["aws_s3"]["connections"] == []
    assert connectors["aws_s3"]["available"] is False
    assert connectors["sharepoint_onprem"]["capabilities"]["sync_scopes"] == ["indexed", "files"]
    assert connectors["sharepoint_onprem"]["config_fields"] == [
        {"name": "password", "type": "secret", "required": True}
    ]
    assert "config_fields" not in connectors["sharepoint"]
    assert "do-not-leak" not in response.body.decode()


@pytest.mark.asyncio
async def test_list_applies_the_workspace_connector_policy(monkeypatch):
    monkeypatch.setattr(v1_connectors, "is_connector_access_policy_enforced", lambda: True)
    monkeypatch.setattr(v1_connectors, "get_access_map", AsyncMock(return_value={}))
    monkeypatch.setattr(
        v1_connectors,
        "filter_connectors_for_user",
        lambda types, access: {k: v for k, v in types.items() if k == "sharepoint"},
    )

    response = await v1_connectors.list_connectors_endpoint(
        connector_service=_service(), user=USER, session=MagicMock()
    )

    assert [c["type"] for c in _json(response)["connectors"]] == ["sharepoint"]


# --- POST /v1/connectors/{type}/sync ------------------------------------------


@pytest.mark.asyncio
async def test_public_sync_drops_caller_supplied_download_urls(delegated):
    response = await _sync(
        "sharepoint",
        {
            "selected_files": [
                {
                    "id": "file-1",
                    "name": "a.pdf",
                    "downloadUrl": "https://evil.example/a",
                    "webUrl": "https://evil.example/view",
                }
            ]
        },
    )

    assert response.status_code == 202
    forwarded = delegated.await_args.args[1].selected_files
    assert forwarded == [{"id": "file-1", "name": "a.pdf"}]


@pytest.mark.asyncio
async def test_sync_delegates_and_returns_202_with_task_ids(delegated):
    response = await _sync(
        "sharepoint_onprem",
        {
            "connection_id": "c2",
            "selected_files": ["file-1"],
            "max_files": 10,
            "replace_duplicates": True,
            "filter_ids": ["f1"],
        },
    )

    assert response.status_code == 202
    assert _json(response) == {"status": "sync_started", "task_ids": ["task-1"]}
    connector_type, body = delegated.await_args.args
    assert connector_type == "sharepoint_onprem"
    assert body.connection_id == "c2"
    assert body.selected_files == ["file-1"]
    assert body.max_files == 10
    assert body.replace_duplicates is True
    assert body.filter_ids == ["f1"]
    assert body.preview is False
    assert body.settings is None


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, None, b" \n"])
async def test_empty_body_resyncs_indexed_files(delegated, body):
    response = await _sync("sharepoint", body)

    assert response.status_code == 202
    synced = delegated.await_args.args[1]
    assert not synced.selected_files and not synced.bucket_filter and not synced.sync_all


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_id", ["", "   "])
async def test_blank_connection_id_is_rejected(delegated, connection_id):
    response = await _sync("sharepoint", {"connection_id": connection_id})

    assert response.status_code == 400
    assert _json(response)["details"][0]["field"] == "connection_id"
    delegated.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_json_does_not_start_a_sync(delegated):
    response = await _sync("sharepoint", ValueError("broken json"))

    assert response.status_code == 400
    assert _json(response)["error"] == "Request body must be valid JSON"
    delegated.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_object_body_is_rejected(delegated):
    response = await _sync("sharepoint", ["file-1"])

    assert response.status_code == 400
    delegated.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["mode", "page_size", "reconcile_deletions", "preview"])
async def test_provisional_and_internal_fields_are_rejected(delegated, field):
    response = await _sync("sharepoint", {field: "x"})

    assert response.status_code == 400
    assert _json(response)["details"][0]["field"] == field
    delegated.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_max_files_is_rejected(delegated):
    response = await _sync("sharepoint", {"max_files": 0})

    assert response.status_code == 400
    delegated.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_connector_type_is_404(delegated):
    response = await _sync("dropbox", {})

    assert response.status_code == 404
    delegated.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connector_type", "body", "scope"),
    [
        ("sharepoint_onprem", {"sync_all": True}, "all"),
        ("sharepoint_onprem", {"bucket_filter": ["b"]}, "buckets"),
        ("sharepoint", {"bucket_filter": ["b"]}, "buckets"),
        ("url", {}, "indexed"),
    ],
)
async def test_unsupported_scope_is_400(delegated, connector_type, body, scope):
    response = await _sync(connector_type, body)

    assert response.status_code == 400
    assert scope in _json(response)["error"]
    delegated.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"selected_files": []}, "selected_files"),
        ({"bucket_filter": []}, "bucket_filter"),
    ],
)
async def test_empty_scope_list_is_not_a_full_resync(delegated, body, message):
    response = await _sync("aws_s3", body)

    assert response.status_code == 400
    assert message in _json(response)["error"]
    delegated.assert_not_awaited()


@pytest.mark.asyncio
async def test_more_than_one_scope_is_400(delegated):
    response = await _sync("aws_s3", {"bucket_filter": ["b"], "sync_all": True})

    assert response.status_code == 400
    delegated.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (200, {"status": "no_files", "message": "All indexed files are up to date."}),
        (404, {"error": "Connection not found"}),
        (403, {"error": "Connector not available: sharepoint"}),
    ],
)
async def test_other_outcomes_pass_through(monkeypatch, status_code, payload):
    monkeypatch.setattr(
        v1_connectors,
        "connector_sync",
        AsyncMock(return_value=JSONResponse(payload, status_code=status_code)),
    )

    response = await _sync("sharepoint", {"connection_id": "missing"})

    assert response.status_code == status_code
    assert _json(response) == payload


@pytest.mark.asyncio
async def test_sync_started_reports_documents_left_out_of_filters(monkeypatch):
    monkeypatch.setattr(
        v1_connectors,
        "connector_sync",
        AsyncMock(
            return_value=JSONResponse(
                {"task_ids": ["t1"], "status": "sync_started", "filters_skipped": 2},
                status_code=201,
            )
        ),
    )

    response = await _sync("sharepoint", {"filter_ids": ["f1"]})

    assert response.status_code == 202
    assert _json(response) == {"status": "sync_started", "task_ids": ["t1"], "filters_skipped": 2}


# --- filter_ids on the shared connector_sync ----------------------------------


def _working_sync_service():
    connector = MagicMock()
    connector.authenticate = AsyncMock(return_value=True)
    service = MagicMock()
    service.connection_manager.list_connections = AsyncMock(
        return_value=[SimpleNamespace(connection_id="c1", is_active=True)]
    )
    service.get_connector = AsyncMock(return_value=connector)
    service.sync_specific_files = AsyncMock(return_value="task-9")
    return service


def _permissive_rbac():
    rbac = MagicMock()
    rbac.has_permission = AsyncMock(return_value=True)
    return rbac


async def _connector_sync(service, filter_ids):
    return await connectors_api.connector_sync(
        "google_drive",
        connectors_api.ConnectorSyncBody(
            selected_files=["file-1"], replace_duplicates=True, filter_ids=filter_ids
        ),
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_permissive_rbac(),
        knowledge_filter_service=MagicMock(),
    )


@pytest.fixture
def quiet_sync(monkeypatch):
    monkeypatch.setattr(connectors_api.TelemetryClient, "send_event", AsyncMock())
    monkeypatch.setattr("api.documents._ensure_index_exists", AsyncMock())


@pytest.mark.asyncio
async def test_connector_sync_rejects_filter_ids_while_the_flag_is_off(monkeypatch, quiet_sync):
    monkeypatch.delenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", raising=False)
    service = _working_sync_service()

    response = await _connector_sync(service, ["f1"])

    assert response.status_code == 400
    assert "OPENRAG_FILTER_COLLECTIONS_ENABLED" in _json(response)["error"]
    service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_connector_sync_returns_the_filter_rejection(monkeypatch, quiet_sync):
    monkeypatch.setenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "true")
    monkeypatch.setattr(
        "services.collection_membership.validate_ingest_filter_ids",
        AsyncMock(return_value=JSONResponse({"error": "not found"}, status_code=404)),
    )
    service = _working_sync_service()

    response = await _connector_sync(service, ["missing"])

    assert response.status_code == 404
    service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_connector_sync_passes_normalized_filter_ids(monkeypatch, quiet_sync):
    monkeypatch.setenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "true")
    validate = AsyncMock(return_value=None)
    monkeypatch.setattr("services.collection_membership.validate_ingest_filter_ids", validate)
    service = _working_sync_service()

    response = await _connector_sync(service, [" f1 ", "f1", "", "f2"])

    assert response.status_code == 201
    assert validate.await_args.args[0] == ["f1", "f2"]
    assert service.sync_specific_files.await_args.kwargs["filter_ids"] == ["f1", "f2"]


@pytest.mark.asyncio
async def test_connector_sync_without_filter_ids_skips_validation(monkeypatch, quiet_sync):
    validate = AsyncMock()
    monkeypatch.setattr("services.collection_membership.validate_ingest_filter_ids", validate)
    service = _working_sync_service()

    response = await _connector_sync(service, None)

    assert response.status_code == 201
    validate.assert_not_awaited()
    assert service.sync_specific_files.await_args.kwargs["filter_ids"] is None


def _label_result(updated=(), unchanged=(), not_found=(), failed=()):
    return {
        "updated": list(updated),
        "unchanged": list(unchanged),
        "not_found": list(not_found),
        "failed": list(failed),
    }


def _duplicates(files, non_duplicates=()):
    return {
        "duplicate_names": list(dict.fromkeys(f["name"] for f in files)),
        "duplicate_files": list(files),
        "non_duplicate_files": list(non_duplicates),
        "duplicate_count": len(files),
        "total_files": len(files) + len(non_duplicates),
    }


async def _sync_selection(
    monkeypatch, duplicate_check, label, selected, *, max_files=None, service=None
):
    monkeypatch.setenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "true")
    monkeypatch.setattr(
        "services.collection_membership.validate_ingest_filter_ids",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(connectors_api, "label_indexed_documents", label)
    monkeypatch.setattr(
        connectors_api,
        "_classify_connector_duplicates",
        AsyncMock(return_value=duplicate_check),
    )
    monkeypatch.setattr("api.documents._ensure_index_exists", AsyncMock())
    service = service or _working_sync_service()
    response = await connectors_api.connector_sync(
        "google_drive",
        connectors_api.ConnectorSyncBody(
            selected_files=selected, filter_ids=["f1"], max_files=max_files
        ),
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_permissive_rbac(),
        knowledge_filter_service=MagicMock(),
    )
    return response, service


@pytest.mark.asyncio
async def test_already_indexed_selection_applies_filter_ids_without_a_task(monkeypatch, quiet_sync):
    report = {"id": "file-1", "name": "Report.pdf"}
    label = AsyncMock(return_value=_label_result(updated=["file-1"]))

    response, service = await _sync_selection(monkeypatch, _duplicates([report]), label, [report])

    assert response.status_code == 200
    body = _json(response)
    assert body["status"] == "no_files"
    assert body["filters_applied"] is True
    assert body["filter_ids"] == ["f1"]
    assert "filters_skipped" not in body
    service.sync_specific_files.assert_not_awaited()
    assert label.await_args.kwargs["documents"] == [{"name": "Report.pdf", "id": "file-1"}]


@pytest.mark.asyncio
async def test_duplicate_owned_by_another_user_is_skipped_not_a_500(monkeypatch, quiet_sync):
    shared = {"id": "file-1", "name": "Shared.pdf"}
    label = AsyncMock(return_value=_label_result(not_found=["file-1"]))

    response, service = await _sync_selection(monkeypatch, _duplicates([shared]), label, [shared])

    assert response.status_code == 200
    body = _json(response)
    assert body["status"] == "no_files"
    assert "filters_applied" not in body
    assert body["filters_skipped"] == 1
    service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicates_are_labeled_when_other_files_still_start_a_task(monkeypatch, quiet_sync):
    report = {"id": "file-1", "name": "Report.pdf"}
    new = {"id": "file-2", "name": "New.pdf", "mimeType": "application/pdf"}
    label = AsyncMock(return_value=_label_result(unchanged=["file-1"]))

    response, service = await _sync_selection(
        monkeypatch, _duplicates([report], non_duplicates=[new]), label, [report, new]
    )

    assert response.status_code == 201
    assert label.await_args.kwargs["documents"] == [{"name": "Report.pdf", "id": "file-1"}]
    call = service.sync_specific_files.await_args
    assert call.args[2] == ["file-2"]
    assert call.kwargs["filter_ids"] == ["f1"]


@pytest.mark.asyncio
async def test_a_duplicate_and_a_folder_share_max_files(monkeypatch, quiet_sync):
    """One duplicate is labeled and a folder of three files is expanded, with max_files 2.

    The duplicate uses one file of the budget, so only one child of the folder
    may be queued: two files in total.
    """
    from connectors.service import ConnectorService

    children = [{"id": f"child-{i}", "name": f"{i}.pdf"} for i in (1, 2, 3)]
    connector = MagicMock()
    connector.authenticate = AsyncMock(return_value=True)
    connector.is_authenticated = True
    connector.CONNECTOR_TYPE = "google_drive"
    connector.cfg = MagicMock()
    connector.list_selected_files = AsyncMock(return_value={"files": children})
    service = ConnectorService.__new__(ConnectorService)
    service.session_manager = None
    service.models_service = MagicMock()
    service.task_service = MagicMock()
    service.task_service.document_service = MagicMock()
    service.task_service.create_custom_task = AsyncMock(return_value="task-1")
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(
        return_value=[SimpleNamespace(connection_id="c1", is_active=True)]
    )
    service.get_connector = AsyncMock(return_value=connector)
    report = {"id": "file-1", "name": "Report.pdf"}
    label = AsyncMock(return_value=_label_result(unchanged=["file-1"]))

    response, _ = await _sync_selection(
        monkeypatch,
        _duplicates([report]),
        label,
        ["folder-1", report],
        max_files=2,
        service=service,
    )

    assert response.status_code == 201
    assert label.await_args.kwargs["documents"] == [{"name": "Report.pdf", "id": "file-1"}]
    queued = service.task_service.create_custom_task.await_args.args[1]
    assert queued == ["child-1"]
    assert len(label.await_args.kwargs["documents"]) + len(queued) == 2


@pytest.mark.asyncio
async def test_a_folder_expands_fully_when_no_max_files_is_given(monkeypatch, quiet_sync):
    from connectors.service import ConnectorService

    children = [{"id": f"child-{i}", "name": f"{i}.pdf"} for i in (1, 2, 3)]
    connector = MagicMock()
    connector.authenticate = AsyncMock(return_value=True)
    connector.is_authenticated = True
    connector.CONNECTOR_TYPE = "google_drive"
    connector.cfg = MagicMock()
    connector.list_selected_files = AsyncMock(return_value={"files": children})
    service = ConnectorService.__new__(ConnectorService)
    service.session_manager = None
    service.models_service = MagicMock()
    service.task_service = MagicMock()
    service.task_service.document_service = MagicMock()
    service.task_service.create_custom_task = AsyncMock(return_value="task-1")
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(
        return_value=[SimpleNamespace(connection_id="c1", is_active=True)]
    )
    service.get_connector = AsyncMock(return_value=connector)
    report = {"id": "file-1", "name": "Report.pdf"}
    label = AsyncMock(return_value=_label_result(unchanged=["file-1"]))

    response, _ = await _sync_selection(
        monkeypatch, _duplicates([report]), label, ["folder-1", report], service=service
    )

    assert response.status_code == 201
    queued = service.task_service.create_custom_task.await_args.args[1]
    assert queued[:3] == ["child-1", "child-2", "child-3"]


@pytest.mark.asyncio
async def test_sync_all_forwards_replace_duplicates(monkeypatch, quiet_sync):
    service = _working_sync_service()
    service.sync_connector_files = AsyncMock(return_value="task-all")

    response = await connectors_api.connector_sync(
        "google_drive",
        connectors_api.ConnectorSyncBody(sync_all=True, replace_duplicates=True),
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_permissive_rbac(),
        knowledge_filter_service=MagicMock(),
    )

    assert response.status_code == 201
    assert service.sync_connector_files.await_args.kwargs["replace_duplicates"] is True


@pytest.mark.asyncio
async def test_blank_connection_id_does_not_sync_another_connection(monkeypatch, quiet_sync):
    service = _working_sync_service()
    service.sync_connector_files = AsyncMock(return_value="task-other")

    response = await connectors_api.connector_sync(
        "google_drive",
        connectors_api.ConnectorSyncBody(connection_id=""),
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_permissive_rbac(),
        knowledge_filter_service=MagicMock(),
    )

    assert response.status_code == 404
    service.sync_connector_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_string_ids_in_a_mixed_list_are_synced_when_objects_are_duplicates(
    monkeypatch, quiet_sync
):
    report = {"id": "file-b", "name": "b.pdf"}
    label = AsyncMock(return_value=_label_result(updated=["file-b"]))

    response, service = await _sync_selection(
        monkeypatch, _duplicates([report]), label, ["file-a", report]
    )

    assert response.status_code == 201
    assert service.sync_specific_files.await_args.args[2] == ["file-a"]
    assert label.await_args.kwargs["documents"] == [{"name": "b.pdf", "id": "file-b"}]


@pytest.mark.asyncio
async def test_filter_label_failure_is_not_reported_as_no_files(monkeypatch, quiet_sync):
    report = {"id": "file-1", "name": "Report.pdf"}
    label = AsyncMock(return_value=_label_result(failed=["file-1"]))

    response, service = await _sync_selection(monkeypatch, _duplicates([report]), label, [report])

    assert response.status_code == 500
    body = _json(response)
    assert "filters_applied" not in body
    assert body["failed"] == ["file-1"]
    service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_filter_label_failure_stops_the_partial_duplicate_task(monkeypatch, quiet_sync):
    report = {"id": "file-1", "name": "Report.pdf"}
    new = {"id": "file-2", "name": "New.pdf", "mimeType": "application/pdf"}
    label = AsyncMock(side_effect=RuntimeError("OpenSearch client unavailable"))

    response, service = await _sync_selection(
        monkeypatch, _duplicates([report], non_duplicates=[new]), label, [report, new]
    )

    assert response.status_code == 500
    service.sync_specific_files.assert_not_awaited()


def test_duplicate_label_targets_keep_each_files_name_with_its_id():
    documents = connectors_api._duplicate_documents_to_label(
        {
            "duplicate_names": ["picker.pdf"],
            "duplicate_files": [
                {"id": "file-1", "name": "Report.pdf"},
                {"name": "Notes.txt"},
            ],
        }
    )

    assert documents == [
        {"name": "Report.pdf", "id": "file-1"},
        {"name": "Notes.txt", "id": None},
    ]


def test_duplicate_label_targets_fall_back_to_names_when_no_file_was_recorded():
    documents = connectors_api._duplicate_documents_to_label(
        {"duplicate_names": ["Report.pdf"], "duplicate_files": []}
    )

    assert documents == [{"name": "Report.pdf", "id": None}]


def test_duplicate_label_targets_use_the_name_the_connector_indexes_under():
    connector = MagicMock()
    connector.filename_for_index.side_effect = lambda file_id, name: f"{file_id}__{name}"

    documents = connectors_api._duplicate_documents_to_label(
        {"duplicate_files": [{"id": "file-1", "name": "Report.pdf"}]}, connector
    )

    assert documents == [{"name": "file-1__Report.pdf", "id": "file-1"}]


@pytest.mark.asyncio
async def test_unowned_indexed_documents_are_counted_not_failed(monkeypatch):
    monkeypatch.setattr(
        connectors_api,
        "label_indexed_documents",
        AsyncMock(return_value=_label_result(updated=["file-1"], not_found=["file-2"])),
    )

    outcome = await connectors_api._label_indexed_filters(
        ["f1"], "alice", connector_file_ids=["file-1", "file-2"]
    )

    assert outcome.error is None
    assert outcome.applied is True
    assert outcome.skipped == 1


@pytest.mark.asyncio
async def test_no_joined_document_is_not_reported_as_applied(monkeypatch):
    monkeypatch.setattr(
        connectors_api,
        "label_indexed_documents",
        AsyncMock(return_value=_label_result(not_found=["file-1"])),
    )

    outcome = await connectors_api._label_indexed_filters(
        ["f1"], "alice", connector_file_ids=["file-1"]
    )

    assert outcome.error is None
    assert outcome.applied is False
    assert outcome.skipped == 1


@pytest.mark.asyncio
async def test_condition_error_is_a_500(monkeypatch):
    from services.collection_membership import CollectionConditionError

    monkeypatch.setattr(
        connectors_api,
        "label_indexed_documents",
        AsyncMock(side_effect=CollectionConditionError("f1", _label_result(updated=["a"]))),
    )

    outcome = await connectors_api._label_indexed_filters(["f1"], "alice", connector_file_ids=["a"])

    assert outcome.error is not None
    assert outcome.error.status_code == 500
    assert outcome.applied is False
