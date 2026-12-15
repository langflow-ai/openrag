"""Unit tests for `reconcile_orphans_for_connector_type` in `src/api/connectors.py`.

The orphan-deletion safety net must:
- compute orphans from indexed IDs minus the union of active remote IDs,
- abort on unauthenticated or failing connector listings,
- preserve files present in any active connection,
- enumerate visible chunks with the user-scoped client, then delete by primary
  ID with the trusted backend OpenSearch client,
- match BOTH `document_id` and `connector_file_id` so orphan deletion covers
  chunks from either ingest layout (see connectors.chunk_cleanup).
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def _rbac_allowing(*perms: str):
    """RBAC stub granting exactly `perms`.

    Unit tests run with OPENRAG_RBAC_ENFORCE=true (tests/unit/conftest.py), so
    permission checks are live and every sync now resolves
    knowledge:delete:anonymous to decide whether ownerless chunks may be
    deleted — see delete_orphan_documents.
    """
    rbac = MagicMock()
    granted = set(perms)

    async def has_permission(user_id, perm, role_override=None):
        return perm in granted

    rbac.has_permission = AsyncMock(side_effect=has_permission)
    return rbac


ROOT = Path(__file__).resolve().parent.parent.parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _make_connection(connection_id: str, is_active: bool = True):
    return SimpleNamespace(connection_id=connection_id, is_active=is_active)


def _make_connector(remote_file_ids, *, authenticated=True, raise_on_list=False):
    connector = MagicMock()
    connector.is_authenticated = authenticated
    response = {"files": [{"id": fid} for fid in remote_file_ids]}
    if raise_on_list:
        connector.list_files = AsyncMock(side_effect=RuntimeError("graph 503"))
        connector.list_selected_files = AsyncMock(side_effect=RuntimeError("graph 503"))
    else:
        connector.list_files = AsyncMock(return_value=response)
        connector.list_selected_files = AsyncMock(return_value=response)
    return connector


def _make_service(connections, connector_lookup):
    service = MagicMock()
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(return_value=connections)

    async def _get_connector(connection_id):
        return connector_lookup.get(connection_id)

    service.get_connector = AsyncMock(side_effect=_get_connector)
    return service


def _make_opensearch_client(chunk_ids: list[str] | None = None):
    client = AsyncMock()
    hits = [{"_id": cid} for cid in (chunk_ids or [])]
    client.search = AsyncMock(return_value={"_scroll_id": None, "hits": {"hits": hits}})
    client.delete = AsyncMock(return_value={"result": "deleted"})
    client.delete_by_query = AsyncMock()
    return client


def _make_session_manager(opensearch_client):
    sm = MagicMock()
    sm.get_user_opensearch_client = MagicMock(return_value=opensearch_client)
    return sm


def _json(response):
    return json.loads(response.body.decode())


def _patch_write_client(monkeypatch, *, delete_side_effect=None):
    write_client = AsyncMock()
    write_client.delete = AsyncMock(
        side_effect=delete_side_effect,
        return_value={"result": "deleted"},
    )
    write_client.delete_by_query = AsyncMock()
    monkeypatch.setattr("config.settings.clients.opensearch", write_client)
    monkeypatch.setattr("api.connectors.get_index_name", lambda: "test-index")
    return write_client


@pytest.mark.asyncio
async def test_empty_existing_file_ids_returns_empty_without_calls():
    from api.connectors import reconcile_orphans_for_connector_type

    service = MagicMock()
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock()
    sm = _make_session_manager(AsyncMock())

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=[],
    )

    assert result == []
    service.connection_manager.list_connections.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_active_connections_skips_reconcile():
    from api.connectors import reconcile_orphans_for_connector_type

    inactive = [_make_connection("c1", is_active=False)]
    service = _make_service(inactive, connector_lookup={})
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_unauthenticated_connection_aborts_pass():
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=[], authenticated=False)
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []
    connector.list_files.assert_not_awaited()
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_listing_exception_aborts_pass():
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=[], raise_on_list=True)
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_orphans_skips_delete_call():
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a", "b"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_happy_path_deletes_orphans(monkeypatch):
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a", "c"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-1", "chunk-b-2"])
    write_client = _patch_write_client(monkeypatch)
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b", "c"],
    )

    assert result == ["b"]
    opensearch_client.delete_by_query.assert_not_awaited()
    write_client.delete_by_query.assert_not_awaited()
    opensearch_client.delete.assert_not_awaited()

    search_body = opensearch_client.search.await_args.kwargs["body"]
    shoulds = search_body["query"]["bool"]["filter"][0]["bool"]["should"]
    fields = {next(iter(c["terms"])): next(iter(c["terms"].values())) for c in shoulds}
    assert fields == {
        "document_id": ["b"],
        "connector_file_id": ["b"],
        "connector_file_id.keyword": ["b"],
    }
    assert [call.kwargs["id"] for call in write_client.delete.await_args_list] == [
        "chunk-b-1",
        "chunk-b-2",
    ]


@pytest.mark.asyncio
async def test_happy_path_private_scopes_to_owner_or_ownerless(monkeypatch):
    """With knowledge:delete:anonymous, cleanup covers "owned by me OR ownerless".

    The ownerless branch matters for COS: a file ingested with the share-all
    toggle has no owner field, and sync has no record of that, so an owner-only
    filter would leave its chunks behind after the object is deleted at source.
    Another user's private document stays out of scope via the owner term.
    """
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-1"])
    _patch_write_client(monkeypatch)
    sm = _make_session_manager(opensearch_client)

    await reconcile_orphans_for_connector_type(
        connector_type="google_drive",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
        allow_anonymous_delete=True,
    )

    search_body = opensearch_client.search.await_args.kwargs["body"]
    filters = search_body["query"]["bool"]["filter"]
    assert {"term": {"connector_type": "google_drive"}} in filters
    assert {
        "bool": {
            "should": [
                {"term": {"owner": "alice"}},
                {"bool": {"must_not": {"exists": {"field": "owner"}}}},
            ],
            "minimum_should_match": 1,
        }
    } in filters


@pytest.mark.asyncio
async def test_happy_path_shared_scopes_to_ownerless(monkeypatch):
    """Shared orphan cleanup must filter by connector_type and ownerless chunks."""
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-1"])
    _patch_write_client(monkeypatch)
    sm = _make_session_manager(opensearch_client)

    await reconcile_orphans_for_connector_type(
        connector_type="ibm_cos",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
        shared=True,
        allow_anonymous_delete=True,
    )

    search_body = opensearch_client.search.await_args.kwargs["body"]
    filters = search_body["query"]["bool"]["filter"]
    assert {"term": {"connector_type": "ibm_cos"}} in filters
    assert {"bool": {"must_not": {"exists": {"field": "owner"}}}} in filters
    assert {"term": {"owner": "alice"}} not in filters


@pytest.mark.asyncio
async def test_delete_failure_does_not_raise(monkeypatch):
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-1"])
    _patch_write_client(monkeypatch, delete_side_effect=RuntimeError("opensearch unavailable"))
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []


@pytest.mark.asyncio
async def test_multi_connection_union_preserves_files_present_in_any_connection():
    from api.connectors import reconcile_orphans_for_connector_type

    conn_a = _make_connection("conn-a")
    conn_b = _make_connection("conn-b")
    connector_a = _make_connector(remote_file_ids=["a"])
    connector_b = _make_connector(remote_file_ids=["b"])
    service = _make_service(
        [conn_a, conn_b],
        connector_lookup={"conn-a": connector_a, "conn-b": connector_b},
    )
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_multi_connection_one_offline_aborts_even_if_other_succeeds():
    from api.connectors import reconcile_orphans_for_connector_type

    conn_a = _make_connection("conn-a")
    conn_b = _make_connection("conn-b")
    connector_a = _make_connector(remote_file_ids=["a"])
    connector_b = _make_connector(remote_file_ids=[], authenticated=False)
    service = _make_service(
        [conn_a, conn_b],
        connector_lookup={"conn-a": connector_a, "conn-b": connector_b},
    )
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
    )

    assert result == []
    opensearch_client.delete.assert_not_awaited()


def _register_connector_type(monkeypatch, connector_type, *, requires_confirmed_deletion):
    """Make the registry resolve `connector_type` to a class declaring the flag,
    leaving every other type to the real registry."""
    from connectors import registry
    from connectors.base import BaseConnector

    real = registry.get_connector_class
    cls = type(
        "FakeConnector",
        (),
        {
            "CONNECTOR_TYPE": connector_type,
            "REQUIRES_CONFIRMED_DELETION": requires_confirmed_deletion,
            "SYNC_REPLACES_DUPLICATES": BaseConnector.SYNC_REPLACES_DUPLICATES,
            "CHANGE_DETECTION": BaseConnector.CHANGE_DETECTION,
        },
    )
    monkeypatch.setattr(
        registry,
        "get_connector_class",
        lambda t: cls if t == connector_type else real(t),
    )


@pytest.mark.asyncio
async def test_confirmed_deletion_connector_only_deletes_confirmed_missing_files(monkeypatch):
    """A connector declaring REQUIRES_CONFIRMED_DELETION: absence from the
    listing alone (e.g. a permission-trimmed library) never deletes; only a
    file the source confirms missing does."""
    from api.connectors import reconcile_orphans_for_connector_type

    _register_connector_type(monkeypatch, "confirming", requires_confirmed_deletion=True)
    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["visible"])
    connector.is_definitively_missing = AsyncMock(side_effect=lambda fid: fid == "deleted")
    service = _make_service([conn], {"c1": connector})
    client = _make_opensearch_client(chunk_ids=["chunk-deleted"])
    write_client = _patch_write_client(monkeypatch)

    result = await reconcile_orphans_for_connector_type(
        connector_type="confirming",
        user_id="alice",
        connector_service=service,
        session_manager=_make_session_manager(client),
        jwt_token=None,
        existing_file_ids=["visible", "scope-trimmed", "deleted"],
    )

    assert result == ["deleted"]
    assert connector.is_definitively_missing.await_count == 2
    shoulds = client.search.await_args.kwargs["body"]["query"]["bool"]["filter"][0]["bool"][
        "should"
    ]
    assert {tuple(next(iter(term["terms"].values()))) for term in shoulds} == {("deleted",)}
    assert write_client.delete.await_args.kwargs["id"] == "chunk-deleted"


@pytest.mark.asyncio
async def test_confirmed_deletion_connector_preserves_file_when_other_connection_cannot_prove_missing(
    monkeypatch,
):
    from api.connectors import reconcile_orphans_for_connector_type

    _register_connector_type(monkeypatch, "confirming", requires_confirmed_deletion=True)
    connectors = [_make_connector([]), _make_connector([])]
    connectors[0].is_definitively_missing = AsyncMock(return_value=True)
    connectors[1].is_definitively_missing = AsyncMock(return_value=False)
    service = _make_service(
        [_make_connection("c1"), _make_connection("c2")],
        {"c1": connectors[0], "c2": connectors[1]},
    )
    client = _make_opensearch_client()
    result = await reconcile_orphans_for_connector_type(
        connector_type="confirming",
        user_id="alice",
        connector_service=service,
        session_manager=_make_session_manager(client),
        jwt_token=None,
        existing_file_ids=["file"],
    )
    assert result == []
    client.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_connector_without_confirmed_deletion_never_asks_for_confirmation(monkeypatch):
    """The default (REQUIRES_CONFIRMED_DELETION=False): absence from the
    listing is the deletion signal, and is_definitively_missing is not called."""
    from api.connectors import reconcile_orphans_for_connector_type

    _register_connector_type(monkeypatch, "listing_is_truth", requires_confirmed_deletion=False)
    connector = _make_connector(remote_file_ids=["visible"])
    connector.is_definitively_missing = AsyncMock(return_value=False)
    service = _make_service([_make_connection("c1")], {"c1": connector})
    client = _make_opensearch_client(chunk_ids=["chunk-gone"])
    write_client = _patch_write_client(monkeypatch)

    result = await reconcile_orphans_for_connector_type(
        connector_type="listing_is_truth",
        user_id="alice",
        connector_service=service,
        session_manager=_make_session_manager(client),
        jwt_token=None,
        existing_file_ids=["visible", "gone"],
    )

    assert result == ["gone"]
    connector.is_definitively_missing.assert_not_awaited()
    assert write_client.delete.await_args.kwargs["id"] == "chunk-gone"


@pytest.mark.asyncio
async def test_paginated_listing_aggregates_all_pages():
    """Connectors without cfg (e.g. bucket connectors) use the paginated
    list_files() path.  Verify that all pages are consumed."""
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = MagicMock()
    connector.is_authenticated = True
    pages = [
        {"files": [{"id": "a"}], "nextPageToken": "tok-1"},
        {"files": [{"id": "b"}, {"id": "c"}]},
    ]
    connector.list_files = AsyncMock(side_effect=pages)
    del connector.cfg

    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client()
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b", "c"],
    )

    assert result == []
    assert connector.list_files.await_count == 2
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_orphan_delete_matches_both_id_layouts(monkeypatch):
    """Orphan deletion must cover chunks from either ingest layout: the
    standard path keys chunks by connector_file_id (document_id is a content
    hash) while the Langflow path keys them by document_id. A single-field
    query would miss one of them."""
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["sp-guid-a"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-0", "chunk-b-1"])
    write_client = _patch_write_client(monkeypatch)
    sm = _make_session_manager(opensearch_client)

    result = await reconcile_orphans_for_connector_type(
        connector_type="sharepoint",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["sp-guid-a", "sp-guid-b"],
    )

    assert result == ["sp-guid-b"]
    search_body = opensearch_client.search.await_args.kwargs["body"]
    shoulds = search_body["query"]["bool"]["filter"][0]["bool"]["should"]
    fields = {next(iter(c["terms"])): next(iter(c["terms"].values())) for c in shoulds}
    assert fields == {
        "document_id": ["sp-guid-b"],
        "connector_file_id": ["sp-guid-b"],
        "connector_file_id.keyword": ["sp-guid-b"],
    }
    assert write_client.delete.await_count == 2
    opensearch_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_subtracts_orphans_from_resync_count(monkeypatch):
    from api.connectors import _preview_for_connector_type

    monkeypatch.setattr(
        "api.connectors.get_synced_file_ids_for_connector",
        AsyncMock(return_value=(["a", "b", "c", "d", "e", "f"], [], "document_id")),
    )
    monkeypatch.setattr(
        "api.connectors.get_synced_id_to_filename_map",
        AsyncMock(return_value={"b": "b.pdf", "e": "e.pdf"}),
    )
    monkeypatch.setattr(
        "api.connectors.list_remote_files_for_connector_type",
        AsyncMock(return_value={"a": {"id": "a"}, "c": {"id": "c"}, "d": {"id": "d"}}),
    )
    monkeypatch.setattr(
        "api.connectors.compute_orphans_for_connector_type",
        AsyncMock(
            return_value=[
                {"document_id": "b", "filename": "b.pdf"},
                {"document_id": "e", "filename": "e.pdf"},
            ]
        ),
    )

    preview = await _preview_for_connector_type(
        connector_type="google_drive",
        user_id="alice",
        connector_service=MagicMock(),
        session_manager=MagicMock(),
        jwt_token="token",
        allow_anonymous_delete=False,
    )

    assert preview.synced_count == 4
    assert preview.orphans == [
        {"document_id": "b", "filename": "b.pdf"},
        {"document_id": "e", "filename": "e.pdf"},
    ]
    # google_drive re-processes every file on sync and decides per file after
    # downloading it, so the update count cannot be known in advance.
    assert preview.updates is None


@pytest.mark.asyncio
async def test_preview_reports_updates_for_timestamp_connectors(monkeypatch):
    """Bucket connectors can say which files a sync will re-ingest, and the
    preview reuses the orphan pass's listing rather than enumerating twice."""
    from api.connectors import SyncedFileState, _preview_for_connector_type

    monkeypatch.setattr(
        "api.connectors.get_synced_file_ids_for_connector",
        AsyncMock(return_value=(["c::a", "c::b", "c::gone"], [], "connector_file_id")),
    )
    monkeypatch.setattr(
        "api.connectors.get_synced_id_to_filename_map",
        AsyncMock(return_value={"c::a": "a.pdf", "c::b": "b.pdf", "c::gone": "gone.pdf"}),
    )
    listing = AsyncMock(
        return_value={
            "c::a": {"id": "c::a", "etag": "etag-a"},  # untouched
            "c::b": {"id": "c::b", "etag": "etag-b-v2"},  # overwritten
        }
    )
    monkeypatch.setattr("api.connectors.list_remote_files_for_connector_type", listing)
    monkeypatch.setattr(
        "api.connectors.get_synced_file_state_map",
        AsyncMock(
            return_value={
                "c::a": SyncedFileState(content_etag="etag-a"),
                "c::b": SyncedFileState(content_etag="etag-b"),
            }
        ),
    )

    preview = await _preview_for_connector_type(
        connector_type="ibm_cos",
        user_id="alice",
        connector_service=MagicMock(),
        session_manager=MagicMock(),
        jwt_token="token",
        allow_anonymous_delete=False,
    )

    assert preview.updates == [{"document_id": "c::b", "filename": "b.pdf"}]
    # Deleted at source, so it is an orphan — not an update.
    assert preview.orphans == [{"document_id": "c::gone", "filename": "gone.pdf"}]
    assert preview.synced_count == 2
    listing.assert_awaited_once()


@pytest.mark.asyncio
async def test_preview_reports_updates_unavailable_when_listing_aborts(monkeypatch):
    """Strict gating: an unreachable source means unknown, not "no updates"."""
    from api.connectors import _preview_for_connector_type

    monkeypatch.setattr(
        "api.connectors.get_synced_file_ids_for_connector",
        AsyncMock(return_value=(["c::a"], [], "connector_file_id")),
    )
    monkeypatch.setattr(
        "api.connectors.get_synced_id_to_filename_map", AsyncMock(return_value={"c::a": "a.pdf"})
    )
    monkeypatch.setattr(
        "api.connectors.list_remote_files_for_connector_type", AsyncMock(return_value=None)
    )

    preview = await _preview_for_connector_type(
        connector_type="ibm_cos",
        user_id="alice",
        connector_service=MagicMock(),
        session_manager=MagicMock(),
        jwt_token="token",
        allow_anonymous_delete=False,
    )

    assert preview.orphans is None
    assert preview.updates is None


@pytest.mark.asyncio
async def test_connector_sync_filters_orphan_ids_before_resync(monkeypatch):
    from api import connectors as connectors_api

    monkeypatch.setattr(connectors_api.TelemetryClient, "send_event", AsyncMock())
    monkeypatch.setattr(connectors_api, "_connector_access_denied", AsyncMock(return_value=None))
    monkeypatch.setattr(
        connectors_api,
        "get_synced_file_ids_for_connector",
        AsyncMock(return_value=(["a", "b", "c", "d", "e", "f"], [], "document_id")),
    )
    monkeypatch.setattr(
        connectors_api,
        "reconcile_orphans_for_connector_type",
        AsyncMock(return_value=["b", "e"]),
    )

    connection = _make_connection("conn-1")
    connector = MagicMock()
    connector.authenticate = AsyncMock(return_value=True)

    service = MagicMock()
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(return_value=[connection])
    service.get_connector = AsyncMock(return_value=connector)
    service.sync_specific_files = AsyncMock(return_value="task-1")

    response = await connectors_api.connector_sync(
        "google_drive",
        connectors_api.ConnectorSyncBody(),
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_rbac_allowing("knowledge:delete:anonymous"),
    )

    assert response.status_code == 201
    service.sync_specific_files.assert_awaited_once()
    args = service.sync_specific_files.await_args.args
    assert args[2] == ["a", "c", "d", "f"]


@pytest.mark.asyncio
async def test_connector_sync_returns_no_files_when_all_ids_are_orphans(monkeypatch):
    from api import connectors as connectors_api

    monkeypatch.setattr(connectors_api.TelemetryClient, "send_event", AsyncMock())
    monkeypatch.setattr(connectors_api, "_connector_access_denied", AsyncMock(return_value=None))
    monkeypatch.setattr(
        connectors_api,
        "get_synced_file_ids_for_connector",
        AsyncMock(return_value=(["a", "b"], [], "document_id")),
    )
    monkeypatch.setattr(
        connectors_api,
        "reconcile_orphans_for_connector_type",
        AsyncMock(return_value=["a", "b"]),
    )

    connection = _make_connection("conn-1")
    connector = MagicMock()
    connector.authenticate = AsyncMock(return_value=True)

    service = MagicMock()
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(return_value=[connection])
    service.get_connector = AsyncMock(return_value=connector)
    service.sync_specific_files = AsyncMock()

    response = await connectors_api.connector_sync(
        "google_drive",
        connectors_api.ConnectorSyncBody(),
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_rbac_allowing("knowledge:delete:anonymous"),
    )

    assert response.status_code == 200
    assert _json(response)["status"] == "no_files"
    service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_all_returns_deleted_only_without_error(monkeypatch):
    from api import connectors as connectors_api

    monkeypatch.setattr(connectors_api.TelemetryClient, "send_event", AsyncMock())
    monkeypatch.setattr(connectors_api, "_connector_access_denied", AsyncMock(return_value=None))

    async def fake_synced_ids(connector_type, *args, **kwargs):
        if connector_type == "google_drive":
            return ["a", "b"], [], "document_id"
        return [], [], "document_id"

    monkeypatch.setattr(connectors_api, "get_synced_file_ids_for_connector", fake_synced_ids)
    monkeypatch.setattr(
        connectors_api,
        "reconcile_orphans_for_connector_type",
        AsyncMock(return_value=["a", "b"]),
    )

    connection = _make_connection("conn-1")
    connector = MagicMock()
    connector.authenticate = AsyncMock(return_value=True)

    service = MagicMock()
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(return_value=[connection])
    service.get_connector = AsyncMock(return_value=connector)
    service.sync_specific_files = AsyncMock()

    response = await connectors_api.sync_all_connectors(
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id="alice", jwt_token="token", db_user_id="alice"),
        session=MagicMock(),
        rbac=_rbac_allowing("knowledge:delete:anonymous"),
    )

    body = _json(response)
    assert response.status_code == 200
    assert body["status"] == "no_files"
    assert body.get("errors") is None
    assert body["deleted_only_connectors"] == ["google_drive"]
    assert "Deleted stale cloud files" in body["message"]
    service.sync_specific_files.assert_not_awaited()


# ---------------------------------------------------------------------------
# knowledge:delete:anonymous gates every path that can reach ownerless chunks
#
# Ownerless (share-all) chunks are visible to EVERY authenticated user under
# DLS (securityconfig/roles.yml), and the orphan candidate set is filtered only
# by connector_type — so it can contain shared files another user's connection
# ingested. This user's own remote listing will not contain them, orphan
# detection will call them deleted-at-source, and without this gate an ordinary
# sync would erase another connection's shared documents.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_private_sync_without_permission_never_widens_to_ownerless(monkeypatch):
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-1"])
    _patch_write_client(monkeypatch)
    sm = _make_session_manager(opensearch_client)

    await reconcile_orphans_for_connector_type(
        connector_type="ibm_cos",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
        # No knowledge:delete:anonymous — the default for an ordinary sync.
    )

    filters = opensearch_client.search.await_args.kwargs["body"]["query"]["bool"]["filter"]
    # Owner-scoped only: an ownerless chunk cannot match this.
    assert {"term": {"owner": "alice"}} in filters
    assert not any("should" in str(f) and "owner" in str(f) for f in filters)


@pytest.mark.asyncio
async def test_shared_reconcile_without_permission_deletes_nothing(monkeypatch):
    """An explicitly shared reconcile is refused outright, not silently narrowed."""
    from api.connectors import reconcile_orphans_for_connector_type

    conn = _make_connection("c1")
    connector = _make_connector(remote_file_ids=["a"])
    service = _make_service([conn], connector_lookup={"c1": connector})
    opensearch_client = _make_opensearch_client(chunk_ids=["chunk-b-1"])
    write_client = _patch_write_client(monkeypatch)
    sm = _make_session_manager(opensearch_client)

    deleted_ids = await reconcile_orphans_for_connector_type(
        connector_type="ibm_cos",
        user_id="alice",
        connector_service=service,
        session_manager=sm,
        jwt_token=None,
        existing_file_ids=["a", "b"],
        shared=True,
        allow_anonymous_delete=False,
    )

    assert deleted_ids == []
    write_client.delete.assert_not_called()
