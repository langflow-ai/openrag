"""Filename-based dedupe gate on connector ingest paths.

Covers the symmetric behavior introduced so that picking a file from the
SharePoint UI when a same-named document already exists triggers the
"Overwrite" dialog (frontend) or fails the file task (backend, when
``replace_duplicates`` is not set).
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from connectors.base import ConnectorDocument, DocumentACL
from models.processors import ConnectorFileProcessor, has_unique_source_id
from models.tasks import FileTask, TaskStatus, UploadTask
from utils.file_utils import get_filename_aliases


@pytest.fixture(autouse=True)
def backend_write_client(monkeypatch):
    """Provide a backend OpenSearch write client (clients.opensearch).

    Chunk deletion (delete_document_by_filename, _delete_connector_chunks) writes
    through this singleton; it is None in unit tests, so patch it to a mock whose
    per-id delete reports success."""
    import config.settings as cfg

    client = AsyncMock()
    client.delete = AsyncMock(return_value={"result": "deleted"})
    monkeypatch.setattr(cfg.clients, "opensearch", client)
    return client


def _make_document(filename: str = "My Report.pdf") -> ConnectorDocument:
    return ConnectorDocument(
        id="doc-id-1",
        filename=filename,
        mimetype="application/pdf",
        content=b"%PDF-1.4 dummy",
        source_url="https://example.sharepoint.com/file.pdf",
        acl=DocumentACL(owner="user@example.com"),
        modified_time=datetime.now(),
        created_time=datetime.now(),
    )


def _make_search_response(has_hit: bool) -> dict:
    return {"hits": {"hits": [{"_id": "x"}] if has_hit else []}}


def _make_filename_agg_response(has_hit: bool, filename: str = "My Report.pdf") -> dict:
    """The filename duplicate check runs a terms aggregation (see
    utils/opensearch_filenames), not a hits query."""
    buckets = [{"key": filename, "doc_count": 1}] if has_hit else []
    return {"aggregations": {"filenames": {"buckets": buckets}}}


def _make_upload_task() -> UploadTask:
    return UploadTask(task_id="task-1", total_files=1)


def _make_file_task() -> FileTask:
    return FileTask(file_path="file-id-1")


def _build_connector_processor(replace_duplicates: bool) -> ConnectorFileProcessor:
    document_service = MagicMock()
    document_service.docling_service = MagicMock()
    document_service.session_manager = MagicMock()
    document_service.session_manager.get_user_opensearch_client = MagicMock()
    connector_service = MagicMock()
    connector_service._update_connector_metadata = AsyncMock()
    return ConnectorFileProcessor(
        connector_service=connector_service,
        connection_id="conn-1",
        files_to_process=["file-id-1"],
        user_id="user-1",
        jwt_token="jwt",
        document_service=document_service,
        models_service=MagicMock(),
        replace_duplicates=replace_duplicates,
        allow_anonymous_delete=True,
    )


def _wire_connector_processor(
    processor: ConnectorFileProcessor,
    document: ConnectorDocument,
    filename_exists: bool,
    hash_exists: bool = False,
    rename_stale_exists: bool = False,
):
    opensearch_client = AsyncMock()

    async def mock_search(index, body, **kwargs):
        query_str = str(body)
        # Rename-cleanup query is the only one referencing connector_file_id
        # (dual-id should clause); check it first since it also mentions
        # document_id.
        if "connector_file_id" in query_str:
            return _make_search_response(rename_stale_exists)
        if "document_id" in query_str:
            return _make_search_response(hash_exists)
        if isinstance(body, dict) and "aggs" in body:
            # Bulk duplicate check (terms aggregation over filename aliases).
            return _make_filename_agg_response(filename_exists)
        # Hits-based filename scroll (delete_document_by_filename id collection).
        return _make_search_response(filename_exists)

    opensearch_client.search = mock_search
    opensearch_client.delete_by_query = AsyncMock(return_value={"deleted": 3})
    opensearch_client.delete = AsyncMock(return_value={"result": "deleted"})
    opensearch_client.exists = AsyncMock(return_value=False)
    processor.document_service.session_manager.get_user_opensearch_client.return_value = (
        opensearch_client
    )

    connector = MagicMock()
    connector.get_file_content = AsyncMock(return_value=document)
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )
    return opensearch_client


@pytest.mark.asyncio
async def test_connector_processor_skips_when_filename_exists_and_replace_false(monkeypatch):
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=False)
    document = _make_document()
    opensearch_client = _wire_connector_processor(processor, document, filename_exists=True)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    assert file_task.error is None
    assert file_task.result == {
        "status": "skipped",
        "reason": "duplicate_filename",
        "warning": "A file with this name already exists.",
    }
    assert upload_task.failed_files == 0
    assert upload_task.successful_files == 1
    mock_process.assert_not_called()
    opensearch_client.delete_by_query.assert_not_called()


@pytest.mark.asyncio
async def test_connector_processor_deletes_then_ingests_when_replace_true(
    monkeypatch, backend_write_client
):
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    document = _make_document()
    _wire_connector_processor(processor, document, filename_exists=True)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(
        processor,
        "process_document_standard",
        new=AsyncMock(return_value={"status": "indexed", "id": "hash-1"}),
    ) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    # The existing same-name chunks are removed via the backend write client's
    # per-id delete before re-ingest.
    backend_write_client.delete.assert_awaited()
    mock_process.assert_awaited_once()
    # The processed filename must be the original (with space), not a
    # sanitized variant.
    assert mock_process.await_args.kwargs["original_filename"] == "My Report.pdf"


@pytest.mark.asyncio
async def test_connector_processor_deletes_chunks_when_source_returns_404(
    monkeypatch, backend_write_client
):
    """When the source connector reports the file is gone (404), the processor
    must remove the already-indexed chunks by the stable connector id, matching
    BOTH connector_file_id (standard path; document_id holds the content hash)
    and document_id (Langflow path). Querying document_id alone would miss
    standard-path chunks.
    """
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=False)

    opensearch_client = AsyncMock()
    # collect_visible_document_ids issues a scroll search; return one chunk _id
    opensearch_client.search = AsyncMock(
        return_value={"hits": {"hits": [{"_id": "chunk-1"}]}, "_scroll_id": None}
    )
    processor.document_service.session_manager.get_user_opensearch_client.return_value = (
        opensearch_client
    )

    connector = MagicMock()
    connector.get_file_content = AsyncMock(side_effect=FileNotFoundError("404 Not Found"))
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    assert (file_task.result or {}).get("reason") == "deleted_at_source"
    assert (file_task.result or {}).get("deleted_chunks") == 1
    assert "warning" not in (file_task.result or {})
    assert "removed from index" in ((file_task.result or {}).get("message") or "")
    assert upload_task.successful_files == 1
    # Concrete chunk deletes go through the backend write client.
    backend_write_client.delete.assert_awaited_once()

    # The cleanup must match BOTH id fields (a single document_id terms query
    # would miss standard-path chunks whose document_id is the content hash).
    search_call = opensearch_client.search.await_args
    query = search_call.kwargs["body"]["query"]
    shoulds = query["bool"]["filter"][0]["bool"]["should"]
    fields = {next(iter(c["terms"])): next(iter(c["terms"].values())) for c in shoulds}
    assert fields["connector_file_id"] == ["file-id-1"]
    assert fields["document_id"] == ["file-id-1"]

    # ...and stay scoped to this connector type, so an id that collides with a
    # different connector's id can't take its chunks down with it.
    terms = [f["term"] for f in query["bool"]["filter"] if "term" in f]
    assert {"connector_type": "sharepoint"} in terms


@pytest.mark.asyncio
async def test_connector_processor_does_not_delete_on_invalid_scope(
    monkeypatch, backend_write_client
):
    """A bad selected ID is not evidence that an indexed source file was deleted."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=False)
    connector = MagicMock()
    connector.get_file_content = AsyncMock(
        side_effect=ValueError("404: selected file is outside the configured site")
    )
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint_onprem"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with pytest.raises(ValueError, match="outside the configured site"):
        await processor.process_item(upload_task, "out-of-scope-id", file_task)

    assert file_task.status == TaskStatus.FAILED
    assert upload_task.failed_files == 1
    backend_write_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_connector_processor_fails_when_source_deleted_chunk_cleanup_errors(
    monkeypatch,
):
    """If the file is gone at source but index cleanup raises, the file task
    must fail so the UI does not report a successful removal."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=False)

    connector = MagicMock()
    connector.get_file_content = AsyncMock(side_effect=FileNotFoundError("404 Not Found"))
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch(
        "connectors.chunk_cleanup.delete_connector_file_chunks",
        new=AsyncMock(side_effect=RuntimeError("opensearch unavailable")),
    ):
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.FAILED
    assert file_task.error == (
        "File no longer exists at source, but removing it from the index failed."
    )
    assert upload_task.failed_files == 1
    assert upload_task.successful_files == 0


@pytest.mark.asyncio
async def test_connector_processor_indexes_cleaned_filename(monkeypatch):
    """MIME-enforced extensions must be indexed under the same name used for dedupe."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=False)
    document = ConnectorDocument(
        id="doc-id-1",
        filename="My Report",
        mimetype="application/vnd.google-apps.document",
        content=b"%PDF-1.4 dummy",
        source_url="https://example.google.com/file",
        acl=DocumentACL(owner="user@example.com"),
        modified_time=datetime.now(),
        created_time=datetime.now(),
    )
    _wire_connector_processor(processor, document, filename_exists=False)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(
        processor,
        "process_document_standard",
        new=AsyncMock(return_value={"status": "indexed", "id": "hash-1"}),
    ) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.filename == "My Report.pdf"
    assert mock_process.await_args.kwargs["original_filename"] == "My Report.pdf"
    metadata_call = processor.connector_service._update_connector_metadata.await_args
    assert metadata_call.kwargs["indexed_filename"] == "My Report.pdf"


@pytest.mark.asyncio
async def test_connector_processor_proceeds_when_filename_absent(monkeypatch):
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=False)
    document = _make_document()
    opensearch_client = _wire_connector_processor(processor, document, filename_exists=False)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(
        processor,
        "process_document_standard",
        new=AsyncMock(return_value={"status": "indexed", "id": "hash-1"}),
    ) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    opensearch_client.delete_by_query.assert_not_called()
    mock_process.assert_awaited_once()


def _wire_delete_any_sync(
    processor: ConnectorFileProcessor,
    document: ConnectorDocument,
    connector_type: str = "sharepoint",
):
    """Another user already indexed this source file, and its ACL shares it
    with the syncing user."""
    opensearch_client = AsyncMock()

    async def mock_search(index, body, **kwargs):
        query = body.get("query", {})
        query_str = str(query)
        aggs = body.get("aggs") or {}
        if "labels" in aggs:
            return {"aggregations": {"labels": {"buckets": []}}}
        if "allowed_users" in aggs:
            return {"aggregations": {name: {"buckets": []} for name in aggs}}
        if aggs:
            return _make_filename_agg_response(True)
        if "connector_file_id" in query_str:
            if "must_not" in query.get("bool", {}):
                return _make_search_response(False)  # rename cleanup
            if "filename" in query_str:
                # Same-source replace: the other user's chunk, visible via ACL.
                return {"_scroll_id": None, "hits": {"hits": [{"_id": "a-chunk"}]}}
            # Indexed sharing state: owned (not share-all).
            return {"hits": {"hits": [{"_id": "a-chunk", "_source": {"owner": "user-a"}}]}}
        if "document_id" in query_str:
            return _make_search_response(True)  # identical content exists elsewhere
        # Owner-scoped filename delete: none of the chunks are this user's.
        return {"_scroll_id": None, "hits": {"hits": []}}

    opensearch_client.search = mock_search
    processor.document_service.session_manager.get_user_opensearch_client.return_value = (
        opensearch_client
    )
    connector = MagicMock()
    connector.get_file_content = AsyncMock(return_value=document)
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = connector_type
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )


@pytest.mark.asyncio
async def test_delete_any_sync_replaces_another_users_copy_of_the_same_file(
    monkeypatch, backend_write_client
):
    """With knowledge:delete:any, re-syncing a source file another user already
    indexed (and an ACL shares with this one) replaces that copy, matched by its
    connector id, and re-indexes it with the source ACL so its readers keep
    access. Identical content elsewhere must not turn it into "unchanged": the
    old chunks are already gone, so that would leave the filename unindexed."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    processor.allow_any_delete = True
    document = _make_document()
    document.id = "drive-1!item-1"

    _wire_delete_any_sync(processor, document)

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(
        processor,
        "process_document_standard",
        new=AsyncMock(return_value={"status": "indexed", "id": "hash-1"}),
    ) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    deleted_ids = [call.kwargs["id"] for call in backend_write_client.delete.await_args_list]
    assert "a-chunk" in deleted_ids
    mock_process.assert_awaited_once()
    assert mock_process.await_args.kwargs["acl"] is document.acl


@pytest.mark.asyncio
async def test_delete_any_sync_keeps_another_users_copy_when_source_acl_read_failed(
    monkeypatch, backend_write_client
):
    """A fallback ACL from a failed permissions read must not replace another
    user's copy: the replacement would be indexed without the original readers."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    processor.allow_any_delete = True
    document = _make_document()
    document.id = "drive-1!item-1"
    document.acl = DocumentACL(read_failed=True)
    _wire_delete_any_sync(processor, document)

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    assert file_task.result["warning"] == (
        "A file with this name already exists and you do not have permission to replace it."
    )
    backend_write_client.delete.assert_not_awaited()
    mock_process.assert_not_called()


@pytest.mark.asyncio
async def test_delete_any_bucket_sync_cannot_replace_another_users_copy(
    monkeypatch, backend_write_client
):
    """A bucket file id is only "bucket::key", so the same id on another
    endpoint is a different file and must not replace another user's copy."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    processor.allow_any_delete = True
    document = _make_document()
    _wire_delete_any_sync(processor, document, connector_type="aws_s3")

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    assert file_task.result["warning"] == (
        "A file with this name already exists and you do not have permission to replace it."
    )
    backend_write_client.delete.assert_not_awaited()
    mock_process.assert_not_called()


@pytest.mark.asyncio
async def test_delete_any_sync_cannot_replace_by_a_graph_item_id_without_its_drive(
    monkeypatch, backend_write_client
):
    """A Graph item id is unique only within its drive, so a bare one may name a
    different file in another drive and must not replace another user's copy."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    processor.allow_any_delete = True
    document = _make_document()
    document.id = "item-1"
    _wire_delete_any_sync(processor, document)

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    backend_write_client.delete.assert_not_awaited()
    mock_process.assert_not_called()


@pytest.mark.parametrize(
    ("connector_type", "file_id", "expected"),
    [
        ("google_drive", "1AbC", True),
        ("sharepoint_onprem", "token", True),
        ("sharepoint", "b!drive!item", True),
        ("onedrive", "D4648F06C91D9D3D!54927", True),
        ("sharepoint", "01BYE5RZ", False),
        ("onedrive", "!item", False),
        ("onedrive", "drive!", False),
        ("aws_s3", "reports::x.pdf", False),
        ("url", "https://example.com", False),
        (None, "drive!item", False),
    ],
)
def test_has_unique_source_id(connector_type, file_id, expected):
    assert has_unique_source_id(connector_type, file_id) is expected


@pytest.mark.asyncio
async def test_delete_any_preview_sync_does_not_replace_another_users_copy(
    monkeypatch, backend_write_client
):
    """A preview is not committed yet, so it must not delete another user's copy."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    processor.allow_any_delete = True
    processor.preview_mode = True
    document = _make_document()
    document.id = "drive-1!item-1"
    _wire_delete_any_sync(processor, document)

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    backend_write_client.delete.assert_not_awaited()
    mock_process.assert_not_called()


@pytest.mark.asyncio
async def test_delete_any_sync_with_client_supplied_content_cannot_replace_another_users_copy(
    monkeypatch, backend_write_client
):
    """Bytes fetched from a client-supplied download URL are not bound to the
    source id, so they must not replace another user's copy of that file."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    processor.allow_any_delete = True
    document = _make_document()
    document.id = "drive-1!item-1"
    document.content_from_source = False
    _wire_delete_any_sync(processor, document)

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    backend_write_client.delete.assert_not_awaited()
    mock_process.assert_not_called()


@pytest.mark.asyncio
async def test_sync_without_delete_any_cannot_replace_another_users_copy(
    monkeypatch, backend_write_client
):
    """Without knowledge:delete:any the other user's copy is left alone, and the
    file says the overwrite was not permitted rather than a plain duplicate."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    document = _make_document()
    opensearch_client = _wire_connector_processor(processor, document, filename_exists=True)

    async def mock_search(index, body, **kwargs):
        if body.get("aggs"):
            return _make_filename_agg_response(True)
        return {"_scroll_id": None, "hits": {"hits": []}}

    opensearch_client.search = mock_search

    file_task = _make_file_task()
    upload_task = _make_upload_task()
    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    assert file_task.result["warning"] == (
        "A file with this name already exists and you do not have permission to replace it."
    )
    backend_write_client.delete.assert_not_awaited()
    mock_process.assert_not_called()


def _build_langflow_processor(
    replace_duplicates: bool,
) -> ConnectorFileProcessor:
    processor = _build_connector_processor(replace_duplicates)

    langflow_service = MagicMock()
    langflow_service.upload_and_ingest_file = AsyncMock(
        return_value={"status": "indexed", "id": "hash-1"}
    )
    langflow_service.merge_ui_ingest_settings_into_tweaks = MagicMock(return_value={})

    processor.connector_service.langflow_service = langflow_service
    processor.connector_service.task_service = MagicMock()
    processor.connector_service.task_service.docling_polling_service = MagicMock()

    return processor


def _wire_langflow_processor(
    processor: ConnectorFileProcessor,
    document: ConnectorDocument,
    filename_exists: bool,
    hash_exists: bool = False,
    rename_stale_exists: bool = False,
    connector_id_exists: bool = False,
):
    opensearch_client = AsyncMock()

    async def mock_search(index, body, **kwargs):
        query_str = str(body)
        if "connector_file_id" in query_str:
            return _make_search_response(rename_stale_exists)
        document_id = (
            body.get("query", {}).get("term", {}).get("document_id")
            if isinstance(body, dict)
            else None
        )
        if document_id == document.id:
            return _make_search_response(connector_id_exists)
        if document_id:
            return _make_search_response(hash_exists)
        if isinstance(body, dict) and "aggs" in body:
            # Bulk duplicate check (terms aggregation over filename aliases).
            return _make_filename_agg_response(filename_exists)
        # Hits-based filename scroll (delete_document_by_filename id collection).
        return _make_search_response(filename_exists)

    opensearch_client.search = mock_search
    opensearch_client.delete_by_query = AsyncMock(return_value={"deleted": 2})
    opensearch_client.delete = AsyncMock(return_value={"result": "deleted"})
    opensearch_client.exists = AsyncMock(return_value=hash_exists)

    processor.document_service.session_manager.get_user_opensearch_client.return_value = (
        opensearch_client
    )

    connector = MagicMock()
    connector.get_file_content = AsyncMock(return_value=document)
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )
    return opensearch_client


@pytest.mark.asyncio
async def test_langflow_connector_processor_skips_on_filename_collision(monkeypatch):
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", False)
    processor = _build_langflow_processor(replace_duplicates=False)
    document = _make_document()
    opensearch_client = _wire_langflow_processor(processor, document, filename_exists=True)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.SKIPPED
    assert file_task.error is None
    assert file_task.result == {
        "status": "skipped",
        "reason": "duplicate_filename",
        "warning": "A file with this name already exists.",
    }
    assert upload_task.failed_files == 0
    assert upload_task.successful_files == 1
    processor.connector_service.langflow_service.upload_and_ingest_file.assert_not_called()
    opensearch_client.delete_by_query.assert_not_called()


@pytest.mark.asyncio
async def test_langflow_connector_processor_uses_cleaned_filename(monkeypatch):
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", False)
    processor = _build_langflow_processor(replace_duplicates=False)
    document = ConnectorDocument(
        id="doc-id-1",
        filename="My Report",
        mimetype="application/vnd.google-apps.document",
        content=b"%PDF-1.4 dummy",
        source_url="https://example.google.com/file",
        acl=DocumentACL(owner="user@example.com"),
        modified_time=datetime.now(),
        created_time=datetime.now(),
    )
    _wire_langflow_processor(processor, document, filename_exists=False, connector_id_exists=True)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    await processor.process_item(upload_task, "file-id-1", file_task)

    upload_call = processor.connector_service.langflow_service.upload_and_ingest_file.await_args
    assert upload_call.kwargs["file_tuple"][0] == "My Report.pdf"


@pytest.mark.asyncio
async def test_langflow_connector_processor_overwrites_when_replace_true(
    monkeypatch, backend_write_client
):
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", False)
    processor = _build_langflow_processor(replace_duplicates=True)
    document = _make_document()
    _wire_langflow_processor(processor, document, filename_exists=True, connector_id_exists=True)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    # The existing same-name chunks are removed (per-id delete via the backend
    # write client) before re-uploading to Langflow.
    backend_write_client.delete.assert_awaited()
    processor.connector_service.langflow_service.upload_and_ingest_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_langflow_connector_processor_deletes_chunks_when_source_returns_404(
    monkeypatch, backend_write_client
):
    """When the source connector reports the file is gone (404), the Langflow
    processor must remove the already-indexed chunks instead of surfacing
    'File not found: <id>' as a task error. Regression test for SharePoint
    webhook-triggered sync of a deleted source file.
    """
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", False)
    processor = _build_langflow_processor(replace_duplicates=False)

    opensearch_client = AsyncMock()
    opensearch_client.search = AsyncMock(
        return_value={"hits": {"hits": [{"_id": "chunk-1"}]}, "_scroll_id": None}
    )
    processor.document_service.session_manager.get_user_opensearch_client.return_value = (
        opensearch_client
    )

    connector = MagicMock()
    connector.get_file_content = MagicMock()
    connector.get_file_content.side_effect = FileNotFoundError(
        "File not found: 01BYMO7NCRKVAJFSPPABBKQXS4PPDHBVUY"
    )
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    assert (file_task.result or {}).get("reason") == "deleted_at_source"
    assert (file_task.result or {}).get("deleted_chunks") == 1
    assert "warning" not in (file_task.result or {})
    assert "removed from index" in ((file_task.result or {}).get("message") or "")
    assert file_task.error is None
    assert upload_task.successful_files == 1
    assert upload_task.failed_files == 0
    processor.connector_service.langflow_service.upload_and_ingest_file.assert_not_called()
    backend_write_client.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_langflow_connector_processor_hash_unchanged_path_preserved(monkeypatch):
    """When the filename is new but the byte hash already exists, the file
    is reported as 'unchanged' — same as before this change."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", False)
    processor = _build_langflow_processor(replace_duplicates=False)
    document = _make_document()
    _wire_langflow_processor(processor, document, filename_exists=False, hash_exists=True)

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    await processor.process_item(upload_task, "file-id-1", file_task)

    assert file_task.status == TaskStatus.COMPLETED
    assert (file_task.result or {}).get("status") == "unchanged"
    processor.connector_service.langflow_service.upload_and_ingest_file.assert_not_called()


# ---------------------------------------------------------------------------
# Rename cleanup: a connector file keeps a stable id across renames, so the
# OLD-name chunks must be removed when it is re-ingested under a new name.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pure_rename_deletes_old_chunks_and_reingests(monkeypatch, backend_write_client):
    """Unchanged content + new name (standard path): the stale old-name chunks
    are deleted and the file is re-ingested under the new name, instead of
    short-circuiting as 'unchanged' and leaving the old name behind."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    document = _make_document(filename="Renamed.pdf")
    # hash_exists=True (content unchanged) but a stale-name chunk exists.
    _wire_connector_processor(
        processor, document, filename_exists=False, hash_exists=True, rename_stale_exists=True
    )

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(
        processor,
        "process_document_standard",
        new=AsyncMock(return_value={"status": "indexed", "id": "hash-1"}),
    ) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    # Old-name chunks removed, and the unchanged short-circuit was bypassed.
    backend_write_client.delete.assert_awaited()
    mock_process.assert_awaited_once()
    assert file_task.status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_no_rename_unchanged_still_short_circuits(monkeypatch, backend_write_client):
    """No rename + unchanged content: nothing is deleted and the file is
    reported 'unchanged' (no needless re-ingest)."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    document = _make_document()
    _wire_connector_processor(
        processor, document, filename_exists=False, hash_exists=True, rename_stale_exists=False
    )

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(processor, "process_document_standard", new=AsyncMock()) as mock_process:
        await processor.process_item(upload_task, "file-id-1", file_task)

    assert (file_task.result or {}).get("status") == "unchanged"
    mock_process.assert_not_called()
    backend_write_client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_rename_cleanup_matches_both_id_fields(monkeypatch, backend_write_client):
    """The rename-cleanup query must match BOTH document_id and
    connector_file_id, and exclude the current filename (and its aliases)."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    document = _make_document(filename="Renamed.pdf")

    captured = {}
    opensearch_client = AsyncMock()

    async def mock_search(index, body, **kwargs):
        query_str = str(body)
        if "connector_file_id" in query_str:
            captured["query"] = body["query"]
            return {"hits": {"hits": []}}
        return {"hits": {"hits": []}}

    opensearch_client.search = mock_search
    processor.document_service.session_manager.get_user_opensearch_client.return_value = (
        opensearch_client
    )
    connector = MagicMock()
    connector.get_file_content = AsyncMock(return_value=document)
    processor.connector_service.get_connector = AsyncMock(return_value=connector)
    connection = MagicMock()
    connection.connector_type = "sharepoint"
    processor.connector_service.connection_manager = MagicMock()
    processor.connector_service.connection_manager.get_connection = AsyncMock(
        return_value=connection
    )

    with patch.object(
        processor,
        "process_document_standard",
        new=AsyncMock(return_value={"status": "indexed", "id": "hash-1"}),
    ):
        await processor.process_item(
            upload_task=_make_upload_task(), item="file-id-1", file_task=_make_file_task()
        )

    shoulds = captured["query"]["bool"]["filter"][0]["bool"]["should"]
    fields = {next(iter(c["terms"])) for c in shoulds}
    assert fields == {"document_id", "connector_file_id", "connector_file_id.keyword"}
    excluded = captured["query"]["bool"]["must_not"][0]["terms"]["filename"]
    assert set(get_filename_aliases("Renamed.pdf")).issubset(set(excluded))
    # Scoped to this connector type, matching the value the chunks were indexed
    # under, so a colliding id from another connector is left alone.
    terms = [f["term"] for f in captured["query"]["bool"]["filter"] if "term" in f]
    assert {"connector_type": "sharepoint"} in terms


@pytest.mark.asyncio
async def test_rename_cleanup_is_best_effort(monkeypatch, backend_write_client):
    """A failure during rename cleanup must not fail the task."""
    monkeypatch.setattr("config.settings.DISABLE_INGEST_WITH_LANGFLOW", True)
    processor = _build_connector_processor(replace_duplicates=True)
    document = _make_document()
    _wire_connector_processor(processor, document, filename_exists=False, hash_exists=True)
    # Make the chunk delete blow up; cleanup swallows it and returns 0.
    backend_write_client.delete = AsyncMock(side_effect=RuntimeError("opensearch down"))

    file_task = _make_file_task()
    upload_task = _make_upload_task()

    with patch.object(processor, "process_document_standard", new=AsyncMock()):
        await processor.process_item(upload_task, "file-id-1", file_task)

    # Task still finishes (unchanged short-circuit, since cleanup found/deleted nothing).
    assert file_task.status == TaskStatus.COMPLETED
