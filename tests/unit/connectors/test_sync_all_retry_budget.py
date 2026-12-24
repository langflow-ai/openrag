"""A full ingest (``sync_all``, no ``bucket_filter``) honours the retry budget.

``connector_sync`` hands ``sync_all`` to ``ConnectorService.sync_connector_files``.
Only the ``bucket_filter`` path used to consult the failed-ingestion registry, so
repeated full ingests kept re-attempting documents whose retry budget was spent.

These tests drive the real ``sync_connector_files`` against a real (SQLite)
registry, so the retry policy in ``failed_ingestion_service.is_blocked`` decides
what is skipped, not a stub.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import db.models  # noqa: E402,F401  — populates SQLModel metadata
from db.repositories.failed_ingestion_repo import (  # noqa: E402
    DEFAULT_MAX_ATTEMPTS,
    FailedIngestionRepo,
)
from models.tasks import TaskStatus  # noqa: E402
from services import failed_ingestion_service  # noqa: E402

USER = "alice"
CONNECTOR = "aws_s3"
BROKEN = "bucket::docs/broken.docx"
HEALTHY = "bucket::docs/fine.pdf"


@pytest_asyncio.fixture
async def registry(tmp_path, monkeypatch):
    """A real failed-ingestion registry the service reads and writes."""
    monkeypatch.delenv("FAILED_INGESTION_MAX_ATTEMPTS", raising=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'registry.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(failed_ingestion_service, "_session_factory", lambda: factory)
    yield factory
    await engine.dispose()


async def _exhaust_budget(factory, file_id=BROKEN, etag="e1", modified="2026-01-01T00:00:00Z"):
    async with factory() as session:
        repo = FailedIngestionRepo(session)
        for _ in range(DEFAULT_MAX_ATTEMPTS):
            await repo.record_failure(
                USER,
                CONNECTOR,
                file_id,
                "boom",
                filename="broken.docx",
                content_etag=etag,
                modified_time=modified,
            )
        await session.commit()


def _listed(file_id, name, etag="e1", modified="2026-01-01T00:00:00Z"):
    return {
        "id": file_id,
        "name": name,
        "mimeType": "application/pdf",
        "etag": etag,
        "modified_time": modified,
    }


def _service(listed):
    from connectors.service import ConnectorService

    connector = MagicMock()
    connector.CONNECTOR_TYPE = CONNECTOR
    connector.is_authenticated = True
    connector.cfg = None

    def list_files(page_token=None, max_files=None):
        return {"files": listed[:max_files], "next_page_token": None}

    connector.list_files = AsyncMock(side_effect=list_files)

    service = ConnectorService.__new__(ConnectorService)
    service.session_manager = MagicMock()
    service.session_manager.get_user = MagicMock(
        return_value=MagicMock(name="u", email="u@example.com")
    )
    service.models_service = MagicMock()
    service.langflow_service = None
    service.task_service = MagicMock()
    service.task_service.document_service = MagicMock()
    service.task_service.create_custom_task = AsyncMock(return_value="task-1")
    service.get_connector = AsyncMock(return_value=connector)
    service._get_effective_sync_jwt = AsyncMock(return_value="jwt")
    return service


async def _full_ingest(service, **kwargs):
    await service.sync_connector_files("conn-1", USER, allow_anonymous_delete=True, **kwargs)
    args = service.task_service.create_custom_task.await_args.args
    return args[1], args[2]  # file ids, processor


@pytest.mark.asyncio
async def test_a_document_with_a_spent_budget_is_skipped(registry):
    await _exhaust_budget(registry)
    service = _service([_listed(BROKEN, "broken.docx"), _listed(HEALTHY, "fine.pdf")])

    ids, _ = await _full_ingest(service)

    assert ids == [HEALTHY]


@pytest.mark.asyncio
async def test_a_document_with_budget_left_is_still_attempted(registry):
    async with registry() as session:
        await FailedIngestionRepo(session).record_failure(
            USER, CONNECTOR, BROKEN, "boom", content_etag="e1", modified_time="2026-01-01T00:00:00Z"
        )
        await session.commit()
    service = _service([_listed(BROKEN, "broken.docx"), _listed(HEALTHY, "fine.pdf")])

    ids, _ = await _full_ingest(service)

    assert ids == [BROKEN, HEALTHY]


@pytest.mark.asyncio
async def test_an_updated_etag_is_retried(registry):
    await _exhaust_budget(registry, etag="e1")
    service = _service([_listed(BROKEN, "broken.docx", etag="e2")])

    ids, _ = await _full_ingest(service)

    assert ids == [BROKEN]


@pytest.mark.asyncio
async def test_an_updated_modified_time_is_retried(registry):
    await _exhaust_budget(registry, modified="2026-01-01T00:00:00Z")
    service = _service([_listed(BROKEN, "broken.docx", modified="2026-02-01T00:00:00Z")])

    ids, _ = await _full_ingest(service)

    assert ids == [BROKEN]


@pytest.mark.asyncio
async def test_another_users_failure_does_not_block(registry):
    await _exhaust_budget(registry)
    service = _service([_listed(BROKEN, "broken.docx")])

    await service.sync_connector_files("conn-1", "bob", allow_anonymous_delete=True)

    assert service.task_service.create_custom_task.await_args.args[1] == [BROKEN]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1, 2])
async def test_skipped_documents_do_not_use_up_max_files(registry, cap):
    await _exhaust_budget(registry)
    service = _service(
        [
            _listed(BROKEN, "broken.docx"),
            _listed("bucket::a.pdf", "a.pdf"),
            _listed("bucket::b.pdf", "b.pdf"),
        ]
    )

    ids, _ = await _full_ingest(service, max_files=cap)

    assert ids == ["bucket::a.pdf", "bucket::b.pdf"][:cap]


@pytest.mark.asyncio
async def test_a_fully_blocked_first_page_continues_to_the_next(registry):
    """Every file on page one is blocked, so a capped sync must follow the
    continuation token instead of stopping with nothing queued."""
    blocked_a, blocked_b = "bucket::bad-a.pdf", "bucket::bad-b.pdf"
    await _exhaust_budget(registry, file_id=blocked_a)
    await _exhaust_budget(registry, file_id=blocked_b)
    pages = {
        None: ([_listed(blocked_a, "bad-a.pdf"), _listed(blocked_b, "bad-b.pdf")], "p2"),
        "p2": ([_listed("bucket::a.pdf", "a.pdf"), _listed("bucket::b.pdf", "b.pdf")], None),
    }
    service = _service([])
    connector = service.get_connector.return_value
    connector.list_files.side_effect = lambda page_token=None, max_files=None: {
        "files": pages[page_token][0],
        "next_page_token": pages[page_token][1],
    }

    ids, _ = await _full_ingest(service, max_files=1)

    assert ids == ["bucket::a.pdf"]
    assert [c.args[0] for c in connector.list_files.await_args_list] == [None, "p2"]


@pytest.mark.asyncio
async def test_the_listed_source_version_reaches_the_processor(registry):
    """Without it a failure is recorded against no version, so a later update to
    the document could never be told apart from the version that failed."""
    service = _service([_listed(HEALTHY, "fine.pdf", etag="e9", modified="2026-03-01T00:00:00Z")])

    _, processor = await _full_ingest(service)

    assert processor.file_versions == {HEALTHY: ("e9", "2026-03-01T00:00:00Z")}


@pytest.mark.asyncio
async def test_failures_from_a_full_ingest_exhaust_the_budget_and_then_block(registry):
    """The loop the finding describes: repeated full ingests of a bad document."""
    service = _service([_listed(BROKEN, "broken.docx")])

    for _ in range(DEFAULT_MAX_ATTEMPTS):
        ids, processor = await _full_ingest(service)
        assert ids == [BROKEN]
        failed = SimpleNamespace(status=TaskStatus.FAILED, error="boom", filename="broken.docx")
        await processor._update_failure_registry(BROKEN, failed)

    service.task_service.create_custom_task.reset_mock()
    ids, _ = await _full_ingest(service)

    assert ids == []


@pytest.mark.asyncio
async def test_an_unavailable_registry_blocks_nothing(monkeypatch):
    def broken_factory():
        raise RuntimeError("database is down")

    monkeypatch.setattr(failed_ingestion_service, "_session_factory", broken_factory)
    service = _service([_listed(BROKEN, "broken.docx")])

    ids, _ = await _full_ingest(service)

    assert ids == [BROKEN]


# ---------------------------------------------------------------------------
# Through the connector_sync endpoint
# ---------------------------------------------------------------------------


def _json(response):
    return json.loads(response.body.decode())


async def _call_connector_sync(service, body, monkeypatch, *, indexed_ids=()):
    from api import connectors as connectors_api

    monkeypatch.setattr(connectors_api.TelemetryClient, "send_event", AsyncMock())
    monkeypatch.setattr(connectors_api, "_connector_access_denied", AsyncMock(return_value=None))
    monkeypatch.setattr(connectors_api, "get_index_name", lambda: "idx")
    monkeypatch.setattr(
        connectors_api,
        "get_synced_file_ids_for_connector",
        AsyncMock(return_value=(list(indexed_ids), [], "connector_file_id")),
    )
    monkeypatch.setattr(connectors_api, "get_synced_file_state_map", AsyncMock(return_value={}))

    rbac = MagicMock()
    rbac.has_permission = AsyncMock(return_value=True)
    return await connectors_api.connector_sync(
        CONNECTOR,
        body,
        request=MagicMock(),
        connector_service=service,
        session_manager=MagicMock(),
        user=SimpleNamespace(user_id=USER, jwt_token="token", db_user_id=USER),
        session=MagicMock(),
        rbac=rbac,
    )


def _endpoint_service(listed):
    service = _service(listed)
    service.connection_manager = MagicMock()
    service.connection_manager.list_connections = AsyncMock(
        return_value=[SimpleNamespace(connection_id="conn-1", is_active=True)]
    )
    service.get_connector.return_value.authenticate = AsyncMock(return_value=True)
    return service


def _ingested_ids(service):
    if not service.task_service.create_custom_task.await_args_list:
        return []
    return service.task_service.create_custom_task.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"selected_files": []},
        {"bucket_filter": []},
    ],
)
async def test_empty_scope_list_alone_is_not_an_indexed_resync(monkeypatch, body):
    from api import connectors as connectors_api

    response = await _call_connector_sync(
        MagicMock(), connectors_api.ConnectorSyncBody(**body), monkeypatch
    )

    assert response.status_code == 400
    assert "at least one" in _json(response)["error"]


def test_selected_files_mix_of_ids_and_objects_is_one_list():
    from api.connectors import _selected_files_error, _split_selected_files

    raw = ["f1", {"id": "f2", "name": "b.pdf"}]
    assert _selected_files_error(raw) is None
    assert _split_selected_files(raw) == (["f1", "f2"], [{"id": "f2", "name": "b.pdf"}])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected_files",
    [[{"name": "report.pdf"}], [{"id": ""}], [""]],
)
async def test_selected_files_without_ids_are_rejected(monkeypatch, selected_files):
    from api import connectors as connectors_api

    response = await _call_connector_sync(
        MagicMock(),
        connectors_api.ConnectorSyncBody(selected_files=selected_files),
        monkeypatch,
    )

    assert response.status_code == 400
    assert "selected_files" in _json(response)["error"]


@pytest.mark.asyncio
async def test_sync_all_without_bucket_filter_skips_a_spent_document(registry, monkeypatch):
    from api import connectors as connectors_api

    await _exhaust_budget(registry)
    service = _endpoint_service([_listed(BROKEN, "broken.docx"), _listed(HEALTHY, "fine.pdf")])

    response = await _call_connector_sync(
        service, connectors_api.ConnectorSyncBody(sync_all=True), monkeypatch
    )

    assert response.status_code == 201
    assert _ingested_ids(service) == [HEALTHY]


@pytest.mark.asyncio
async def test_sync_all_retries_the_document_once_its_source_version_changes(registry, monkeypatch):
    from api import connectors as connectors_api

    await _exhaust_budget(registry, etag="e1")
    service = _endpoint_service([_listed(BROKEN, "broken.docx", etag="e2")])

    await _call_connector_sync(
        service, connectors_api.ConnectorSyncBody(sync_all=True), monkeypatch
    )

    assert _ingested_ids(service) == [BROKEN]


# ---------------------------------------------------------------------------
# Recovery: clear a failure, then ingest the bucket again
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_following_the_dialog_instructions_attempts_the_document_again(registry, monkeypatch):
    """A document that failed before indexing is absent from the index, so
    Knowledge Sync (no selection) cannot reach it. The dialog tells the user to
    ingest the bucket again after clearing the failure, so that path must."""
    from api import connectors as connectors_api

    await _exhaust_budget(registry)
    listed = [_listed(BROKEN, "broken.docx")]

    # Still blocked while the failure stands.
    blocked = _endpoint_service(listed)
    response = await _call_connector_sync(
        blocked,
        connectors_api.ConnectorSyncBody(bucket_filter=["bucket"]),
        monkeypatch,
    )
    assert _json(response)["status"] == "no_files"
    assert _ingested_ids(blocked) == []

    # "Retry" in the dialog: clear the failure.
    user = SimpleNamespace(user_id=USER)
    async with registry() as session:
        cleared = await connectors_api.clear_failed_ingestions(
            connectors_api.ClearFailedIngestionsBody(connector_type=CONNECTOR, file_id=BROKEN),
            user=user,
            session=session,
        )
    assert _json(cleared) == {"cleared": 1}

    # Knowledge Sync alone does not retry it: nothing about it is indexed.
    sync_only = _endpoint_service(listed)
    response = await _call_connector_sync(
        sync_only, connectors_api.ConnectorSyncBody(), monkeypatch
    )
    assert _json(response)["status"] == "no_files"
    assert _ingested_ids(sync_only) == []

    # Ingesting the bucket again, as the dialog says, attempts it.
    again = _endpoint_service(listed)
    response = await _call_connector_sync(
        again, connectors_api.ConnectorSyncBody(bucket_filter=["bucket"]), monkeypatch
    )
    assert response.status_code == 201
    assert _ingested_ids(again) == [BROKEN]
