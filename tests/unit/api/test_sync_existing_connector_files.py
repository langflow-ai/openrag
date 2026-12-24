"""Outcome contract of _sync_existing_connector_files — the shared
no-selection Sync flow behind both connector_sync and sync_all_connectors."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from api import connectors as connectors_api


def _make_services():
    connector_service = MagicMock()
    connector_service.sync_specific_files = AsyncMock(return_value="task-1")
    connector_service.sync_connector_files = AsyncMock(return_value="task-2")
    connector_service.get_connector = AsyncMock(return_value=MagicMock())
    working_connection = MagicMock()
    working_connection.connection_id = "conn-1"
    return connector_service, working_connection


async def _run(
    connector_service,
    working_connection,
    *,
    connector_type="google_drive",
    existing_file_ids=None,
    existing_filenames=None,
    **kwargs,
):
    return await connectors_api._sync_existing_connector_files(
        connector_type=connector_type,
        working_connection=working_connection,
        user_id="user-1",
        connector_service=connector_service,
        session_manager=MagicMock(),
        jwt_token="jwt",
        existing_file_ids=existing_file_ids or [],
        existing_filenames=existing_filenames or [],
        id_field="connector_file_id",
        **kwargs,
    )


@pytest.mark.asyncio
async def test_oauth_sync_uses_connector_replace_capability(monkeypatch):
    monkeypatch.setattr(
        connectors_api, "reconcile_orphans_for_connector_type", AsyncMock(return_value=[])
    )
    connector_service, working_connection = _make_services()

    result = await _run(connector_service, working_connection, existing_file_ids=["f1", "f2"])

    assert result == {"outcome": "synced", "task_id": "task-1"}
    call = connector_service.sync_specific_files.await_args
    assert call.args[2] == ["f1", "f2"]
    # google_drive declares SYNC_REPLACES_DUPLICATES=True.
    assert call.kwargs["replace_duplicates"] is True


@pytest.mark.asyncio
async def test_deleted_only_when_orphan_reconcile_removes_everything(monkeypatch):
    monkeypatch.setattr(
        connectors_api,
        "reconcile_orphans_for_connector_type",
        AsyncMock(return_value=["f1", "f2"]),
    )
    connector_service, working_connection = _make_services()

    result = await _run(connector_service, working_connection, existing_file_ids=["f1", "f2"])

    assert result == {"outcome": "deleted_only"}
    connector_service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_false_skips_orphan_pass(monkeypatch):
    reconcile = AsyncMock(return_value=["f1"])
    monkeypatch.setattr(connectors_api, "reconcile_orphans_for_connector_type", reconcile)
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        existing_file_ids=["f1"],
        reconcile=False,
    )

    assert result["outcome"] == "synced"
    reconcile.assert_not_awaited()


@pytest.mark.asyncio
async def test_timestamp_connector_up_to_date_when_no_changes(monkeypatch):
    monkeypatch.setattr(
        connectors_api, "reconcile_orphans_for_connector_type", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=([], [])))
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1"],
    )

    assert result == {"outcome": "up_to_date"}
    connector_service.sync_specific_files.assert_not_awaited()


def _label_result(updated=(), unchanged=(), not_found=(), failed=()):
    return {
        "updated": list(updated),
        "unchanged": list(unchanged),
        "not_found": list(not_found),
        "failed": list(failed),
    }


def _up_to_date(monkeypatch, label_result=None, label_error=None):
    monkeypatch.setattr(
        connectors_api, "reconcile_orphans_for_connector_type", AsyncMock(return_value=[])
    )

    async def unchanged_listing(
        connector, connector_type, user_id, session_manager, jwt_token, ids_to_sync
    ):
        return [], list(ids_to_sync)

    monkeypatch.setattr(connectors_api, "bucket_changed_file_ids", unchanged_listing)
    label = AsyncMock(return_value=label_result, side_effect=label_error)
    monkeypatch.setattr(connectors_api, "label_indexed_documents", label)
    return label


@pytest.mark.asyncio
async def test_up_to_date_sync_labels_indexed_files_when_filter_ids_are_set(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"], unchanged=["k2"]))
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
        filter_ids=["f1"],
    )

    assert result == {"outcome": "up_to_date", "filters_applied": True}
    connector_service.sync_specific_files.assert_not_awaited()
    assert label.await_args.args[:2] == (["f1"], "user-1")
    assert label.await_args.kwargs["connector_file_ids"] == ["k1", "k2"]


@pytest.mark.asyncio
async def test_up_to_date_sync_skips_documents_the_caller_does_not_own(monkeypatch):
    _up_to_date(monkeypatch, _label_result(updated=["k1"], not_found=["shared"]))
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "shared"],
        filter_ids=["f1"],
    )

    assert result == {"outcome": "up_to_date", "filters_applied": True, "filters_skipped": 1}


@pytest.mark.asyncio
async def test_up_to_date_sync_does_not_fail_when_no_document_is_owned(monkeypatch):
    _up_to_date(monkeypatch, _label_result(not_found=["shared"]))
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["shared"],
        filter_ids=["f1"],
    )

    assert result == {"outcome": "up_to_date", "filters_skipped": 1}


@pytest.mark.asyncio
async def test_up_to_date_sync_fails_when_a_label_write_fails(monkeypatch):
    _up_to_date(monkeypatch, _label_result(updated=["k1"], failed=["k2"]))
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
        filter_ids=["f1"],
    )

    assert result["outcome"] == "filter_error"
    assert result["response"].status_code == 500
    assert json.loads(result["response"].body)["failed"] == ["k2"]


@pytest.mark.asyncio
async def test_up_to_date_sync_fails_when_opensearch_is_down(monkeypatch):
    _up_to_date(monkeypatch, label_error=RuntimeError("OpenSearch client unavailable"))
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1"],
        filter_ids=["f1"],
    )

    assert result["outcome"] == "filter_error"
    assert result["response"].status_code == 500


@pytest.mark.asyncio
async def test_timestamp_connector_syncs_only_changed_ids_with_replace(monkeypatch):
    monkeypatch.setattr(
        connectors_api, "reconcile_orphans_for_connector_type", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=(["k2"], []))
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
    )

    assert result == {"outcome": "synced", "task_id": "task-1"}
    call = connector_service.sync_specific_files.await_args
    assert call.args[2] == ["k2"]
    assert call.kwargs["replace_duplicates"] is True


@pytest.mark.asyncio
async def test_partial_change_labels_the_unchanged_files_and_syncs_the_rest(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"], not_found=["shared"]))
    monkeypatch.setattr(
        connectors_api,
        "bucket_changed_file_ids",
        AsyncMock(return_value=(["k2"], ["k1", "shared"])),
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2", "shared"],
        filter_ids=["f1"],
    )

    assert result == {"outcome": "synced", "task_id": "task-1", "filters_skipped": 1}
    assert label.await_args.kwargs["connector_file_ids"] == ["k1", "shared"]
    call = connector_service.sync_specific_files.await_args
    assert call.args[2] == ["k2"]
    assert call.kwargs["filter_ids"] == ["f1"]


@pytest.mark.asyncio
async def test_capped_sync_does_not_label_files_absent_from_the_source(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=([], ["k1"]))
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "gone"],
        filter_ids=["f1"],
        reconcile=False,
    )

    assert result["outcome"] == "up_to_date"
    assert label.await_args.kwargs["connector_file_ids"] == ["k1"]


@pytest.mark.asyncio
async def test_capped_sync_labels_only_max_files_unchanged_documents(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=([], ["k1", "k2"]))
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
        filter_ids=["f1"],
        reconcile=False,
        max_files=1,
    )

    assert result["outcome"] == "up_to_date"
    assert label.await_args.kwargs["connector_file_ids"] == ["k1"]


@pytest.mark.asyncio
async def test_partial_change_label_failure_starts_no_task(monkeypatch):
    _up_to_date(monkeypatch, _label_result(failed=["k1"]))
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=(["k2"], ["k1"]))
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
        filter_ids=["f1"],
    )

    assert result["outcome"] == "filter_error"
    connector_service.sync_specific_files.assert_not_awaited()


@pytest.mark.asyncio
async def test_filename_fallback_when_no_ids(monkeypatch):
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        existing_filenames=["a.pdf", "b.pdf"],
    )

    assert result == {"outcome": "synced", "task_id": "task-2"}
    call = connector_service.sync_connector_files.await_args
    assert call.kwargs["filename_filter"] == {"a.pdf", "b.pdf"}


@pytest.mark.asyncio
async def test_capped_mixed_sync_spends_one_file_budget_across_label_and_ingest(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=(["k2"], ["k1"]))
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
        filter_ids=["f1"],
        reconcile=False,
        max_files=1,
    )

    # The one allowed file went to labeling, so nothing is queued for ingest.
    assert label.await_args.kwargs["connector_file_ids"] == ["k1"]
    connector_service.sync_specific_files.assert_not_awaited()
    assert result == {"outcome": "up_to_date", "filters_applied": True}


@pytest.mark.asyncio
async def test_capped_mixed_sync_ingests_with_the_budget_left_after_labeling(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api,
        "bucket_changed_file_ids",
        AsyncMock(return_value=(["k2", "k3"], ["k1"])),
    )
    connector_service, working_connection = _make_services()

    await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2", "k3"],
        filter_ids=["f1"],
        reconcile=False,
        max_files=2,
    )

    assert label.await_args.kwargs["connector_file_ids"] == ["k1"]
    assert connector_service.sync_specific_files.await_args.args[2] == ["k2"]


@pytest.mark.asyncio
async def test_uncapped_mixed_sync_labels_and_ingests_everything(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api,
        "bucket_changed_file_ids",
        AsyncMock(return_value=(["k2", "k3"], ["k1"])),
    )
    connector_service, working_connection = _make_services()

    await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2", "k3"],
        filter_ids=["f1"],
        reconcile=False,
    )

    assert label.await_args.kwargs["connector_file_ids"] == ["k1"]
    assert connector_service.sync_specific_files.await_args.args[2] == ["k2", "k3"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed, expected",
    [
        (["k2"], {"outcome": "synced", "task_id": "task-1"}),
        ([], {"outcome": "up_to_date", "filters_applied": True}),
    ],
)
async def test_capped_sync_does_not_spend_the_budget_on_an_already_labeled_file(
    monkeypatch, changed, expected
):
    from types import SimpleNamespace

    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=(changed, ["k1"]))
    )

    class _LabeledIndex:
        async def search(self, index, body):
            # k1 is indexed, and no chunk of it lacks the filter's label.
            lacking = "must_not" in str(body["query"])
            buckets = [] if lacking else [{"key": "k1"}]
            return {"aggregations": {"connector_ids": {"buckets": buckets}}}

        async def get(self, index, id):
            labeled = {"filters": {"labels": ["collection:f1"]}}
            return {"found": True, "_source": {"query_data": labeled}}

    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=_LabeledIndex()))
    monkeypatch.setattr("config.settings.get_index_name", lambda: "documents")
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "k2"],
        filter_ids=["f1"],
        reconcile=False,
        max_files=1,
    )

    label.assert_not_awaited()
    assert result == expected
    if changed:
        assert connector_service.sync_specific_files.await_args.args[2] == changed


@pytest.mark.asyncio
async def test_reconcile_labels_only_ids_the_selected_connection_listed(monkeypatch):
    label = _up_to_date(monkeypatch, _label_result(updated=["k1"]))
    monkeypatch.setattr(
        connectors_api, "bucket_changed_file_ids", AsyncMock(return_value=([], ["k1"]))
    )
    connector_service, working_connection = _make_services()

    result = await _run(
        connector_service,
        working_connection,
        connector_type="aws_s3",
        existing_file_ids=["k1", "other-connection"],
        filter_ids=["f1"],
    )

    assert result == {"outcome": "up_to_date", "filters_applied": True}
    assert label.await_args.kwargs["connector_file_ids"] == ["k1"]
    connector_service.sync_specific_files.assert_not_awaited()
