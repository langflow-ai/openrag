"""Filter membership on ingest: the access check, the stamp, and scoped search."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from api.knowledge_filter import normalize_query_data
from api.v1._filter_resolution import _strip_wildcards
from models.tasks import FileTask, TaskStatus, UploadTask
from services import collection_membership
from services.collection_membership import (
    _documents_query,
    _ids_query,
    apply_collection_labels,
    build_own_document_chunks_query,
    collection_label,
    normalize_filter_ids,
    update_filter_documents,
    validate_ingest_filter_ids,
)
from services.search_service import _build_search_filter_clauses
from session_manager import User
from utils.opensearch_queries import build_filter_clauses

USER = User(user_id="user-1", email="u@example.com", name="User", jwt_token="Bearer tok")


# --- access check -----------------------------------------------------------


@pytest.fixture(autouse=True)
def _ledger(membership_db):
    """Filter intent is saved to the ledger; give every test here a real one."""


class _FilterService:
    def __init__(self, visible: set[str], query_data: dict[str, str] | None = None):
        self.visible = visible
        self.query_data = query_data or {}
        self.calls: list[str] = []

    async def get_knowledge_filter(self, filter_id, user_id=None, jwt_token=None):
        self.calls.append(filter_id)
        if filter_id in self.visible:
            doc = {"id": filter_id}
            if filter_id in self.query_data:
                doc["query_data"] = self.query_data[filter_id]
            return {"success": True, "filter": doc}
        return {"success": False, "error": "Knowledge filter not found"}


def _allow(monkeypatch, allowed: bool):
    monkeypatch.setattr(
        "auth.permission_dependencies.has_effective_permission",
        AsyncMock(return_value=allowed),
    )


@pytest.mark.asyncio
async def test_validate_accepts_visible_filters_with_edit_permission(monkeypatch):
    _allow(monkeypatch, True)
    service = _FilterService({"f1", "f2"})

    result = await validate_ingest_filter_ids(
        ["f1", "f2"], request=Mock(), user=USER, rbac=Mock(), knowledge_filter_service=service
    )

    assert result is None
    assert service.calls == ["f1", "f2"]


@pytest.mark.asyncio
async def test_validate_rejects_unknown_filter_with_404(monkeypatch):
    _allow(monkeypatch, True)

    result = await validate_ingest_filter_ids(
        ["f1", "missing"],
        request=Mock(),
        user=USER,
        rbac=Mock(),
        knowledge_filter_service=_FilterService({"f1"}),
    )

    assert result.status_code == 404
    assert json.loads(result.body)["filter_id"] == "missing"


@pytest.mark.asyncio
async def test_validate_rejects_caller_without_edit_permission_with_403(monkeypatch):
    _allow(monkeypatch, False)
    service = _FilterService({"f1"})

    result = await validate_ingest_filter_ids(
        ["f1"], request=Mock(), user=USER, rbac=Mock(), knowledge_filter_service=service
    )

    assert result.status_code == 403
    assert service.calls == []


@pytest.mark.asyncio
async def test_validate_rejects_a_filter_with_another_scope_with_400(monkeypatch):
    # Members must match every condition, so they would never come back from a
    # filter scoped by, say, connector type (like the onboarding docs filter).
    _allow(monkeypatch, True)
    service = _FilterService(
        {"f1"},
        {"f1": json.dumps({"filters": {"connector_types": ["openrag_docs"], "owners": ["*"]}})},
    )

    result = await validate_ingest_filter_ids(
        ["f1"], request=Mock(), user=USER, rbac=Mock(), knowledge_filter_service=service
    )

    assert result.status_code == 400
    assert json.loads(result.body)["scoped_by"] == ["connector_types"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "labels", [["important"], ["*", "important"], ["collection:f1", "collection:other"]]
)
async def test_validate_rejects_a_filter_with_other_labels_with_400(monkeypatch, labels):
    # Search ORs the values of one dimension, so adding collection:f1 next to
    # another label would widen the filter to everything carrying that label.
    _allow(monkeypatch, True)
    service = _FilterService({"f1"}, {"f1": json.dumps({"filters": {"labels": labels}})})

    result = await validate_ingest_filter_ids(
        ["f1"], request=Mock(), user=USER, rbac=Mock(), knowledge_filter_service=service
    )

    assert result.status_code == 400
    assert json.loads(result.body)["scoped_by"] == ["labels"]


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", [["*"], [], ["collection:f1"], ["*", "collection:f1"]])
async def test_validate_accepts_wildcard_or_own_labels(monkeypatch, labels):
    _allow(monkeypatch, True)
    service = _FilterService({"f1"}, {"f1": json.dumps({"filters": {"labels": labels}})})

    result = await validate_ingest_filter_ids(
        ["f1"], request=Mock(), user=USER, rbac=Mock(), knowledge_filter_service=service
    )

    assert result is None


@pytest.mark.asyncio
async def test_validate_accepts_a_filter_scoped_only_by_membership(monkeypatch):
    _allow(monkeypatch, True)
    service = _FilterService(
        {"f1"},
        {
            "f1": json.dumps(
                {"filters": {"data_sources": ["*"], "labels": ["collection:f1"]}, "limit": 5}
            )
        },
    )

    result = await validate_ingest_filter_ids(
        ["f1"], request=Mock(), user=USER, rbac=Mock(), knowledge_filter_service=service
    )

    assert result is None


def test_normalize_filter_ids_drops_blanks_and_duplicates():
    assert normalize_filter_ids(["a", " ", "b", "a", "", None]) == ["a", "b"]
    assert normalize_filter_ids("a") == ["a"]
    assert normalize_filter_ids(None) == []


# --- router: rejected before a task is created --------------------------------

_RBAC = SimpleNamespace(has_permission=AsyncMock(return_value=True))


@pytest.fixture
def collections_flag(monkeypatch):
    """Turn OPENRAG_FILTER_COLLECTIONS_ENABLED on or off for one test."""

    def _set(enabled: bool):
        monkeypatch.setenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "true" if enabled else "false")

    return _set


def _router_kwargs(task_service, *, filter_ids, files=None, filter_service=None):
    return dict(
        request=Mock(),
        file=files if files is not None else [MagicMock()],
        session_id=None,
        existing_task_id=None,
        rejected_files=None,
        settings_json=None,
        tweaks_json=None,
        replace_duplicates="true",
        create_filter="false",
        preview="false",
        filter_ids=filter_ids,
        document_service=Mock(),
        langflow_file_service=Mock(),
        session_manager=Mock(),
        task_service=task_service,
        user=USER,
        rbac=_RBAC,
        knowledge_filter_service=filter_service or _FilterService(set()),
    )


def test_collections_flag_defaults_to_off(monkeypatch):
    from config.settings import is_filter_collections_flag_enabled

    monkeypatch.delenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", raising=False)
    assert is_filter_collections_flag_enabled() is False
    monkeypatch.setenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "true")
    assert is_filter_collections_flag_enabled() is True


@pytest.mark.asyncio
async def test_router_rejects_filter_ids_while_collections_flag_is_off(
    monkeypatch, collections_flag
):
    from api import router

    collections_flag(False)
    _allow(monkeypatch, True)
    task_service = MagicMock()
    task_service.create_upload_task = AsyncMock()
    task_service.create_langflow_upload_task = AsyncMock()
    filter_service = _FilterService({"f1"})

    response = await router.upload_ingest_router(
        **_router_kwargs(task_service, filter_ids=["f1"], filter_service=filter_service)
    )

    assert response.status_code == 400
    body = json.loads(response.body)
    assert "OPENRAG_FILTER_COLLECTIONS_ENABLED" in body["error"]
    assert filter_service.calls == []
    task_service.create_upload_task.assert_not_awaited()
    task_service.create_langflow_upload_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_router_ignores_collections_flag_without_filter_ids(monkeypatch, collections_flag):
    from api import router

    collections_flag(False)
    _allow(monkeypatch, True)
    monkeypatch.setattr(
        router,
        "get_openrag_config",
        lambda: SimpleNamespace(knowledge=SimpleNamespace(disable_ingest_with_langflow=True)),
    )
    monkeypatch.setattr("api.documents._ensure_index_exists", AsyncMock())
    monkeypatch.setattr(router, "read_upload_within_limit", AsyncMock(return_value=b"hi"))
    task_service = MagicMock()
    task_service.create_upload_task = AsyncMock(return_value="t1")
    upload = MagicMock(filename="a.txt", content_type="text/plain")

    response = await router.upload_ingest_router(
        **_router_kwargs(task_service, filter_ids=None, files=[upload])
    )

    assert response.status_code == 202
    task_service.create_upload_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_router_rejects_unknown_filter_before_creating_a_task(monkeypatch, collections_flag):
    from api import router

    collections_flag(True)
    _allow(monkeypatch, True)
    task_service = MagicMock()
    task_service.create_upload_task = AsyncMock()
    task_service.create_langflow_upload_task = AsyncMock()

    response = await router.upload_ingest_router(
        request=Mock(),
        file=[MagicMock()],
        session_id=None,
        existing_task_id=None,
        rejected_files=None,
        settings_json=None,
        tweaks_json=None,
        replace_duplicates="true",
        create_filter="false",
        preview="false",
        filter_ids=["missing"],
        document_service=Mock(),
        langflow_file_service=Mock(),
        session_manager=Mock(),
        task_service=task_service,
        user=USER,
        rbac=_RBAC,
        knowledge_filter_service=_FilterService(set()),
    )

    assert response.status_code == 404
    task_service.create_upload_task.assert_not_awaited()
    task_service.create_langflow_upload_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_langflow", [True, False])
async def test_router_forwards_filter_ids_on_both_ingest_paths(
    monkeypatch, disable_langflow, collections_flag
):
    from api import router

    collections_flag(True)
    _allow(monkeypatch, True)
    monkeypatch.setattr(
        router,
        "get_openrag_config",
        lambda: SimpleNamespace(
            knowledge=SimpleNamespace(disable_ingest_with_langflow=disable_langflow)
        ),
    )
    monkeypatch.setattr("api.documents._ensure_index_exists", AsyncMock())
    task_service = MagicMock()
    task_service.create_upload_task = AsyncMock(return_value="t1")
    task_service.create_langflow_upload_task = AsyncMock(return_value="t1")
    upload = MagicMock(filename="a.txt", content_type="text/plain")
    monkeypatch.setattr(router, "read_upload_within_limit", AsyncMock(return_value=b"hi"))

    response = await router.upload_ingest_router(
        request=Mock(),
        file=[upload],
        session_id=None,
        existing_task_id=None,
        rejected_files=None,
        settings_json=None,
        tweaks_json=None,
        replace_duplicates="true",
        create_filter="false",
        preview="false",
        filter_ids=["f1", "f1", "f2"],
        document_service=Mock(),
        langflow_file_service=Mock(),
        session_manager=Mock(),
        task_service=task_service,
        user=USER,
        rbac=_RBAC,
        knowledge_filter_service=_FilterService({"f1", "f2"}),
    )

    assert response.status_code == 202
    create = (
        task_service.create_upload_task
        if disable_langflow
        else task_service.create_langflow_upload_task
    )
    assert create.await_args.kwargs["filter_ids"] == ["f1", "f2"]
    assert json.loads(response.body)["filter_ids"] == ["f1", "f2"]


# --- the stamp ---------------------------------------------------------------


class _VersionConflict(Exception):
    status_code = 409


class _FakeOpenSearch:
    """Filters with sequence numbers, so conditional writes behave like OpenSearch."""

    def __init__(self, filters: dict[str, dict], ubq_responses: list[dict] | None = None):
        self.filters = filters
        self.seq_no = dict.fromkeys(filters, 0)
        self.update_by_query_calls: list[dict] = []
        self.filter_updates: list[tuple[str, dict]] = []
        self.ubq_responses = list(ubq_responses or [])
        # Runs once, between the read and the conditional write of a filter.
        self.before_write = None
        # filename -> {"document_id", "labels"} for documents user-1 owns.
        self.owned: dict[str, dict] = {}
        self.search_calls: list[dict] = []

    async def search(self, index, body):
        self.search_calls.append(body)
        aggs = body.get("aggs") or {}
        if any(
            name in aggs for name in ("document_id", "connector_file_id", "filename", "documents")
        ):
            owned = []
            for filename, doc in self.owned.items():
                owned.append(
                    {
                        "filename": filename,
                        "document_id": doc.get("document_id"),
                        "connector_file_id": doc.get("connector_file_id"),
                        "connector_type": doc.get("connector_type"),
                        "owner": "user-1",
                    }
                )
            matches = [chunk for chunk in owned if _clause_matches(body["query"], chunk)]
            aggregations = {}
            for name, spec in aggs.items():
                if "terms" not in spec:
                    continue
                field = spec["terms"]["field"].removesuffix(".keyword")
                keys = []
                for chunk in matches:
                    value = chunk.get(field)
                    if isinstance(value, str) and value not in keys:
                        keys.append(value)
                aggregations[name] = {"buckets": [{"key": key} for key in keys]}
            if "documents" in aggs:
                keys = {
                    (c.get("document_id"), c.get("connector_file_id"), c.get("connector_type"))
                    for c in matches
                }
                aggregations["documents"] = {
                    "buckets": [
                        {
                            "key": {
                                "document_id": document_id,
                                "connector_file_id": file_id,
                                "connector_type": connector_type,
                            }
                        }
                        for document_id, file_id, connector_type in keys
                    ]
                }
            return {"aggregations": aggregations}
        name_clause, owner_clause = body["query"]["bool"]["filter"]
        owner = owner_clause.get("term", {}).get("owner")
        doc = next(
            (self.owned[n] for n in name_clause["terms"]["filename"] if n in self.owned),
            None,
        )
        if owner != "user-1":
            doc = None
        if "aggs" in body:
            labels = doc["labels"] if doc else []
            return {"aggregations": {"labels": {"buckets": [{"key": label} for label in labels]}}}
        hits = [{"_source": {"document_id": doc["document_id"]}}] if doc else []
        return {"hits": {"hits": hits}}

    async def ping(self):
        return True

    async def get(self, index, id):
        assert index == "knowledge_filters"
        if id in self.filters:
            return {
                "found": True,
                "_source": dict(self.filters[id]),
                "_seq_no": self.seq_no[id],
                "_primary_term": 1,
            }
        return {"found": False}

    async def update_by_query(self, index, body, **kwargs):
        self.update_by_query_calls.append({"index": index, "body": body, **kwargs})
        if self.ubq_responses:
            return self.ubq_responses.pop(0)
        return {"total": 1, "updated": 1, "version_conflicts": 0, "failures": []}

    def edit(self, id, **fields):
        """A concurrent writer, e.g. someone saving the filter."""
        self.filters[id] = {**self.filters[id], **fields}
        self.seq_no[id] += 1

    async def update(self, index, id, body, if_seq_no=None, if_primary_term=None, **kwargs):
        if self.before_write is not None:
            hook, self.before_write = self.before_write, None
            hook()
        if if_seq_no is not None and if_seq_no != self.seq_no[id]:
            raise _VersionConflict("version conflict")
        self.filter_updates.append((id, body["doc"]))
        self.edit(id, **body["doc"])
        return {"result": "updated"}


def _install(monkeypatch, fake):
    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=fake))
    monkeypatch.setattr("config.settings.get_index_name", lambda: "documents")


def _task(*file_tasks: FileTask) -> UploadTask:
    return UploadTask(
        task_id="t1",
        total_files=len(file_tasks),
        file_tasks={ft.file_path: ft for ft in file_tasks},
    )


def _file(path, status, document_id="doc-" + "x", filter_ids=("f1",)):
    return FileTask(
        file_path=path, status=status, document_id=document_id, filter_ids=tuple(filter_ids)
    )


def _query_data(filters=None):
    return json.dumps({"filters": filters or {"data_sources": ["*"]}, "limit": 10})


@pytest.mark.asyncio
async def test_stamp_labels_only_successful_files_owned_by_the_caller(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ok = _file("a", TaskStatus.COMPLETED, document_id="doc-a")
    dup = _file("b", TaskStatus.SKIPPED, document_id="doc-b")
    failed = _file("c", TaskStatus.FAILED, document_id="doc-c")
    no_doc = _file("d", TaskStatus.SKIPPED, document_id=None)

    await apply_collection_labels(_task(ok, dup, failed, no_doc), "user-1")

    stamped = [
        next(
            clause["terms"]["document_id"][0]
            for clause in call["body"]["query"]["bool"]["filter"][0]["bool"]["should"]
            if "document_id" in clause["terms"]
        )
        for call in fake.update_by_query_calls
    ]
    assert stamped == ["doc-a", "doc-b"]
    call = fake.update_by_query_calls[0]
    assert call["index"] == "documents"
    assert call["refresh"] is True
    assert call["body"]["query"]["bool"]["filter"][1] == {"term": {"owner": "user-1"}}
    assert call["body"]["script"]["params"]["labels"] == ["collection:f1"]
    assert ok.collection_labels_applied and dup.collection_labels_applied
    assert not failed.collection_labels_applied


@pytest.mark.asyncio
async def test_first_membership_write_adds_the_labels_condition_once(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)

    await apply_collection_labels(
        _task(
            _file("a", TaskStatus.COMPLETED, document_id="doc-a"),
            _file("b", TaskStatus.COMPLETED, document_id="doc-b"),
        ),
        "user-1",
    )
    await apply_collection_labels(
        _task(_file("c", TaskStatus.COMPLETED, document_id="doc-c")), "user-1"
    )

    assert [fid for fid, _ in fake.filter_updates] == ["f1"]
    saved = json.loads(fake.filters["f1"]["query_data"])
    assert saved["filters"] == {"data_sources": ["*"], "labels": ["collection:f1"]}
    assert saved["limit"] == 10


@pytest.mark.asyncio
async def test_deleted_filter_is_skipped_and_others_still_apply(monkeypatch):
    fake = _FakeOpenSearch({"f2": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    warn = Mock()
    monkeypatch.setattr(collection_membership.logger, "warning", warn)

    ft = _file("a", TaskStatus.COMPLETED, document_id="doc-a", filter_ids=("gone", "f2"))
    await apply_collection_labels(_task(ft), "user-1")

    assert fake.update_by_query_calls[0]["body"]["script"]["params"]["labels"] == ["collection:f2"]
    assert [fid for fid, _ in fake.filter_updates] == ["f2"]
    assert any(c.kwargs.get("filter_id") == "gone" for c in warn.call_args_list)


@pytest.mark.asyncio
async def test_only_deleted_filters_means_no_write(monkeypatch):
    fake = _FakeOpenSearch({})
    _install(monkeypatch, fake)

    await apply_collection_labels(_task(_file("a", TaskStatus.COMPLETED)), "user-1")

    assert fake.update_by_query_calls == []
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_failed_label_write_leaves_file_completed_with_a_warning(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.update_by_query = AsyncMock(side_effect=RuntimeError("boom"))
    _install(monkeypatch, fake)
    ft = _file("a", TaskStatus.COMPLETED, document_id="doc-a")

    await apply_collection_labels(_task(ft), "user-1")

    assert ft.status == TaskStatus.COMPLETED
    assert "collection_warning" in ft.result
    assert not ft.collection_labels_applied
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_label_write_matching_none_of_the_callers_chunks_warns(monkeypatch):
    # Same content already indexed, but as another user's (or shared) document.
    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}},
        ubq_responses=[{"total": 0, "updated": 0, "version_conflicts": 0, "failures": []}],
    )
    _install(monkeypatch, fake)
    ft = _file("a", TaskStatus.SKIPPED, document_id="doc-theirs")

    await apply_collection_labels(_task(ft), "user-1")

    assert not ft.collection_labels_applied
    assert "collection_warning" in ft.result
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_filename_duplicate_joins_through_the_callers_existing_document(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {"document_id": "doc-old", "labels": []}
    _install(monkeypatch, fake)
    ft = FileTask(
        file_path="/tmp/x", filename="report.pdf", status=TaskStatus.SKIPPED, filter_ids=("f1",)
    )

    await apply_collection_labels(_task(ft), "user-1")

    assert ft.document_id == "doc-old"
    stamped = fake.update_by_query_calls[0]["body"]["query"]["bool"]["filter"][0]
    assert {"terms": {"document_id": ["doc-old"]}} in stamped["bool"]["should"]
    assert {"terms": {"connector_file_id": ["doc-old"]}} in stamped["bool"]["should"]
    assert ft.collection_labels_applied


def _clause_matches(clause, chunk) -> bool:
    """Whether one OpenSearch clause matches a stored chunk."""
    if "term" in clause:
        field, value = next(iter(clause["term"].items()))
        return chunk.get(field) == value
    if "terms" in clause:
        field, values = next(iter(clause["terms"].items()))
        return chunk.get(field.removesuffix(".keyword")) in values
    body = clause.get("bool") or {}
    if not all(_clause_matches(part, chunk) for part in body.get("filter") or []):
        return False
    should = body.get("should") or []
    if should:
        hits = sum(1 for part in should if _clause_matches(part, chunk))
        if hits < body.get("minimum_should_match", 1):
            return False
    return True


def _shared_bucket_key_chunks(fake, chunks):
    """Index whose chunks are filtered by the query the membership code sends.

    Two connectors can store the same ``bucket::key`` and the same hash of that
    key as ``document_id``. The fake applies the write query, so a missing
    connector-type constraint shows up as the other provider receiving the label.
    """
    fake.chunks = chunks

    async def search(index, body):
        fake.search_calls.append(body)
        matches = [chunk for chunk in fake.chunks if _clause_matches(body["query"], chunk)]
        aggs = body.get("aggs") or {}
        if "documents" in aggs:
            keys = {
                (c.get("document_id"), c.get("connector_file_id"), c.get("connector_type"))
                for c in matches
            }
            return {
                "aggregations": {
                    "documents": {
                        "buckets": [
                            {
                                "key": {
                                    "document_id": document_id,
                                    "connector_file_id": file_id,
                                    "connector_type": connector_type,
                                }
                            }
                            for document_id, file_id, connector_type in keys
                        ]
                    }
                }
            }
        if "connector_ids" in aggs or "document_ids" in aggs:
            asked = set((aggs.get("connector_ids") or {}).get("terms", {}).get("include") or [])
            asked.update((aggs.get("document_ids") or {}).get("terms", {}).get("include") or [])
            connector_ids = []
            document_ids = []
            for chunk in matches:
                if chunk.get("connector_file_id") in asked:
                    connector_ids.append(chunk["connector_file_id"])
                if chunk.get("document_id") in asked:
                    document_ids.append(chunk["document_id"])
            return {
                "aggregations": {
                    "connector_ids": {
                        "buckets": [{"key": key} for key in dict.fromkeys(connector_ids)]
                    },
                    "document_ids": {
                        "buckets": [{"key": key} for key in dict.fromkeys(document_ids)]
                    },
                }
            }
        hits = [{"_source": {"document_id": chunk["document_id"]}} for chunk in matches[:1]]
        return {"hits": {"hits": hits}}

    async def update_by_query(index, body, **kwargs):
        fake.update_by_query_calls.append({"index": index, "body": body, **kwargs})
        labels = body["script"]["params"]["labels"]
        matched = 0
        updated = 0
        for chunk in fake.chunks:
            if not _clause_matches(body["query"], chunk):
                continue
            matched += 1
            before = list(chunk.get("labels") or [])
            chunk["labels"] = list(dict.fromkeys([*before, *labels]))
            if chunk["labels"] != before:
                updated += 1
        return {"total": matched, "updated": updated, "version_conflicts": 0, "failures": []}

    fake.search = search
    fake.update_by_query = update_by_query


def _same_name_documents(fake, documents):
    """Search over several documents that share a filename.

    ``documents`` is a list of ``{"document_id", "connector_file_id", "filename"}``.
    Only id-based and filename-based lookups are answered, as the code issues them.
    """

    async def search(index, body):
        fake.search_calls.append(body)
        first = body["query"]["bool"]["filter"][0]
        if "should" in first["bool"]:
            ids = set()
            for clause in first["bool"]["should"]:
                for field, values in clause["terms"].items():
                    if field.startswith("connector_file_id"):
                        ids.update(values)
            matches = [d for d in documents if d["connector_file_id"] in ids]
        else:
            names = set(first["terms"]["filename"])
            matches = [d for d in documents if d["filename"] in names]
        return {"hits": {"hits": [{"_source": {"document_id": d["document_id"]}} for d in matches]}}

    fake.search = search


def _stamped_document_ids(fake):
    return [
        clause["terms"]["document_id"][0]
        for call in fake.update_by_query_calls
        for clause in call["body"]["query"]["bool"]["filter"][0]["bool"]["should"]
        if "document_id" in clause["terms"]
    ]


@pytest.mark.asyncio
async def test_queued_connector_id_labels_only_its_own_document_among_same_name_files(
    monkeypatch,
):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _same_name_documents(
        fake,
        [
            {
                "document_id": "doc-1",
                "connector_file_id": "folder-a/report.pdf",
                "filename": "report.pdf",
            },
            {
                "document_id": "doc-2",
                "connector_file_id": "folder-b/report.pdf",
                "filename": "report.pdf",
            },
        ],
    )
    _install(monkeypatch, fake)
    # A queued string id, skipped because "report.pdf" is already indexed.
    ft = FileTask(
        file_path="folder-b/report.pdf",
        filename="report.pdf",
        status=TaskStatus.SKIPPED,
        filter_ids=("f1",),
        connector_file_id="folder-b/report.pdf",
        connector_type="aws_s3",
    )

    await apply_collection_labels(_task(ft), "user-1")

    assert ft.document_id == "doc-2"
    assert _stamped_document_ids(fake) == ["doc-2"]
    assert ft.collection_labels_applied


@pytest.mark.asyncio
async def test_queued_connector_id_never_falls_back_to_a_same_name_document(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _same_name_documents(
        fake,
        [
            {
                "document_id": "doc-1",
                "connector_file_id": "folder-a/report.pdf",
                "filename": "report.pdf",
            }
        ],
    )
    _install(monkeypatch, fake)
    ft = FileTask(
        file_path="folder-b/report.pdf",
        filename="report.pdf",
        status=TaskStatus.SKIPPED,
        filter_ids=("f1",),
        connector_file_id="folder-b/report.pdf",
        connector_type="aws_s3",
    )

    await apply_collection_labels(_task(ft), "user-1")

    assert fake.update_by_query_calls == []
    assert ft.document_id is None
    assert not ft.collection_labels_applied
    assert "collection_warning" in ft.result


@pytest.mark.asyncio
async def test_completion_labels_only_the_selected_connector_when_bucket_keys_collide(
    monkeypatch,
):
    # aws_s3 and ibm_cos both store "docs::report.pdf". Hashing that key gives
    # both documents the same document_id, and a skipped file has no
    # ingest_run_id to tell the two generations apart.
    bucket_key = "docs::report.pdf"
    hashed = "hashed-docs-report"
    chunks = [
        {
            "document_id": hashed,
            "connector_file_id": bucket_key,
            "connector_type": "aws_s3",
            "owner": "user-1",
            "filename": "report.pdf",
            "labels": [],
        },
        {
            "document_id": hashed,
            "connector_file_id": bucket_key,
            "connector_type": "ibm_cos",
            "owner": "user-1",
            "filename": "report.pdf",
            "labels": [],
        },
    ]
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _shared_bucket_key_chunks(fake, chunks)
    _install(monkeypatch, fake)
    ft = FileTask(
        file_path=bucket_key,
        filename="report.pdf",
        status=TaskStatus.SKIPPED,
        filter_ids=("f1",),
        connector_file_id=bucket_key,
        connector_type="aws_s3",
    )

    await apply_collection_labels(_task(ft), "user-1")

    assert ft.document_id == hashed
    assert chunks[0]["labels"] == ["collection:f1"]
    assert chunks[1]["labels"] == []
    assert ft.collection_labels_applied
    query = fake.update_by_query_calls[0]["body"]["query"]
    assert {"term": {"connector_type": "aws_s3"}} in query["bool"]["filter"]


@pytest.mark.asyncio
async def test_recovery_labels_only_the_selected_connector_when_bucket_keys_collide(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    bucket_key = "docs::report.pdf"
    hashed = "hashed-docs-report"
    chunks = [
        {
            "document_id": hashed,
            "connector_file_id": bucket_key,
            "connector_type": "aws_s3",
            "owner": "user-1",
            "filename": "report.pdf",
            "labels": [],
        },
        {
            "document_id": hashed,
            "connector_file_id": bucket_key,
            "connector_type": "ibm_cos",
            "owner": "user-1",
            "filename": "report.pdf",
            "labels": [],
        },
    ]
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _shared_bucket_key_chunks(fake, chunks)
    _install(monkeypatch, fake)
    # A skipped duplicate has no ingest_run_id. After the worker is lost, recovery
    # writes by the stored document id, which both providers share.
    ft = _queued(
        bucket_key,
        filename="report.pdf",
        status=TaskStatus.SKIPPED,
        document_id=hashed,
        connector_file_id=bucket_key,
        connector_type="aws_s3",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.applied == 1
    assert chunks[0]["labels"] == ["collection:f1"]
    assert chunks[1]["labels"] == []
    query = fake.update_by_query_calls[0]["body"]["query"]
    assert {"term": {"connector_type": "aws_s3"}} in query["bool"]["filter"]


@pytest.mark.asyncio
async def test_filename_duplicate_the_caller_does_not_own_warns(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = FileTask(
        file_path="/tmp/x", filename="report.pdf", status=TaskStatus.SKIPPED, filter_ids=("f1",)
    )

    await apply_collection_labels(_task(ft), "user-1")

    assert fake.update_by_query_calls == []
    assert not ft.collection_labels_applied
    assert "collection_warning" in ft.result


@pytest.mark.asyncio
async def test_filter_lookup_error_warns_instead_of_counting_as_deleted(monkeypatch):
    fake = _FakeOpenSearch({"f2": {"query_data": _query_data()}})
    real_get = fake.get

    async def flaky_get(index, id):
        if id == "f1":
            raise ConnectionError("opensearch unavailable")
        return await real_get(index, id)

    fake.get = flaky_get
    _install(monkeypatch, fake)
    only_f1 = _file("a", TaskStatus.COMPLETED, document_id="doc-a", filter_ids=("f1",))
    both = _file("b", TaskStatus.COMPLETED, document_id="doc-b", filter_ids=("f1", "f2"))

    await apply_collection_labels(_task(only_f1, both), "user-1")

    for ft in (only_f1, both):
        assert not ft.collection_labels_applied
        assert "collection_warning" in ft.result
    # The filter that did load still gets its member.
    labels = [c["body"]["script"]["params"]["labels"] for c in fake.update_by_query_calls]
    assert labels == [["collection:f2"]]


@pytest.mark.asyncio
async def test_replacing_a_file_keeps_its_earlier_memberships(monkeypatch):
    from models.processors import TaskProcessor

    fake = _FakeOpenSearch({})
    fake.owned["report.pdf"] = {
        "document_id": "doc-old",
        "labels": ["collection:f1", "project:x"],
    }
    _install(monkeypatch, fake)
    monkeypatch.setattr("models.processors.clients", SimpleNamespace(opensearch=AsyncMock()))
    processor = TaskProcessor()
    processor.check_filename_exists = AsyncMock(return_value=True)

    async def delete(*args, **kwargs):
        # The old memberships were read before the chunks were deleted.
        assert fake.search_calls
        return 3

    processor.delete_document_by_filename = AsyncMock(side_effect=delete)
    ft = FileTask(file_path="/tmp/x", filename="report.pdf", filter_ids=("f2",))

    result = await processor.resolve_duplicate_filename(
        "report.pdf",
        AsyncMock(),
        replace=True,
        owner_user_id="user-1",
        allow_anonymous_delete=False,
        file_task=ft,
    )

    assert result == "replaced"
    assert ft.filter_ids == ("f2", "f1")


@pytest.mark.asyncio
async def test_unreadable_memberships_still_replace_and_warn_at_completion(monkeypatch):
    from models.processors import TaskProcessor

    fake = _FakeOpenSearch({})
    fake.search = AsyncMock(side_effect=ConnectionError("opensearch unavailable"))
    _install(monkeypatch, fake)
    monkeypatch.setattr("models.processors.clients", SimpleNamespace(opensearch=AsyncMock()))
    processor = TaskProcessor()
    processor.check_filename_exists = AsyncMock(return_value=True)
    processor.delete_document_by_filename = AsyncMock(return_value=3)
    ft = FileTask(file_path="/tmp/x", filename="report.pdf")

    result = await processor.resolve_duplicate_filename(
        "report.pdf",
        AsyncMock(),
        replace=True,
        owner_user_id="user-1",
        allow_anonymous_delete=False,
        file_task=ft,
    )

    assert result == "replaced"
    # The processor replaces the result when the file finishes ingesting.
    ft.status = TaskStatus.COMPLETED
    ft.result = {"status": "indexed"}

    await apply_collection_labels(_task(ft), "user-1")

    assert "collection_warning" in ft.result


@pytest.mark.asyncio
async def test_files_without_filter_ids_cost_nothing(monkeypatch):
    fake = _FakeOpenSearch({})
    _install(monkeypatch, fake)

    await apply_collection_labels(_task(_file("a", TaskStatus.COMPLETED, filter_ids=())), "user-1")

    assert fake.update_by_query_calls == []


def test_id_lookup_can_be_limited_to_one_connector_type():
    query = _ids_query(["docs::report.pdf"], "user-1", connector_type="aws_s3")
    assert {"term": {"connector_type": "aws_s3"}} in query["bool"]["filter"]
    filenames = _documents_query(["docs::report.pdf"], ["report.pdf"], "user-1", "aws_s3")
    should = filenames["bool"]["filter"][0]["bool"]["should"]
    assert {"terms": {"filename": ["report.pdf"]}} in should
    id_clause = next(clause for clause in should if "terms" not in clause)
    assert {"term": {"connector_type": "aws_s3"}} in id_clause["bool"]["filter"]
    write = build_own_document_chunks_query("hashed-bucket-key", "user-1", connector_type="aws_s3")
    assert {"term": {"connector_type": "aws_s3"}} in write["bool"]["filter"]


def test_label_query_can_be_limited_to_the_indexed_generation():
    query = build_own_document_chunks_query("doc-a", "user-1", ingest_run_id="doc-a-run")
    assert {"term": {"ingest_run_id": "doc-a-run"}} in query["bool"]["filter"]


@pytest.mark.asyncio
async def test_completion_labels_only_the_generation_the_task_wrote(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    file_task = _file("a", TaskStatus.COMPLETED, document_id="doc-a")
    file_task.ingest_run_id = "doc-a-run"

    await apply_collection_labels(_task(file_task), "user-1")

    query = fake.update_by_query_calls[0]["body"]["query"]
    assert {"term": {"ingest_run_id": "doc-a-run"}} in query["bool"]["filter"]


def test_anonymous_user_also_owns_ownerless_chunks():
    query = build_own_document_chunks_query("doc-a", "anonymous")
    should = query["bool"]["filter"][0]["bool"]["should"]
    assert {"terms": {"document_id": ["doc-a"]}} in should
    assert {"terms": {"connector_file_id": ["doc-a"]}} in should
    owner_clause = query["bool"]["filter"][1]
    assert {"term": {"owner": "anonymous"}} in owner_clause["bool"]["should"]
    assert {"bool": {"must_not": {"exists": {"field": "owner"}}}} in owner_clause["bool"]["should"]


@pytest.mark.asyncio
async def test_wildcard_label_is_replaced_by_the_collection_label(monkeypatch):
    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data({"data_sources": ["*"], "labels": ["*"]})}}
    )
    _install(monkeypatch, fake)

    await apply_collection_labels(_task(_file("a", TaskStatus.COMPLETED)), "user-1")

    saved = json.loads(fake.filters["f1"]["query_data"])
    assert saved["filters"]["labels"] == ["collection:f1"]
    assert _strip_wildcards(saved["filters"])["labels"] == ["collection:f1"]


@pytest.mark.asyncio
async def test_wildcard_next_to_another_label_is_left_alone(monkeypatch):
    # Dropping "*" would leave ["team:a", "collection:f1"], which matches
    # everything labeled team:a, not only members.
    original = _query_data({"data_sources": ["*"], "labels": ["*", "team:a"]})
    fake = _FakeOpenSearch({"f1": {"query_data": original}})
    _install(monkeypatch, fake)
    ft = _file("a", TaskStatus.COMPLETED)

    await apply_collection_labels(_task(ft), "user-1")

    assert fake.filters["f1"]["query_data"] == original
    assert "collection_warning" in ft.result


@pytest.mark.asyncio
async def test_condition_write_keeps_an_edit_made_since_the_read(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"name": "old", "query_data": _query_data()}})
    _install(monkeypatch, fake)
    renamed = json.dumps({"filters": {"data_sources": ["*"]}, "limit": 25})
    fake.before_write = lambda: fake.edit("f1", name="new", query_data=renamed)

    await apply_collection_labels(_task(_file("a", TaskStatus.COMPLETED)), "user-1")

    saved = json.loads(fake.filters["f1"]["query_data"])
    assert fake.filters["f1"]["name"] == "new"
    assert saved["limit"] == 25
    assert saved["filters"]["labels"] == ["collection:f1"]


@pytest.mark.asyncio
async def test_version_conflicted_chunks_are_retried(monkeypatch):
    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}},
        ubq_responses=[{"total": 3, "updated": 2, "version_conflicts": 1, "failures": []}],
    )
    _install(monkeypatch, fake)
    ft = _file("a", TaskStatus.COMPLETED, document_id="doc-a")

    await apply_collection_labels(_task(ft), "user-1")

    assert len(fake.update_by_query_calls) == 2
    assert ft.collection_labels_applied
    assert [fid for fid, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
async def test_persistent_conflicts_leave_file_unlabeled_and_filter_unchanged(monkeypatch):
    conflicted = {"total": 1, "updated": 0, "version_conflicts": 1, "failures": []}
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}}, ubq_responses=[conflicted] * 3)
    _install(monkeypatch, fake)
    ft = _file("a", TaskStatus.COMPLETED, document_id="doc-a")

    await apply_collection_labels(_task(ft), "user-1")

    assert len(fake.update_by_query_calls) == 3
    assert not ft.collection_labels_applied
    assert "collection_warning" in ft.result
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_failed_condition_write_leaves_file_retryable_until_it_succeeds(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"name": "old", "query_data": _query_data()}})
    _install(monkeypatch, fake)
    working_update = fake.update
    fake.update = AsyncMock(side_effect=RuntimeError("boom"))
    ft = _file("a", TaskStatus.COMPLETED, document_id="doc-a")
    task = _task(ft)

    await apply_collection_labels(task, "user-1")

    assert ft.status == TaskStatus.COMPLETED
    assert not ft.collection_labels_applied
    assert "collection_warning" in ft.result
    assert fake.filter_updates == []

    # The retry reloads the filter and merges into whatever is there now.
    fake.update = working_update
    renamed = json.dumps({"filters": {"data_sources": ["*"]}, "limit": 25})
    fake.edit("f1", name="new", query_data=renamed)

    await apply_collection_labels(task, "user-1")

    assert ft.collection_labels_applied
    assert "collection_warning" not in ft.result
    saved = json.loads(fake.filters["f1"]["query_data"])
    assert fake.filters["f1"]["name"] == "new"
    assert saved["limit"] == 25
    assert saved["filters"]["labels"] == ["collection:f1"]


@pytest.mark.asyncio
async def test_filter_scoped_while_the_task_ran_gets_no_condition(monkeypatch):
    # Edited after the request was accepted: merging the collection label next
    # to "important" would widen the filter to everything labeled "important".
    scoped = json.dumps({"filters": {"labels": ["important"]}})
    fake = _FakeOpenSearch({"f1": {"query_data": scoped}})
    _install(monkeypatch, fake)
    ft = _file("a", TaskStatus.COMPLETED, document_id="doc-a")

    await apply_collection_labels(_task(ft), "user-1")

    assert fake.filter_updates == []
    assert not ft.collection_labels_applied
    assert "collection_warning" in ft.result


# --- task completion order ---------------------------------------------------


@pytest.mark.asyncio
async def test_task_reports_completed_only_after_labels_are_written(monkeypatch):
    from services.task_service import TaskService

    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=MagicMock()))
    monkeypatch.setattr(
        "config.settings.clients.opensearch.indices.refresh", AsyncMock(), raising=False
    )
    status_at_stamp: list[TaskStatus] = []

    async def fake_apply(upload_task, user_id):
        status_at_stamp.append(upload_task.status)
        assert user_id == "user1"

    monkeypatch.setattr(collection_membership, "apply_collection_labels", fake_apply)

    class _Processor:
        async def process_item(self, upload_task, item, file_task):
            file_task.status = TaskStatus.COMPLETED
            file_task.document_id = "doc-a"
            upload_task.successful_files += 1

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    task = UploadTask(
        task_id="t1",
        total_files=1,
        file_tasks={"/a": FileTask(file_path="/a", filename="a", filter_ids=("f1",))},
        processor=_Processor(),
    )
    service.task_store.setdefault("user1", {})["t1"] = task

    await service.background_custom_processor("user1", "t1", ["/a"])

    assert status_at_stamp == [TaskStatus.RUNNING]
    assert task.status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_create_custom_task_carries_filter_ids_onto_each_file(monkeypatch):
    from services.task_service import TaskService

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    monkeypatch.setattr(service, "background_custom_processor", AsyncMock())

    task_id = await service.create_custom_task(
        "user1", ["/a", "/b"], processor=Mock(), filter_ids=["f1", "f2"]
    )

    task = service.task_store["user1"][task_id]
    assert {ft.filter_ids for ft in task.file_tasks.values()} == {("f1", "f2")}


@pytest.mark.asyncio
async def test_task_appended_to_while_labeling_stays_running(monkeypatch):
    from services.task_service import TaskService

    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=MagicMock()))
    monkeypatch.setattr(
        "config.settings.clients.opensearch.indices.refresh", AsyncMock(), raising=False
    )

    async def append_a_batch(upload_task, user_id):
        # Another upload joins this task (existing_task_id) mid-finalize.
        upload_task.file_tasks["/b"] = FileTask(file_path="/b", filename="b")
        upload_task.total_files += 1

    monkeypatch.setattr(collection_membership, "apply_collection_labels", append_a_batch)

    class _Processor:
        async def process_item(self, upload_task, item, file_task):
            file_task.status = TaskStatus.COMPLETED
            upload_task.successful_files += 1

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    task = UploadTask(
        task_id="t1",
        total_files=1,
        file_tasks={"/a": FileTask(file_path="/a", filename="a")},
        processor=_Processor(),
    )
    service.task_store.setdefault("user1", {})["t1"] = task

    await service.background_custom_processor("user1", "t1", ["/a"])

    assert task.status == TaskStatus.RUNNING


@pytest.mark.asyncio
async def test_task_stays_running_while_an_appended_batch_is_still_labeling(monkeypatch):
    import asyncio

    from services.task_service import TaskService

    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=MagicMock()))
    monkeypatch.setattr(
        "config.settings.clients.opensearch.indices.refresh", AsyncMock(), raising=False
    )
    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    b_labeling = asyncio.Event()
    release_b = asyncio.Event()
    batch_b: list[asyncio.Task] = []

    async def fake_apply(upload_task, user_id):
        if "/b" not in upload_task.file_tasks:
            # Batch A's finalizer: a second upload joins the task, runs, and
            # is partway through labeling when A finishes.
            upload_task.file_tasks["/b"] = FileTask(file_path="/b", filename="b")
            upload_task.total_files += 1
            batch_b.append(
                asyncio.create_task(service.background_custom_processor("user1", "t1", ["/b"]))
            )
            await b_labeling.wait()
            return
        b_labeling.set()
        await release_b.wait()

    monkeypatch.setattr(collection_membership, "apply_collection_labels", fake_apply)

    class _Processor:
        async def process_item(self, upload_task, item, file_task):
            file_task.status = TaskStatus.COMPLETED
            upload_task.successful_files += 1

    task = UploadTask(
        task_id="t1",
        total_files=1,
        file_tasks={"/a": FileTask(file_path="/a", filename="a")},
        processor=_Processor(),
    )
    service.task_store.setdefault("user1", {})["t1"] = task

    await service.background_custom_processor("user1", "t1", ["/a"])

    assert task.processed_files == task.total_files == 2
    assert task.status == TaskStatus.RUNNING

    release_b.set()
    await batch_b[0]

    assert task.status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_cancelled_batch_does_not_hold_the_task_open_for_a_retry(monkeypatch):
    import asyncio

    from services.task_service import TaskService

    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=MagicMock()))
    monkeypatch.setattr(
        "config.settings.clients.opensearch.indices.refresh", AsyncMock(), raising=False
    )
    started = asyncio.Event()

    class _HangingProcessor:
        async def process_item(self, upload_task, item, file_task):
            started.set()
            await asyncio.Event().wait()

    class _Processor:
        async def process_item(self, upload_task, item, file_task):
            file_task.status = TaskStatus.COMPLETED
            upload_task.successful_files += 1

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    task = UploadTask(
        task_id="t1",
        total_files=1,
        file_tasks={"/a": FileTask(file_path="/a", filename="a")},
        processor=_HangingProcessor(),
    )
    service.task_store.setdefault("user1", {})["t1"] = task

    batch = asyncio.create_task(service.background_custom_processor("user1", "t1", ["/a"]))
    await started.wait()
    batch.cancel()
    with pytest.raises(asyncio.CancelledError):
        await batch

    assert task.active_batches == 0

    # A retry runs the file again on the same task.
    task.file_tasks["/a"] = FileTask(file_path="/a", filename="a")
    task.processed_files = 0
    await service.background_custom_processor("user1", "t1", ["/a"], processor=_Processor())

    assert task.status == TaskStatus.COMPLETED


# --- scoped search -----------------------------------------------------------


def test_saved_filter_keeps_its_labels_condition_through_normalization():
    normalized = json.loads(
        normalize_query_data(
            {"filters": {"data_sources": ["*"], "labels": [collection_label("f1")]}}
        )
    )
    assert normalized["filters"]["labels"] == ["collection:f1"]


def test_filter_resolution_scopes_to_members():
    resolved = _strip_wildcards(
        {
            "data_sources": ["*"],
            "document_types": ["application/pdf"],
            "labels": ["collection:f1"],
        }
    )
    assert resolved == {"document_types": ["application/pdf"], "labels": ["collection:f1"]}


def test_search_and_chat_clauses_match_on_the_labels_field():
    filters = {"labels": ["collection:f1"]}
    assert {"term": {"labels": "collection:f1"}} in _build_search_filter_clauses(filters)
    assert {"term": {"labels": "collection:f1"}} in build_filter_clauses(filters)


# --- editing a collection filter keeps its membership ------------------------


def _update_service(existing_filters: dict):
    service = MagicMock()
    service.get_knowledge_filter = AsyncMock(
        return_value={
            "success": True,
            "filter": {
                "id": "f1",
                "name": "Legal",
                "description": "",
                "query_data": json.dumps({"query": "", "filters": existing_filters}),
                "owner": "user-1",
                "created_at": "2026-11-01T00:00:00+00:00",
            },
        }
    )
    service.delete_knowledge_filter = AsyncMock(return_value={"success": True})
    service.create_knowledge_filter = AsyncMock(return_value={"success": True})
    service.update_knowledge_filter = AsyncMock(
        side_effect=lambda fid, updates, **_: {"success": True, "filter": updates}
    )
    return service


async def _update(service, query_data):
    from api.knowledge_filter import UpdateFilterBody, update_knowledge_filter

    response = await update_knowledge_filter(
        "f1",
        UpdateFilterBody(name="Legal docs", queryData=query_data),
        knowledge_filter_service=service,
        session_manager=MagicMock(),
        user=USER,
    )
    assert response.status_code == 200
    # Edits must update in place, never delete + recreate.
    service.delete_knowledge_filter.assert_not_awaited()
    service.create_knowledge_filter.assert_not_awaited()
    saved = service.update_knowledge_filter.await_args.args[1]
    return json.loads(saved["query_data"])["filters"]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_string", [False, True])
async def test_update_without_labels_keeps_the_saved_membership(as_string):
    """The filter panel only knows four dimensions; saving it must not erase labels."""
    service = _update_service({"data_sources": ["*"], "labels": ["collection:f1"]})
    query_data = {
        "query": "",
        "filters": {"data_sources": ["*"], "owners": ["alice"]},
        "color": "red",
    }

    filters = await _update(service, json.dumps(query_data) if as_string else query_data)

    assert filters["labels"] == ["collection:f1"]
    assert filters["owners"] == ["alice"]


@pytest.mark.asyncio
async def test_update_with_explicit_labels_replaces_the_saved_ones():
    service = _update_service({"labels": ["collection:f1"]})

    filters = await _update(service, {"filters": {"labels": []}})

    assert "labels" not in filters


@pytest.mark.asyncio
async def test_update_without_query_data_keeps_the_saved_membership():
    service = _update_service({"labels": ["collection:f1"]})

    filters = await _update(service, None)

    assert filters["labels"] == ["collection:f1"]


@pytest.mark.asyncio
async def test_failed_update_does_not_delete_the_filter():
    service = _update_service({"data_sources": ["*"]})
    service.update_knowledge_filter = AsyncMock(return_value={"success": False, "error": "boom"})
    from api.knowledge_filter import UpdateFilterBody, update_knowledge_filter

    response = await update_knowledge_filter(
        "f1",
        UpdateFilterBody(name="Renamed"),
        knowledge_filter_service=service,
        session_manager=MagicMock(),
        user=USER,
    )

    assert response.status_code != 200
    service.delete_knowledge_filter.assert_not_awaited()


def test_normalization_keeps_document_and_web_source_id_scopes():
    from api.knowledge_filter import normalize_query_data

    data = {"filters": {"document_ids": ["d1"], "web_source_ids": ["w1"]}}

    filters = json.loads(normalize_query_data(data))["filters"]

    assert filters["document_ids"] == ["d1"]
    assert filters["web_source_ids"] == ["w1"]


@pytest.mark.asyncio
async def test_update_without_id_scopes_keeps_the_saved_ones():
    service = _update_service({"document_ids": ["d1"], "web_source_ids": ["w1"]})

    filters = await _update(service, {"filters": {"owners": ["alice"]}})

    assert filters["document_ids"] == ["d1"]
    assert filters["web_source_ids"] == ["w1"]
    assert filters["owners"] == ["alice"]


@pytest.mark.asyncio
async def test_update_with_explicit_empty_id_scopes_clears_them():
    service = _update_service({"document_ids": ["d1"]})

    filters = await _update(service, {"filters": {"document_ids": []}})

    assert "document_ids" not in filters


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["internal", "v1"])
async def test_update_response_keeps_the_top_level_id(route):
    service = _update_service({"data_sources": ["*"]})
    from api.knowledge_filter import UpdateFilterBody

    body = UpdateFilterBody(name="Renamed")
    if route == "internal":
        from api.knowledge_filter import update_knowledge_filter as handler
    else:
        from api.v1.knowledge_filters import update_endpoint as handler

    response = await handler(
        "f1", body, knowledge_filter_service=service, session_manager=MagicMock(), user=USER
    )

    assert response.status_code == 200
    assert json.loads(response.body)["id"] == "f1"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["internal", "v1"])
async def test_update_keeps_the_id_when_only_the_readback_failed(route, monkeypatch):
    from services.knowledge_filter_service import KnowledgeFilterService

    service = KnowledgeFilterService(MagicMock())
    existing = {"id": "f1", "name": "Legal", "description": "", "query_data": "{}", "owner": "u"}
    reads = [{"success": True, "filter": existing}, {"success": True, "filter": existing}]
    reads.append({"success": False, "error": "boom"})

    async def fake_get(*_a, **_k):
        return reads.pop(0)

    client = MagicMock()
    client.update = AsyncMock(return_value={"result": "updated"})
    client.indices.refresh = AsyncMock()
    monkeypatch.setattr(service, "get_knowledge_filter", fake_get)
    monkeypatch.setattr(service, "_write_client", lambda *_a, **_k: client)

    from api.knowledge_filter import UpdateFilterBody

    if route == "internal":
        from api.knowledge_filter import update_knowledge_filter as handler
    else:
        from api.v1.knowledge_filters import update_endpoint as handler

    response = await handler(
        "f1",
        UpdateFilterBody(name="Renamed"),
        knowledge_filter_service=service,
        session_manager=MagicMock(),
        user=USER,
    )

    payload = json.loads(response.body)
    assert response.status_code == 200
    assert payload["id"] == "f1"
    assert payload["filter"]["name"] == "Renamed"


@pytest.mark.asyncio
async def test_update_write_errors_keep_their_status_and_have_no_id():
    service = _update_service({"data_sources": ["*"]})
    service.update_knowledge_filter = AsyncMock(
        return_value={"success": False, "error": "Failed to update knowledge filter"}
    )
    from api.knowledge_filter import UpdateFilterBody, update_knowledge_filter

    response = await update_knowledge_filter(
        "f1",
        UpdateFilterBody(name="Renamed"),
        knowledge_filter_service=service,
        session_manager=MagicMock(),
        user=USER,
    )

    assert response.status_code == 500
    assert "id" not in json.loads(response.body)


@pytest.mark.asyncio
async def test_label_indexed_documents_stamps_existing_connector_files(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, {"file-1"})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"],
        "user-1",
        documents=[{"name": "Report.pdf", "id": "file-1"}],
    )

    assert result["updated"] == ["file-1"]
    assert result["not_found"] == []
    query = fake.update_by_query_calls[0]["body"]
    assert query["script"]["params"]["labels"] == ["collection:f1"]
    should = query["query"]["bool"]["filter"][0]["bool"]["should"]
    assert {"terms": {"connector_file_id": ["file-1"]}} in should
    assert not any("filename" in clause.get("terms", {}) for clause in should)
    saved = json.loads(fake.filters["f1"]["query_data"])
    assert saved["filters"]["labels"] == ["collection:f1"]


def _owned_lookup(fake, owned=(), owned_names=(), errors=()):
    """Answer id and filename lookups with the values that were asked for.

    ``errors`` is consumed one search at a time. ``None`` lets that search
    succeed, so a later lookup can be the one that fails.
    """
    owned = set(owned)
    owned_names = set(owned_names)
    errors = list(errors)
    fake.lookup_bodies = []

    async def search(index, body):
        fake.lookup_bodies.append(body)
        if errors:
            error = errors.pop(0)
            if error is not None:
                raise error
        aggs = body.get("aggs") or {}
        if "filenames" in aggs:
            asked = aggs["filenames"]["terms"]["include"]
            keys = [name for name in asked if name in owned_names]
            return {"aggregations": {"filenames": {"buckets": [{"key": key} for key in keys]}}}
        asked = aggs["connector_ids"]["terms"]["include"]
        keys = [file_id for file_id in asked if file_id in owned]
        return {
            "aggregations": {
                "connector_ids": {"buckets": [{"key": key} for key in keys]},
                "document_ids": {"buckets": [{"key": "doc-hash"}]},
            }
        }

    fake.search = search


def _ubq_ids(call):
    should = call["body"]["query"]["bool"]["filter"][0]["bool"]["should"]
    return should[0]["terms"]["connector_file_id"]


@pytest.mark.asyncio
async def test_label_indexed_documents_reports_a_miss_without_hiding_a_hit(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, {"file-1"})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=["file-1", "missing"]
    )

    assert result["updated"] == ["file-1"]
    assert result["not_found"] == ["missing"]
    assert result["failed"] == []
    assert [_ubq_ids(call) for call in fake.update_by_query_calls] == [["file-1"]]
    assert [filter_id for filter_id, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
async def test_label_indexed_documents_keeps_a_name_and_an_id_as_separate_documents(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, set(), owned_names={"Report.pdf"})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", filenames=["Report.pdf"], connector_file_ids=["missing"]
    )

    assert result["updated"] == ["Report.pdf"]
    assert result["not_found"] == ["missing"]
    assert len(fake.update_by_query_calls) == 1
    should = fake.update_by_query_calls[0]["body"]["query"]["bool"]["filter"][0]["bool"]["should"]
    assert not any("connector_file_id" in clause.get("terms", {}) for clause in should)


@pytest.mark.asyncio
async def test_label_indexed_documents_reports_nothing_matched(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, set())
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=["missing"]
    )

    assert result == {"updated": [], "unchanged": [], "not_found": ["missing"], "failed": []}
    assert fake.update_by_query_calls == []
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_label_indexed_documents_fails_only_the_target_that_disappeared(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    owned = {"file-1", "file-2"}

    async def search(index, body):
        asked = body["aggs"]["connector_ids"]["terms"]["include"]
        # The confirmation runs after the write. file-1 is gone by then.
        live = owned if not fake.update_by_query_calls else {"file-2"}
        keys = [file_id for file_id in asked if file_id in live]
        return {
            "aggregations": {
                "connector_ids": {"buckets": [{"key": key} for key in keys]},
                "document_ids": {"buckets": []},
            }
        }

    fake.search = search
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=["file-1", "file-2"]
    )

    assert result["updated"] == ["file-2"]
    assert result["failed"] == ["file-1"]
    assert result["not_found"] == []


@pytest.mark.asyncio
async def test_label_indexed_documents_keeps_a_shared_bucket_key_on_one_connector(
    monkeypatch,
):
    bucket_key = "docs::report.pdf"
    hashed = "hashed-docs-report"
    chunks = [
        {
            "document_id": hashed,
            "connector_file_id": bucket_key,
            "connector_type": "aws_s3",
            "owner": "user-1",
            "labels": [],
        },
        {
            "document_id": hashed,
            "connector_file_id": bucket_key,
            "connector_type": "ibm_cos",
            "owner": "user-1",
            "labels": [],
        },
    ]
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _shared_bucket_key_chunks(fake, chunks)
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"],
        "user-1",
        connector_file_ids=[bucket_key],
        connector_type="aws_s3",
    )

    assert result["updated"] == [bucket_key]
    assert result["failed"] == []
    assert chunks[0]["labels"] == ["collection:f1"]
    assert chunks[1]["labels"] == []
    query = fake.update_by_query_calls[0]["body"]["query"]
    assert {"term": {"connector_type": "aws_s3"}} in query["bool"]["filter"]


@pytest.mark.asyncio
async def test_connector_sync_does_not_label_a_filename_when_the_id_missed(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, set(), owned_names={"Report.pdf"})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"],
        "user-1",
        documents=[{"name": "Report.pdf", "id": "file-1"}],
        connector_type="aws_s3",
    )

    assert result["updated"] == []
    assert result["not_found"] == ["file-1"]
    assert fake.update_by_query_calls == []


@pytest.mark.asyncio
async def test_label_indexed_documents_calls_a_later_miss_a_failure(monkeypatch):
    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}, "f2": {"query_data": _query_data()}}
    )
    fake.ubq_responses = [
        {"total": 1, "updated": 1, "version_conflicts": 0, "failures": []},
        {"total": 0, "updated": 0, "version_conflicts": 0, "failures": []},
    ]
    _owned_lookup(fake, {"file-1"})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1", "f2"], "user-1", connector_file_ids=["file-1"]
    )

    assert result["updated"] == []
    assert result["not_found"] == []
    assert result["failed"] == ["file-1"]
    assert [filter_id for filter_id, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
async def test_label_indexed_documents_batches_connector_ids(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    ids = [f"id-{n}" for n in range(collection_membership._LABEL_ID_BATCH + 1)]
    _owned_lookup(fake, set(ids))
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=ids
    )

    assert sorted(result["updated"]) == sorted(ids)
    # One ownership lookup and one confirmation per batch.
    assert len(fake.lookup_bodies) == 4
    assert len(fake.update_by_query_calls) == 2
    assert [filter_id for filter_id, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
async def test_label_id_lookup_uses_the_same_owner_clause_as_the_write(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, {"file-1"})
    _install(monkeypatch, fake)

    await collection_membership.label_indexed_documents(
        ["f1"], "anonymous", connector_file_ids=["file-1"]
    )

    lookup_owner = fake.lookup_bodies[0]["query"]["bool"]["filter"][1]
    write_owner = fake.update_by_query_calls[0]["body"]["query"]["bool"]["filter"][1]
    assert lookup_owner == write_owner == collection_membership._owner_clause("anonymous")
    assert {"term": {"owner": "anonymous"}} in lookup_owner["bool"]["should"]


@pytest.mark.asyncio
async def test_label_id_lookup_retries_connector_ids_as_keyword(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(
        fake,
        {"file-1"},
        errors=[RuntimeError("Text fields are not optimised for operations")],
    )
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=["file-1"]
    )

    assert result["updated"] == ["file-1"]
    retry = fake.lookup_bodies[1]["aggs"]["connector_ids"]["terms"]["field"]
    assert retry == "connector_file_id.keyword"


@pytest.mark.asyncio
async def test_label_named_documents_match_the_filename_when_the_id_is_absent(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, set(), owned_names={"Report.pdf"})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", documents=[{"name": "Report.pdf", "id": "file-1"}]
    )

    assert result["updated"] == ["file-1"]
    assert result["not_found"] == []
    should = fake.update_by_query_calls[0]["body"]["query"]["bool"]["filter"][0]["bool"]["should"]
    assert {"terms": {"filename": ["Report.pdf"]}} in should
    assert not any(clause.get("terms", {}).get("connector_file_id") for clause in should)


@pytest.mark.asyncio
async def test_label_named_documents_are_written_in_batches(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    documents = [
        {"name": f"file-{n}.pdf", "id": f"id-{n}"}
        for n in range(collection_membership._LABEL_ID_BATCH + 1)
    ]
    _owned_lookup(fake, {document["id"] for document in documents})
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", documents=documents
    )

    assert sorted(result["updated"]) == sorted(document["id"] for document in documents)
    assert len(fake.update_by_query_calls) == 2
    assert [filter_id for filter_id, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
async def test_label_filename_lookup_failure_marks_the_batch_failed(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, set(), errors=[RuntimeError("cluster unavailable")])
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", filenames=["Report.pdf", "Other.pdf"]
    )

    assert result["failed"] == ["Report.pdf", "Other.pdf"]
    assert result["not_found"] == []
    assert fake.update_by_query_calls == []


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_label_lookup_shard_failure_is_not_reported_as_unowned(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})

    async def search(index, body):
        return {
            "_shards": {"total": 2, "successful": 1, "failed": 1},
            "aggregations": {"connector_ids": {"buckets": []}, "document_ids": {"buckets": []}},
        }

    fake.search = search
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=["file-1"]
    )

    assert result["failed"] == ["file-1"]
    assert result["not_found"] == []
    assert fake.update_by_query_calls == []


@pytest.mark.asyncio
async def test_label_id_lookup_failure_marks_the_batch_failed(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _owned_lookup(fake, set(), errors=[RuntimeError("cluster unavailable")])
    _install(monkeypatch, fake)

    result = await collection_membership.label_indexed_documents(
        ["f1"], "user-1", connector_file_ids=["file-1", "file-2"]
    )

    assert result["failed"] == ["file-1", "file-2"]
    assert result["not_found"] == []
    assert fake.update_by_query_calls == []
    assert fake.filter_updates == []


# --- durable intent: a lost worker does not lose the membership ---------------


async def _rows(factory, task_id=None):
    from db.repositories.membership_intent_repo import MembershipIntentRepo

    async with factory() as session:
        repo = MembershipIntentRepo(session)
        if task_id is not None:
            return {row.file_key: row for row in await repo.list_for_task(task_id)}
        return {row.file_key: row for row in await repo.list_pending(limit=100)}


def _queued(path, **fields):
    return FileTask(
        file_path=path,
        filename=fields.pop("filename", path),
        filter_ids=fields.pop("filter_ids", ("f1",)),
        task_id=fields.pop("task_id", "t1"),
        **fields,
    )


async def _replace(monkeypatch, file_task, delete):
    from models.processors import TaskProcessor

    monkeypatch.setattr("models.processors.clients", SimpleNamespace(opensearch=AsyncMock()))
    processor = TaskProcessor()
    processor.check_filename_exists = AsyncMock(return_value=True)
    processor.delete_document_by_filename = delete
    return await processor.resolve_duplicate_filename(
        file_task.filename,
        AsyncMock(),
        replace=True,
        owner_user_id="user-1",
        allow_anonymous_delete=False,
        file_task=file_task,
    )


async def _lose_worker_during_labeling(monkeypatch, fake, upload_task):
    """The process dies once indexing is done and labeling has begun."""
    import asyncio

    real = fake.update_by_query
    fake.update_by_query = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await apply_collection_labels(upload_task, "user-1")
    fake.update_by_query = real


@pytest.mark.asyncio
async def test_create_custom_task_saves_the_filter_intent_before_starting(
    monkeypatch, membership_db
):
    from services.task_service import TaskService

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    monkeypatch.setattr(service, "background_custom_processor", AsyncMock())

    task_id = await service.create_custom_task(
        "user-1", ["/a", "/b"], processor=Mock(), filter_ids=["f1", "f2"]
    )

    rows = await _rows(membership_db, task_id)
    assert set(rows) == {"/a", "/b"}
    for row in rows.values():
        assert (row.user_id, row.state) == ("user-1", "pending")
        assert json.loads(row.filter_ids) == ["f1", "f2"]
    task = service.task_store["user-1"][task_id]
    assert {ft.membership_intent_id for ft in task.file_tasks.values()} == {
        row.id for row in rows.values()
    }


@pytest.mark.asyncio
async def test_connector_task_saves_each_file_under_its_source_id(monkeypatch, membership_db):
    from models.processors import ConnectorFileProcessor
    from services.task_service import TaskService

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    monkeypatch.setattr(service, "background_custom_processor", AsyncMock())
    processor = Mock(spec=ConnectorFileProcessor)
    processor.connector_type = "aws_s3"

    task_id = await service.create_custom_task(
        "user-1", ["b::folder-b/report.pdf"], processor=processor, filter_ids=["f1"]
    )

    row = (await _rows(membership_db, task_id))["b::folder-b/report.pdf"]
    assert (row.connector_file_id, row.connector_type) == ("b::folder-b/report.pdf", "aws_s3")


@pytest.mark.asyncio
async def test_unsaved_intent_fails_the_request_and_starts_nothing(monkeypatch):
    from services import membership_ledger
    from services.task_service import TaskService

    def broken():
        raise RuntimeError("database is down")

    monkeypatch.setattr(membership_ledger, "_session_factory", broken)
    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    background = AsyncMock()
    monkeypatch.setattr(service, "background_custom_processor", background)

    with pytest.raises(membership_ledger.MembershipIntentError):
        await service.create_custom_task("user-1", ["/a"], processor=Mock(), filter_ids=["f1"])

    background.assert_not_called()
    assert service.task_store == {}


@pytest.mark.asyncio
async def test_a_task_without_filters_writes_no_intent(monkeypatch, membership_db):
    from services.task_service import TaskService

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    monkeypatch.setattr(service, "background_custom_processor", AsyncMock())

    await service.create_custom_task("user-1", ["/a"], processor=Mock())

    assert await _rows(membership_db) == {}


@pytest.mark.asyncio
async def test_reconciler_finishes_membership_a_lost_worker_left_half_done(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a", ingest_run_id="run-1")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    # The file finished indexing and was checkpointed, then the worker died.
    await membership_ledger.checkpoint(ft, "user-1")
    await _lose_worker_during_labeling(monkeypatch, fake, _task(ft))
    assert (await _rows(membership_db, "t1"))["/a"].state == "pending"

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.applied == 1
    assert _stamped_document_ids(fake) == ["doc-a"]
    # Only the generation the lost task wrote.
    assert {"term": {"ingest_run_id": "run-1"}} in (
        fake.update_by_query_calls[0]["body"]["query"]["bool"]["filter"]
    )
    assert (await _rows(membership_db, "t1"))["/a"].state == "applied"
    assert [fid for fid, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
async def test_reconciler_leaves_tasks_a_live_process_still_owns(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    summary = await membership_ledger.reconcile_pending(live_task_ids={"t1"}, idle_for=timedelta(0))

    assert summary.examined == 0
    assert fake.update_by_query_calls == []
    assert (await _rows(membership_db, "t1"))["/a"].state == "pending"


@pytest.mark.asyncio
async def test_reconciler_ignores_rows_written_a_moment_ago(monkeypatch, membership_db):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    assert (await membership_ledger.reconcile_pending()).examined == 0


@pytest.mark.asyncio
async def test_task_service_reconcile_skips_its_own_running_tasks(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger
    from services.task_service import TaskService

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    live = _queued("/live", task_id="live", status=TaskStatus.COMPLETED, document_id="doc-l")
    lost = _queued("/lost", task_id="lost", status=TaskStatus.COMPLETED, document_id="doc-x")
    for ft in (live, lost):
        await membership_ledger.record_intents("user-1", ft.task_id, [ft])
        await membership_ledger.checkpoint(ft, "user-1")
    service.task_store["user-1"] = {
        "live": UploadTask(task_id="live", total_files=1, status=TaskStatus.RUNNING)
    }
    assert service.live_task_ids() == {"live"}

    summary = await membership_ledger.reconcile_pending(
        live_task_ids=service.live_task_ids(), idle_for=timedelta(0)
    )

    assert summary.applied == 1
    assert _stamped_document_ids(fake) == ["doc-x"]


@pytest.mark.asyncio
async def test_reconciler_finds_a_connector_file_by_source_id_not_filename(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _same_name_documents(
        fake,
        [
            {"document_id": "doc-1", "connector_file_id": "folder-a/r.pdf", "filename": "r.pdf"},
            {"document_id": "doc-2", "connector_file_id": "folder-b/r.pdf", "filename": "r.pdf"},
        ],
    )
    _install(monkeypatch, fake)
    # The worker died before the file's document id was ever checkpointed.
    ft = _queued(
        "folder-b/r.pdf",
        filename="r.pdf",
        connector_file_id="folder-b/r.pdf",
        connector_type="aws_s3",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.applied == 1
    assert _stamped_document_ids(fake) == ["doc-2"]


@pytest.mark.asyncio
async def test_reconciler_does_not_guess_a_document_for_an_upload_by_filename(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {"document_id": "someone-elses-doc", "labels": []}
    _install(monkeypatch, fake)
    ft = _queued("/tmp/x", filename="report.pdf")
    await membership_ledger.record_intents("user-1", "t1", [ft])

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.abandoned == 1
    assert fake.update_by_query_calls == []
    assert (await _rows(membership_db, "t1"))["/tmp/x"].state == "abandoned"


@pytest.mark.asyncio
async def test_reconciler_retries_a_failed_write_then_gives_up(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    monkeypatch.setenv("OPENRAG_MEMBERSHIP_MAX_ATTEMPTS", "2")
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.update_by_query = AsyncMock(side_effect=RuntimeError("boom"))
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    first = await membership_ledger.reconcile_pending(idle_for=timedelta(0))
    row = (await _rows(membership_db, "t1"))["/a"]
    assert (first.retry_later, row.state, row.attempt_count) == (1, "pending", 1)
    assert row.last_error

    second = await membership_ledger.reconcile_pending(idle_for=timedelta(0))
    assert second.abandoned == 1
    assert (await _rows(membership_db, "t1"))["/a"].state == "abandoned"


@pytest.mark.asyncio
async def test_reconciler_waits_while_opensearch_is_unavailable(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")
    monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=None))

    await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (row.state, row.attempt_count) == ("pending", 0)


@pytest.mark.asyncio
async def test_finalizer_records_each_files_outcome(monkeypatch, membership_db):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ok = _queued("/ok", status=TaskStatus.COMPLETED, document_id="doc-ok")
    failed = _queued("/failed", status=TaskStatus.FAILED, error="corrupt file")
    unlucky = _queued("/unlucky", status=TaskStatus.COMPLETED, document_id="doc-u")
    task = _task(ok, failed, unlucky)
    await membership_ledger.record_intents("user-1", "t1", [ok, failed, unlucky])
    fake.ubq_responses = [
        {"total": 1, "updated": 1, "version_conflicts": 0, "failures": []},
        {"total": 1, "updated": 0, "version_conflicts": 1, "failures": []},
    ] + [{"total": 1, "updated": 0, "version_conflicts": 1, "failures": []}] * 3

    await apply_collection_labels(task, "user-1")
    await membership_ledger.record_outcomes(task)

    rows = await _rows(membership_db, "t1")
    assert rows["/ok"].state == "applied"
    assert rows["/failed"].state == "abandoned"
    assert rows["/failed"].last_error == "corrupt file"
    assert (rows["/unlucky"].state, rows["/unlucky"].attempt_count) == ("pending", 1)
    assert rows["/unlucky"].last_error


@pytest.mark.asyncio
async def test_memberships_carried_over_by_a_replace_survive_a_lost_worker(
    monkeypatch, membership_db
):
    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}, "f2": {"query_data": _query_data()}}
    )
    fake.owned["report.pdf"] = {"document_id": "doc-old", "labels": ["collection:f2"]}
    _install(monkeypatch, fake)
    # Uploaded without filters; the replace is what finds the old memberships.
    ft = _queued("/tmp/x", filename="report.pdf", filter_ids=())

    await _replace(monkeypatch, ft, AsyncMock(return_value=1))

    assert ft.filter_ids == ("f2",)
    rows = await _rows(membership_db, "t1")
    assert json.loads(rows["/tmp/x"].filter_ids) == ["f2"]
    assert ft.membership_intent_id == rows["/tmp/x"].id


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [(), ("f1",)])
async def test_a_replace_deletes_nothing_when_the_generation_cannot_be_saved(
    monkeypatch, requested
):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {"document_id": "doc-old", "labels": ["collection:f1"]}
    _install(monkeypatch, fake)
    monkeypatch.setattr(
        membership_ledger, "_session_factory", Mock(side_effect=RuntimeError("database is down"))
    )
    delete = AsyncMock(return_value=1)
    ft = _queued("/tmp/x", filename="report.pdf", filter_ids=requested)

    with pytest.raises(membership_ledger.MembershipIntentError):
        await _replace(monkeypatch, ft, delete)

    delete.assert_not_called()


@pytest.mark.asyncio
async def test_the_generation_is_saved_before_the_old_chunks_are_deleted(
    monkeypatch, membership_db
):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {"document_id": "doc-old", "labels": ["collection:f1"]}
    _install(monkeypatch, fake)
    ft = _queued("/tmp/x", filename="report.pdf", filter_ids=())
    saved = []

    async def delete(*_args, **_kwargs):
        saved.append((await _rows(membership_db, "t1"))["/tmp/x"].ingest_run_id)
        return 1

    assert await _replace(monkeypatch, ft, delete) == "replaced"

    assert saved == [ft.reserved_run_id]
    assert ft.reserved_run_id


@pytest.mark.asyncio
async def test_a_reserved_generation_that_was_never_published_is_forgotten(
    monkeypatch, membership_db
):
    from services import membership_ledger

    ft = _queued("/tmp/x", filename="report.pdf")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.reserve_generation(ft, "user-1")
    # Unchanged content: the document already indexed is the one to label.
    ft.status = TaskStatus.COMPLETED
    ft.document_id = "doc-a"

    await membership_ledger.checkpoint(ft, "user-1")

    row = (await _rows(membership_db, "t1"))["/tmp/x"]
    assert (row.document_id, row.ingest_run_id) == ("doc-a", None)


@pytest.mark.asyncio
async def test_cancelling_a_file_abandons_its_intent(monkeypatch, membership_db):
    from services import membership_ledger
    from services.task_service import TaskService

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    ft = _queued("/a", status=TaskStatus.RUNNING)
    await membership_ledger.record_intents("user-1", "t1", [ft])
    service.task_store["user-1"] = {
        "t1": UploadTask(task_id="t1", total_files=1, file_tasks={"/a": ft})
    }

    assert await service.cancel_file("user-1", "t1", "/a")

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (row.state, row.last_error) == ("abandoned", "File cancelled by user")


@pytest.mark.asyncio
async def test_task_finalizer_checkpoints_the_document_then_records_the_outcome(
    monkeypatch, membership_db
):
    from services import membership_ledger
    from services.task_service import TaskService

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.indices = SimpleNamespace(refresh=AsyncMock())
    _install(monkeypatch, fake)

    class _Processor:
        async def process_item(self, upload_task, item, file_task):
            file_task.status = TaskStatus.COMPLETED
            file_task.document_id = "doc-a"
            file_task.ingest_run_id = "run-9"
            upload_task.successful_files += 1

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    ft = _queued("/a", filename="a")
    await membership_ledger.record_intents("user1", "t1", [ft])
    task = UploadTask(task_id="t1", total_files=1, file_tasks={"/a": ft}, processor=_Processor())
    service.task_store.setdefault("user1", {})["t1"] = task

    await service.background_custom_processor("user1", "t1", ["/a"])

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (row.document_id, row.ingest_run_id, row.state) == ("doc-a", "run-9", "applied")
    assert _stamped_document_ids(fake) == ["doc-a"]


@pytest.mark.asyncio
async def test_a_file_cut_short_is_abandoned_not_labeled_after_a_restart(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    # Shutdown cancelled the file mid-ingest; it already knows its document id.
    ft = _queued(
        "/a",
        status=TaskStatus.FAILED,
        error="File processing task cancelled.",
        document_id="doc-partial",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.examined == 0
    assert fake.update_by_query_calls == []
    assert (await _rows(membership_db, "t1"))["/a"].state == "abandoned"


@pytest.mark.asyncio
async def test_reconciler_does_not_label_a_generation_that_did_not_finish(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["partial.pdf"] = {"document_id": "doc-partial", "labels": []}
    _install(monkeypatch, fake)
    # The processor saved the document id, wrote some chunks, then the worker died.
    ft = _queued(
        "/a",
        filename="partial.pdf",
        status=TaskStatus.RUNNING,
        document_id="doc-partial",
        ingest_run_id="run-1",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")
    row = (await _rows(membership_db, "t1"))["/a"]
    assert (row.document_id, row.ingest_complete, row.state) == ("doc-partial", False, "pending")

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.applied == 0
    assert summary.retry_later == 1
    assert fake.update_by_query_calls == []
    assert fake.owned["partial.pdf"]["labels"] == []
    assert (await _rows(membership_db, "t1"))["/a"].state == "pending"


@pytest.mark.asyncio
async def test_recovery_updates_the_retained_task_status(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger
    from services.task_service import TaskService

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    ft.result = {"collection_warning": "The document could not be added to its filters."}
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")
    await _lose_worker_during_labeling(monkeypatch, fake, _task(ft))
    upload_task = UploadTask(
        task_id="t1",
        total_files=1,
        processed_files=1,
        successful_files=1,
        file_tasks={"/a": ft},
        status=TaskStatus.COMPLETED,
    )
    service.task_store["user-1"] = {"t1": upload_task}
    assert service.get_task_status("user-1", "t1")["filters_applied"] is False
    async with membership_db() as session:
        row = (await _rows(membership_db, "t1"))["/a"]
        stored = await session.get(type(row), row.id)
        stored.updated_at = stored.updated_at - timedelta(minutes=2)
        session.add(stored)
        await session.commit()

    summary = await service.reconcile_membership()

    assert summary.applied == 1
    status = service.get_task_status("user-1", "t1")
    status2 = service.get_task_status2("user-1", "t1")
    assert status["filters_applied"] is True
    assert status2["filters_applied"] is True
    assert "collection_warning" not in (status["files"]["/a"]["result"] or {})
    assert ft.collection_labels_applied


@pytest.mark.asyncio
async def test_retrying_a_failed_file_reopens_its_intent(monkeypatch, membership_db):
    from services import membership_ledger
    from services.task_service import TaskService

    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    monkeypatch.setattr(service, "background_custom_processor", AsyncMock())
    ft = _queued(
        "folder/a.pdf", status=TaskStatus.FAILED, error="Ingestion service connection was lost."
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")
    assert (await _rows(membership_db, "t1"))["folder/a.pdf"].state == "abandoned"
    upload_task = UploadTask(
        task_id="t1",
        total_files=1,
        processed_files=1,
        failed_files=1,
        file_tasks={"folder/a.pdf": ft},
        status=TaskStatus.COMPLETED,
        processor=Mock(),
    )
    service.task_store["user-1"] = {"t1": upload_task}

    result = await service.retry_failed_files("user-1", "t1", retryable_only=False)

    assert result["retried"] == 1
    assert (await _rows(membership_db, "t1"))["folder/a.pdf"].state == "pending"


@pytest.mark.asyncio
async def test_a_retry_whose_intent_cannot_be_saved_does_not_start(monkeypatch):
    from services import membership_ledger
    from services.task_service import TaskService

    monkeypatch.setattr(
        membership_ledger, "_session_factory", Mock(side_effect=RuntimeError("database is down"))
    )
    service = TaskService(document_service=Mock(), ingestion_timeout=2)
    background = AsyncMock()
    monkeypatch.setattr(service, "background_custom_processor", background)
    ft = _queued("a.pdf", status=TaskStatus.FAILED, membership_intent_id="row-1")
    upload_task = _task(ft)
    upload_task.status = TaskStatus.COMPLETED
    upload_task.processor = Mock()
    service.task_store["user-1"] = {"t1": upload_task}

    result = await service.retry_failed_files("user-1", "t1", retryable_only=False)

    assert result["error"] == "membership_not_saved"
    assert (upload_task.status, ft.status) == (TaskStatus.COMPLETED, TaskStatus.FAILED)
    background.assert_not_called()


@pytest.mark.asyncio
async def test_reconciling_does_not_use_up_task_sequence_numbers(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")
    before = UploadTask(task_id="x", total_files=0).sequence_number

    await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert UploadTask(task_id="y", total_files=0).sequence_number == before + 1


@pytest.mark.asyncio
async def test_a_file_deleted_at_the_source_is_closed_not_retried(monkeypatch, membership_db):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _install(monkeypatch, fake)
    ft = _queued(
        "b::gone.pdf",
        status=TaskStatus.COMPLETED,
        result={"status": "completed", "reason": "deleted_at_source"},
        connector_file_id="b::gone.pdf",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    task = _task(ft)

    await apply_collection_labels(task, "user-1")
    await membership_ledger.record_outcomes(task)

    assert (await _rows(membership_db, "t1"))["b::gone.pdf"].state == "abandoned"


@pytest.mark.asyncio
async def test_an_opensearch_outage_does_not_spend_the_retry_budget(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.update_by_query = AsyncMock(side_effect=RuntimeError("connection refused"))
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    # The index answers the opening check, then drops while the pass runs.
    answers = iter([True, False])
    fake.ping = AsyncMock(side_effect=lambda: next(answers))
    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (summary.retry_later, row.state, row.attempt_count) == (1, "pending", 0)


@pytest.mark.asyncio
async def test_reconciler_does_nothing_while_opensearch_does_not_answer(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.ping = AsyncMock(return_value=False)
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert summary.examined == 0
    assert fake.update_by_query_calls == []
    assert (await _rows(membership_db, "t1"))["/a"].attempt_count == 0


@pytest.mark.asyncio
async def test_removing_a_document_retires_the_add_still_owed_for_it(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}, "f2": {"query_data": _query_data()}}
    )
    _install(monkeypatch, fake)
    both = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a", filter_ids=("f1", "f2"))
    only = _queued("/b", status=TaskStatus.COMPLETED, document_id="doc-b")
    other = _queued("/c", status=TaskStatus.COMPLETED, document_id="doc-c")
    for ft in (both, only, other):
        await membership_ledger.record_intents("user-1", "t1", [ft])
        await membership_ledger.checkpoint(ft, "user-1")

    await update_filter_documents("f1", "remove", ["doc-a", "doc-b"], "user-1")
    fake.update_by_query_calls.clear()
    await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    rows = await _rows(membership_db, "t1")
    assert json.loads(rows["/a"].filter_ids) == ["f2"]
    assert rows["/b"].state == "abandoned"
    # Replay adds only what is still owed: f2 for doc-a, f1 for doc-c.
    replayed = sorted(
        (call["body"]["script"]["params"]["labels"][0], document_id)
        for call in fake.update_by_query_calls
        for document_id in [
            clause["terms"]["document_id"][0]
            for clause in call["body"]["query"]["bool"]["filter"][0]["bool"]["should"]
            if "document_id" in clause["terms"]
        ]
    )
    assert replayed == [("collection:f1", "doc-c"), ("collection:f2", "doc-a")]


@pytest.mark.asyncio
async def test_reopening_for_a_retry_forgets_the_failed_generation(membership_db):
    from services import membership_ledger

    ft = _queued(
        "b::a.pdf",
        status=TaskStatus.FAILED,
        error="boom",
        document_id="doc-old",
        ingest_run_id="run-old",
        connector_file_id="b::a.pdf",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    await membership_ledger.reopen([ft])

    row = (await _rows(membership_db, "t1"))["b::a.pdf"]
    assert (row.state, row.document_id, row.ingest_run_id) == ("pending", None, None)
    assert row.ingest_complete is False
    assert row.connector_file_id == "b::a.pdf"


@pytest.mark.asyncio
async def test_removal_only_retires_the_callers_pending_adds(monkeypatch, membership_db):
    from db.repositories.membership_intent_repo import MembershipIntentRepo
    from services import membership_ledger

    _install(monkeypatch, _FakeOpenSearch({}))
    mine = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    theirs = _queued("/a2", status=TaskStatus.COMPLETED, document_id="doc-a")
    done = _queued("/a3", status=TaskStatus.COMPLETED, document_id="doc-a")
    for user, task, ft in (
        ("user-1", "t1", mine),
        ("user-2", "t2", theirs),
        ("user-1", "t3", done),
    ):
        await membership_ledger.record_intents(user, task, [ft])
        await membership_ledger.checkpoint(ft, user)
    async with membership_db() as session:
        repo = MembershipIntentRepo(session)
        await repo.mark_applied((await repo.list_for_task("t3"))[0].id)
        await session.commit()

    await update_filter_documents("f1", "remove", ["doc-a"], "user-1")

    states = {
        task: (await _rows(membership_db, task))[path].state
        for task, path in (("t1", "/a"), ("t2", "/a2"), ("t3", "/a3"))
    }
    assert states == {"t1": "abandoned", "t2": "pending", "t3": "applied"}


@pytest.mark.asyncio
async def test_finished_rows_are_pruned_after_the_retention_period(membership_db):
    from datetime import timedelta

    from db.repositories.membership_intent_repo import MembershipIntentRepo
    from services import membership_ledger

    old = _queued("/old", status=TaskStatus.COMPLETED, document_id="doc-old")
    new = _queued("/new", status=TaskStatus.COMPLETED, document_id="doc-new")
    pending = _queued("/pending", status=TaskStatus.COMPLETED, document_id="doc-p")
    for ft in (old, new, pending):
        await membership_ledger.record_intents("user-1", "t1", [ft])
    async with membership_db() as session:
        repo = MembershipIntentRepo(session)
        rows = {r.file_key: r for r in await repo.list_for_task("t1")}
        await repo.mark_applied(rows["/old"].id)
        await repo.mark_applied(rows["/new"].id)
        await session.commit()
        # Age the first two rows, and the unfinished one, by a month.
        for key in ("/old", "/pending"):
            rows[key].updated_at -= timedelta(days=30)
            session.add(rows[key])
        await session.commit()
    async with membership_db() as session:
        removed = await MembershipIntentRepo(session).prune_finished(timedelta(days=7))
        await session.commit()

    assert removed == 1
    assert set(await _rows(membership_db, "t1")) == {"/new", "/pending"}


def _outage_errors():
    from opensearchpy import ConnectionError as OSConnectionError
    from opensearchpy import ConnectionTimeout, TransportError

    return [
        OSConnectionError("N/A", "refused", Exception("refused")),
        ConnectionTimeout("TIMEOUT", "timed out", Exception("timed out")),
        TransportError(503, "service_unavailable", {}),
        TransportError(429, "too_many_requests", {}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", _outage_errors(), ids=lambda e: type(e).__name__ + str(e.status_code)
)
async def test_a_failed_write_reports_an_outage_without_using_an_attempt(
    error, monkeypatch, membership_db
):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.update_by_query = AsyncMock(side_effect=error)
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    task = _task(ft)
    await membership_ledger.record_intents("user-1", "t1", [ft])

    await apply_collection_labels(task, "user-1")
    await membership_ledger.record_outcomes(task)

    row = (await _rows(membership_db, "t1"))["/a"]
    assert ft.collection_index_unavailable
    assert (row.state, row.attempt_count) == ("pending", 0)


@pytest.mark.asyncio
async def test_an_error_that_is_not_an_outage_still_counts(monkeypatch, membership_db):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.update_by_query = AsyncMock(side_effect=RuntimeError("script rejected"))
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    task = _task(ft)
    await membership_ledger.record_intents("user-1", "t1", [ft])

    await apply_collection_labels(task, "user-1")
    await membership_ledger.record_outcomes(task)

    row = (await _rows(membership_db, "t1"))["/a"]
    assert not ft.collection_index_unavailable
    assert (row.state, row.attempt_count) == ("pending", 1)


@pytest.mark.asyncio
async def test_the_reconciler_keeps_a_row_pending_when_one_call_hits_an_outage(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    # The index answers a ping, but the write is refused: not a verdict on the file.
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.update_by_query = AsyncMock(side_effect=_outage_errors()[2])
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (summary.retry_later, row.state, row.attempt_count) == (1, "pending", 0)


@pytest.mark.asyncio
async def test_a_filter_that_cannot_be_read_during_an_outage_does_not_use_an_attempt(
    monkeypatch, membership_db
):
    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.get = AsyncMock(side_effect=_outage_errors()[0])
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    task = _task(ft)
    await membership_ledger.record_intents("user-1", "t1", [ft])

    await apply_collection_labels(task, "user-1")
    await membership_ledger.record_outcomes(task)

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (row.state, row.attempt_count) == ("pending", 0)


class _LabelStore(_FakeOpenSearch):
    """Keeps each document's labels, so a test can see what a write left behind."""

    def __init__(self, filters, documents):
        super().__init__(filters)
        self.labels = {doc: set() for doc in documents}
        self.lock_held_during_adds: list[bool] = []

    @staticmethod
    def _document_ids(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("term", "terms") and "document_id" in value:
                    ids = value["document_id"]
                    yield from ids if isinstance(ids, list) else [ids]
                else:
                    yield from _LabelStore._document_ids(value)
        elif isinstance(node, list):
            for item in node:
                yield from _LabelStore._document_ids(item)

    async def update_by_query(self, index, body, **kwargs):
        self.update_by_query_calls.append({"index": index, "body": body, **kwargs})
        adding = "add(label)" in body["script"]["source"]
        if adding:
            self.lock_held_during_adds.append(
                collection_membership.membership_lock("user-1").locked()
            )
        labels = set(body["script"]["params"]["labels"])
        matched = [doc for doc in self._document_ids(body["query"]) if doc in self.labels]
        for doc in matched:
            self.labels[doc] = self.labels[doc] | labels if adding else self.labels[doc] - labels
        return {
            "total": len(matched),
            "updated": len(matched),
            "version_conflicts": 0,
            "failures": [],
        }


@pytest.mark.asyncio
async def test_a_removal_finished_while_recovery_was_paused_is_not_undone(
    monkeypatch, membership_db
):
    """Recovery read its pending rows, then a removal completed, then recovery resumed."""
    import asyncio
    from datetime import timedelta

    from db.repositories.membership_intent_repo import MembershipIntentRepo
    from services import membership_ledger

    fake = _LabelStore({"f1": {"query_data": _query_data()}}, ["doc-a", "doc-b"])
    _install(monkeypatch, fake)
    removed = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    unaffected = _queued("/b", status=TaskStatus.COMPLETED, document_id="doc-b")
    for ft in (removed, unaffected):
        await membership_ledger.record_intents("user-1", "t1", [ft])
        await membership_ledger.checkpoint(ft, "user-1")

    read_rows, resume = asyncio.Event(), asyncio.Event()
    list_pending = MembershipIntentRepo.list_pending

    async def paused_after_reading(self, **kwargs):
        rows = await list_pending(self, **kwargs)
        read_rows.set()
        await resume.wait()
        return rows

    monkeypatch.setattr(MembershipIntentRepo, "list_pending", paused_after_reading)
    recovery = asyncio.create_task(membership_ledger.reconcile_pending(idle_for=timedelta(0)))
    await read_rows.wait()

    result = await update_filter_documents("f1", "remove", ["doc-a"], "user-1")
    assert result["failed"] == []
    resume.set()
    summary = await recovery

    rows = await _rows(membership_db, "t1")
    assert fake.labels["doc-a"] == set()
    assert fake.labels["doc-b"] == {"collection:f1"}
    assert (rows["/a"].state, rows["/b"].state) == ("abandoned", "applied")
    assert summary.applied == 1
    # Every recovery write was made under the owner's lock, the one removals take.
    assert fake.lock_held_during_adds == [True]


@pytest.mark.asyncio
async def test_a_removal_waits_for_the_recovery_write_in_progress(monkeypatch, membership_db):
    """A removal that starts during a recovery write ends after it, so it wins."""
    import asyncio
    from datetime import timedelta

    from services import membership_ledger

    fake = _LabelStore({"f1": {"query_data": _query_data()}}, ["doc-a"])
    fake.owned["a.pdf"] = {"document_id": "doc-a", "labels": ["collection:f1"]}
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a")
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    writing, finish = asyncio.Event(), asyncio.Event()
    write = fake.update_by_query

    async def slow_write(index, body, **kwargs):
        if "add(label)" in body["script"]["source"]:
            writing.set()
            await finish.wait()
        return await write(index, body, **kwargs)

    fake.update_by_query = slow_write
    recovery = asyncio.create_task(membership_ledger.reconcile_pending(idle_for=timedelta(0)))
    await writing.wait()
    removal = asyncio.create_task(update_filter_documents("f1", "remove", ["doc-a"], "user-1"))
    await asyncio.sleep(0.05)
    assert not removal.done()
    finish.set()
    await recovery
    await removal

    assert fake.labels["doc-a"] == set()


def test_the_anonymous_aliases_share_one_membership_lock():
    lock = collection_membership.membership_lock(None)
    assert collection_membership.membership_lock("") is lock
    assert collection_membership.membership_lock("anonymous") is lock
    assert collection_membership.membership_lock("user-1") is not lock


@pytest.mark.asyncio
async def test_checkpoint_does_not_restore_a_filter_removed_after_the_task_started(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}, "f2": {"query_data": _query_data()}}
    )
    _install(monkeypatch, fake)
    ft = _queued("/a", status=TaskStatus.COMPLETED, document_id="doc-a", filter_ids=("f1", "f2"))
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    await update_filter_documents("f1", "remove", ["doc-a"], "user-1")
    # The in-memory task still lists the filter the removal just dropped.
    await membership_ledger.checkpoint(ft, "user-1")

    row = (await _rows(membership_db, "t1"))["/a"]
    assert json.loads(row.filter_ids) == ["f2"]
    fake.update_by_query_calls.clear()
    await membership_ledger.reconcile_pending(idle_for=timedelta(0))
    labels = [call["body"]["script"]["params"]["labels"][0] for call in fake.update_by_query_calls]
    assert labels == ["collection:f2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["hashed-report", "report.pdf"])
async def test_removal_retires_a_source_only_pending_add(monkeypatch, membership_db, identifier):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {
        "document_id": "hashed-report",
        "connector_file_id": "folder/report.pdf",
        "labels": [],
    }
    _install(monkeypatch, fake)
    ft = _queued(
        "folder/report.pdf",
        filename="report.pdf",
        connector_file_id="folder/report.pdf",
        connector_type="aws_s3",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])

    await update_filter_documents("f1", "remove", [identifier], "user-1")

    row = (await _rows(membership_db, "t1"))["folder/report.pdf"]
    assert row.state == "abandoned"
    fake.update_by_query_calls.clear()
    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))
    assert summary.applied == 0
    assert fake.update_by_query_calls == []


@pytest.mark.asyncio
async def test_removal_leaves_an_unrelated_pending_add(monkeypatch, membership_db):
    from datetime import timedelta

    from services import membership_ledger

    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {
        "document_id": "hashed-report",
        "connector_file_id": "folder/report.pdf",
        "labels": [],
    }
    fake.owned["other.pdf"] = {
        "document_id": "hashed-other",
        "connector_file_id": "folder/other.pdf",
        "labels": [],
    }
    _install(monkeypatch, fake)
    removed = _queued(
        "folder/report.pdf",
        filename="report.pdf",
        connector_file_id="folder/report.pdf",
    )
    kept = _queued(
        "folder/other.pdf",
        filename="other.pdf",
        status=TaskStatus.COMPLETED,
        document_id="hashed-other",
        connector_file_id="folder/other.pdf",
    )
    await membership_ledger.record_intents("user-1", "t1", [removed, kept])
    await membership_ledger.checkpoint(kept, "user-1")

    await update_filter_documents("f1", "remove", ["hashed-report"], "user-1")
    await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    rows = await _rows(membership_db, "t1")
    assert rows["folder/report.pdf"].state == "abandoned"
    assert rows["folder/other.pdf"].state == "applied"


async def _pending_add(membership_db, path, document_id, **fields):
    from services import membership_ledger

    ft = _queued(path, status=TaskStatus.COMPLETED, document_id=document_id, **fields)
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")
    return ft


@pytest.mark.asyncio
async def test_a_removal_that_cannot_look_up_the_document_changes_nothing(
    monkeypatch, membership_db
):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.search = AsyncMock(side_effect=RuntimeError("lookup failed"))
    _install(monkeypatch, fake)
    await _pending_add(membership_db, "/a", "doc-a")

    result = await update_filter_documents("f1", "remove", ["doc-a"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert fake.update_by_query_calls == []
    assert (await _rows(membership_db, "t1"))["/a"].state == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("write failed"), asyncio.CancelledError()])
async def test_a_removal_that_does_not_finish_leaves_the_add_owed(
    monkeypatch, membership_db, error
):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["a.pdf"] = {"document_id": "doc-a", "labels": ["collection:f1"]}
    _install(monkeypatch, fake)
    await _pending_add(membership_db, "/a", "doc-a")
    fake.update_by_query = AsyncMock(side_effect=error)

    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await update_filter_documents("f1", "remove", ["doc-a"], "user-1")
    else:
        result = await update_filter_documents("f1", "remove", ["doc-a"], "user-1")
        assert result["failed"] == ["doc-a"]

    row = (await _rows(membership_db, "t1"))["/a"]
    assert (row.state, json.loads(row.filter_ids)) == ("pending", ["f1"])


@pytest.mark.asyncio
async def test_removing_by_id_keeps_the_pending_add_of_a_same_named_document(
    monkeypatch, membership_db
):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    fake.owned["report.pdf"] = {
        "document_id": "doc-a",
        "connector_file_id": "a/report.pdf",
        "labels": [],
    }
    _install(monkeypatch, fake)
    await _pending_add(membership_db, "a/report.pdf", "doc-a", filename="report.pdf")
    await _pending_add(membership_db, "b/report.pdf", "doc-b", filename="report.pdf")

    await update_filter_documents("f1", "remove", ["doc-a"], "user-1")

    rows = await _rows(membership_db, "t1")
    assert rows["a/report.pdf"].state == "abandoned"
    assert rows["b/report.pdf"].state == "pending"


@pytest.mark.asyncio
async def test_removal_keeps_a_pending_add_of_another_connector_with_the_same_source_id(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    source_id = "shared::report.pdf"
    chunks = [
        {
            "document_id": hashed,
            "connector_file_id": source_id,
            "connector_type": connector_type,
            "owner": "user-1",
            "filename": "report.pdf",
            "labels": [],
        }
        for hashed, connector_type in (("hash-s3", "aws_s3"), ("hash-cos", "ibm_cos"))
    ]
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _shared_bucket_key_chunks(fake, chunks)
    _install(monkeypatch, fake)
    for connector_type in ("aws_s3", "ibm_cos"):
        ft = _queued(
            f"{connector_type}:{source_id}",
            filename="report.pdf",
            connector_file_id=source_id,
            connector_type=connector_type,
        )
        await membership_ledger.record_intents("user-1", "t1", [ft])

    await update_filter_documents("f1", "remove", ["hash-s3"], "user-1")

    rows = await _rows(membership_db, "t1")
    assert rows[f"aws_s3:{source_id}"].state == "abandoned"
    assert rows[f"ibm_cos:{source_id}"].state == "pending"
    summary = await membership_ledger.reconcile_pending(idle_for=timedelta(0))
    assert summary.applied == 1
    query = fake.update_by_query_calls[-1]["body"]["query"]
    assert {"term": {"connector_type": "ibm_cos"}} in query["bool"]["filter"]


@pytest.mark.asyncio
async def test_a_shared_document_id_leaves_both_connectors_pending_adds(monkeypatch, membership_db):
    from services import membership_ledger

    source_id = "shared::report.pdf"
    shared_hash = "same-hash"
    chunks = [
        {
            "document_id": shared_hash,
            "connector_file_id": source_id,
            "connector_type": connector_type,
            "owner": "user-1",
            "filename": "report.pdf",
            "labels": ["collection:f1"],
        }
        for connector_type in ("aws_s3", "ibm_cos")
    ]
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _shared_bucket_key_chunks(fake, chunks)
    _install(monkeypatch, fake)
    for connector_type in ("aws_s3", "ibm_cos"):
        ft = _queued(
            f"{connector_type}:{source_id}",
            filename="report.pdf",
            connector_file_id=source_id,
            connector_type=connector_type,
        )
        await membership_ledger.record_intents("user-1", "t1", [ft])

    result = await update_filter_documents("f1", "remove", [shared_hash], "user-1")

    assert result["failed"] == [shared_hash]
    assert fake.update_by_query_calls == []
    rows = await _rows(membership_db, "t1")
    assert rows[f"aws_s3:{source_id}"].state == "pending"
    assert rows[f"ibm_cos:{source_id}"].state == "pending"


@pytest.mark.asyncio
async def test_a_running_task_does_not_undo_a_removal(monkeypatch, membership_db):
    fake = _FakeOpenSearch(
        {"f1": {"query_data": _query_data()}, "f2": {"query_data": _query_data()}}
    )
    _install(monkeypatch, fake)
    ft = await _pending_add(membership_db, "/a", "doc-a", filter_ids=("f1", "f2"))
    await update_filter_documents("f1", "remove", ["doc-a"], "user-1")
    fake.update_by_query_calls.clear()

    await apply_collection_labels(_task(ft), "user-1")

    labels = [call["body"]["script"]["params"]["labels"] for call in fake.update_by_query_calls]
    assert labels == [["collection:f2"]]


@pytest.mark.asyncio
async def test_a_filter_deleted_during_the_task_is_not_reported_as_applied(monkeypatch):
    _install(monkeypatch, _FakeOpenSearch({"f1": {"query_data": _query_data()}}))
    task = _task(_file("/a", TaskStatus.COMPLETED, filter_ids=("f1", "deleted")))

    await apply_collection_labels(task, "user-1")

    assert task.file_tasks["/a"].collection_labels_applied
    assert collection_membership.task_filters_applied(task) is False


def _membership_index(chunks, fail=False):
    """Answers the ``_owned_ids`` aggregations over ``chunks`` (id -> labels)."""

    async def search(index, body):
        if fail:
            raise RuntimeError("search failed")
        wanted = body["aggs"]["connector_ids"]["terms"]["include"]
        lacking = [
            clause["bool"]["should"]
            for clause in body["query"]["bool"]["filter"]
            if "should" in clause.get("bool", {})
            and "must_not" in clause["bool"]["should"][0].get("bool", {})
        ]
        labels = [c["bool"]["must_not"]["term"]["labels"] for c in lacking[0]] if lacking else []
        keys = [
            file_id
            for file_id, has in chunks
            if file_id in wanted and (not labels or any(label not in has for label in labels))
        ]
        return {"aggregations": {"connector_ids": {"buckets": [{"key": key} for key in keys]}}}

    return search


@pytest.mark.asyncio
async def test_split_by_membership_repairs_the_condition_and_sorts_the_ids(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    both = ["collection:f1"]
    fake.search = _membership_index([("in", both), ("partly", both), ("partly", []), ("out", [])])
    _install(monkeypatch, fake)

    members, not_owned = await collection_membership.split_by_membership(
        ["in", "partly", "out", "elsewhere"], ["f1"], "user-1", "aws_s3"
    )

    assert (members, not_owned) == ({"in"}, {"elsewhere"})
    assert [filter_id for filter_id, _ in fake.filter_updates] == ["f1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("filters, fail", [({}, False), ({"f1": {}}, True)])
async def test_split_by_membership_leaves_doubtful_files_to_be_labeled(monkeypatch, filters, fail):
    fake = _FakeOpenSearch(filters)
    fake.search = _membership_index([("in", ["collection:f1"])], fail=fail)
    _install(monkeypatch, fake)

    assert await collection_membership.split_by_membership(["in"], ["f1"], "user-1") == (
        set(),
        set(),
    )


@pytest.mark.asyncio
async def test_split_by_membership_looks_ids_up_in_batches(monkeypatch):
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    ids = [f"k{n}" for n in range(1001)]
    fake.search = AsyncMock(
        side_effect=_membership_index([(file_id, ["collection:f1"]) for file_id in ids])
    )
    _install(monkeypatch, fake)

    members, _ = await collection_membership.split_by_membership(ids, ["f1"], "user-1")

    assert members == set(ids)
    assert fake.search.await_count == 6


@pytest.mark.asyncio
async def test_recovery_with_a_stored_generation_does_not_label_the_successor(
    monkeypatch, membership_db
):
    from datetime import timedelta

    from services import membership_ledger

    chunks = [
        {
            "document_id": "hashed-report",
            "connector_file_id": "folder/report.pdf",
            "connector_type": "aws_s3",
            "owner": "user-1",
            "filename": "report.pdf",
            "ingest_run_id": "run-new",
            "labels": [],
        }
    ]
    fake = _FakeOpenSearch({"f1": {"query_data": _query_data()}})
    _shared_bucket_key_chunks(fake, chunks)
    _install(monkeypatch, fake)
    # The worker stored this generation, then died. A later ingest replaced the
    # document. Recovery must not stamp the successor.
    ft = _queued(
        "folder/report.pdf",
        filename="report.pdf",
        connector_file_id="folder/report.pdf",
        connector_type="aws_s3",
        ingest_run_id="run-old",
    )
    await membership_ledger.record_intents("user-1", "t1", [ft])
    await membership_ledger.checkpoint(ft, "user-1")

    await membership_ledger.reconcile_pending(idle_for=timedelta(0))

    assert chunks[0]["labels"] == []
    if fake.update_by_query_calls:
        query = fake.update_by_query_calls[0]["body"]["query"]
        assert {"term": {"ingest_run_id": "run-old"}} in query["bool"]["filter"]
