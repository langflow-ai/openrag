"""Adding documents to a filter, or removing them, after ingestion (MF-61)."""

import json
from types import SimpleNamespace

import pytest

from services import collection_membership
from services.collection_membership import (
    CollectionConditionError,
    collection_label,
    update_filter_documents,
)

LABEL = collection_label("f1")


@pytest.fixture(autouse=True)
def _ledger(membership_db):
    """Removals retire pending filter adds; give every test a real ledger."""


def _matches(query: dict, chunk: dict) -> bool:
    """Enough of the OpenSearch query DSL for the queries the module builds."""
    if "bool" in query:
        clause = query["bool"]
        if not all(_matches(q, chunk) for q in clause.get("filter", [])):
            return False
        must_not = clause.get("must_not")
        if must_not is not None:
            must_not = must_not if isinstance(must_not, list) else [must_not]
            if any(_matches(q, chunk) for q in must_not):
                return False
        should = clause.get("should")
        if should:
            needed = clause.get("minimum_should_match", 1)
            return sum(_matches(q, chunk) for q in should) >= needed
        return True
    if "term" in query:
        ((field, value),) = query["term"].items()
        return chunk.get(field) == value
    if "terms" in query:
        ((field, values),) = query["terms"].items()
        return chunk.get(field) in values
    if "exists" in query:
        return query["exists"]["field"] in chunk
    raise AssertionError(f"unsupported query clause: {query}")


class _FakeOpenSearch:
    """A chunk store and the knowledge_filters index, with sequence numbers."""

    def __init__(self, chunks: list[dict], filters: dict[str, dict] | None = None):
        self.chunks = chunks
        self.filters = filters if filters is not None else {"f1": {"query_data": "{}"}}
        self.seq_no = dict.fromkeys(self.filters, 0)
        self.ubq_calls: list[dict] = []
        self.filter_updates: list[tuple[str, dict]] = []
        # Responses to return instead of running the script, in order.
        self.forced: list[dict | Exception] = []

    async def search(self, index, body):
        matches = [chunk for chunk in self.chunks if _matches(body.get("query") or {}, chunk)]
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
        if aggs:
            aggregations = {}
            for name, spec in aggs.items():
                field = spec["terms"]["field"].removesuffix(".keyword")
                keys = []
                for chunk in matches:
                    value = chunk.get(field)
                    if isinstance(value, str) and value not in keys:
                        keys.append(value)
                aggregations[name] = {"buckets": [{"key": key} for key in keys]}
            return {"aggregations": aggregations}
        return {
            "hits": {
                "total": {"value": len(matches)},
                "hits": [{"_source": chunk} for chunk in matches],
            }
        }

    async def update_by_query(self, index, body, **kwargs):
        self.ubq_calls.append({"index": index, "body": body, **kwargs})
        if self.forced:
            forced = self.forced.pop(0)
            if isinstance(forced, Exception):
                raise forced
            return forced
        script = body["script"]
        labels = script["params"]["labels"]
        removing = script["source"] == collection_membership._REMOVE_LABELS_SCRIPT
        total = updated = 0
        for chunk in self.chunks:
            if not _matches(body["query"], chunk):
                continue
            total += 1
            current = list(chunk.get("labels") or [])
            if removing:
                new = [label for label in current if label not in labels]
            else:
                new = current + [label for label in labels if label not in current]
            if new != current:
                chunk["labels"] = new
                updated += 1
        return {
            "total": total,
            "updated": updated,
            "noops": total - updated,
            "version_conflicts": 0,
            "failures": [],
        }

    async def get(self, index, id):
        assert index == "knowledge_filters"
        if id not in self.filters:
            return {"found": False}
        return {
            "found": True,
            "_source": dict(self.filters[id]),
            "_seq_no": self.seq_no[id],
            "_primary_term": 1,
        }

    async def update(self, index, id, body, if_seq_no=None, if_primary_term=None, **kwargs):
        self.filter_updates.append((id, body["doc"]))
        self.filters[id] = {**self.filters[id], **body["doc"]}
        self.seq_no[id] += 1
        return {"result": "updated"}


def _chunk(document_id, filename, owner="user-1", labels=None):
    chunk = {"document_id": document_id, "filename": filename, "owner": owner}
    if labels is not None:
        chunk["labels"] = list(labels)
    if owner is None:
        del chunk["owner"]
    return chunk


@pytest.fixture
def install(monkeypatch):
    invalidations: list[bool] = []
    monkeypatch.setattr(
        "services.search_cache.invalidate_corpus_caches", lambda: invalidations.append(True)
    )

    def _install(fake):
        monkeypatch.setattr("config.settings.clients", SimpleNamespace(opensearch=fake))
        monkeypatch.setattr("config.settings.get_index_name", lambda: "documents")
        return invalidations

    return _install


def _labels_condition(fake, filter_id="f1"):
    query_data = json.loads(fake.filters[filter_id].get("query_data") or "{}")
    return (query_data.get("filters") or {}).get("labels")


@pytest.mark.asyncio
async def test_add_labels_the_document_and_writes_the_filter_condition(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf"), _chunk("doc-a", "a.pdf")])
    invalidations = install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result == {"updated": ["doc-a"], "unchanged": [], "not_found": [], "failed": []}
    assert all(chunk["labels"] == [LABEL] for chunk in fake.chunks)
    assert _labels_condition(fake) == [LABEL]
    assert fake.ubq_calls[0]["index"] == "documents"
    assert fake.ubq_calls[0]["refresh"] is True
    assert invalidations


@pytest.mark.asyncio
async def test_documents_resolve_by_filename_and_its_aliases(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "notes.md"), _chunk("doc-b", "b.pdf")])
    install(fake)

    result = await update_filter_documents("f1", "add", ["notes.txt"], "user-1")

    assert result["updated"] == ["notes.txt"]
    assert fake.chunks[0]["labels"] == [LABEL]
    assert "labels" not in fake.chunks[1]


@pytest.mark.asyncio
async def test_adding_again_is_unchanged_and_writes_nothing_new(install):
    fake = _FakeOpenSearch(
        [_chunk("doc-a", "a.pdf", labels=[LABEL])],
        {"f1": {"query_data": json.dumps({"filters": {"labels": [LABEL]}})}},
    )
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["unchanged"] == ["doc-a"]
    assert result["updated"] == []
    assert fake.chunks[0]["labels"] == [LABEL]
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_unknown_documents_are_not_found_and_leave_the_filter_alone(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    install(fake)

    result = await update_filter_documents("f1", "add", ["missing.pdf"], "user-1")

    assert result == {"updated": [], "unchanged": [], "not_found": ["missing.pdf"], "failed": []}
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_only_the_callers_own_chunks_change(install):
    fake = _FakeOpenSearch(
        [
            _chunk("doc-a", "a.pdf", owner="user-1"),
            _chunk("doc-a", "a.pdf", owner="user-2"),
            _chunk("doc-b", "b.pdf", owner="user-2"),
        ]
    )
    install(fake)

    result = await update_filter_documents("f1", "add", ["a.pdf", "doc-b"], "user-1")

    assert result["updated"] == ["a.pdf"]
    assert result["not_found"] == ["doc-b"]
    assert fake.chunks[0]["labels"] == [LABEL]
    assert "labels" not in fake.chunks[1]
    assert "labels" not in fake.chunks[2]


@pytest.mark.asyncio
async def test_anonymous_caller_owns_ownerless_chunks(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf", owner=None)])
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], None)

    assert result["updated"] == ["doc-a"]


@pytest.mark.asyncio
async def test_remove_takes_the_label_off_and_keeps_others(install):
    other = collection_label("f2")
    fake = _FakeOpenSearch(
        [_chunk("doc-a", "a.pdf", labels=[LABEL, other])],
        {"f1": {"query_data": json.dumps({"filters": {"labels": [LABEL]}})}},
    )
    invalidations = install(fake)

    result = await update_filter_documents("f1", "remove", ["doc-a"], "user-1")

    assert result["updated"] == ["doc-a"]
    assert fake.chunks[0]["labels"] == [other]
    # The condition stays, so an emptied filter matches nothing rather than everything.
    assert _labels_condition(fake) == [LABEL]
    assert fake.filter_updates == []
    assert invalidations


@pytest.mark.asyncio
async def test_removing_a_non_member_does_nothing(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    invalidations = install(fake)

    result = await update_filter_documents("f1", "remove", ["doc-a"], "user-1")

    assert result["unchanged"] == ["doc-a"]
    assert "labels" not in fake.chunks[0]
    assert fake.filter_updates == []
    assert not invalidations


@pytest.mark.asyncio
async def test_version_conflicts_are_retried(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    fake.forced = [{"total": 2, "updated": 1, "noops": 0, "version_conflicts": 1, "failures": []}]
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["updated"] == ["doc-a"]
    assert len(fake.ubq_calls) == 2


@pytest.mark.asyncio
async def test_a_failed_write_is_reported_and_the_rest_still_apply(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf"), _chunk("doc-b", "b.pdf")])
    fake.forced = [RuntimeError("boom")]
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a", "doc-b"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert result["updated"] == ["doc-b"]
    assert _labels_condition(fake) == [LABEL]


@pytest.mark.asyncio
async def test_persistent_conflicts_are_reported_as_failed(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    conflicted = {"total": 1, "updated": 0, "noops": 0, "version_conflicts": 1, "failures": []}
    fake.forced = [conflicted] * collection_membership._MAX_WRITE_ATTEMPTS
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_a_failed_condition_write_raises_with_the_results(install, monkeypatch):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    install(fake)

    async def broken(os_client, filter_id):
        raise RuntimeError("condition write failed")

    monkeypatch.setattr(collection_membership, "_ensure_filter_condition", broken)

    with pytest.raises(CollectionConditionError) as excinfo:
        await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert excinfo.value.result["updated"] == ["doc-a"]


@pytest.mark.asyncio
async def test_duplicate_and_blank_entries_are_dropped(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a", " doc-a ", ""], "user-1")

    assert result["updated"] == ["doc-a"]
    assert len(fake.ubq_calls) == 1


@pytest.mark.asyncio
async def test_a_filter_deleted_before_the_condition_write_raises(install):
    # e.g. a PUT, which deletes and recreates the filter, landed mid-request.
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")], filters={})
    invalidations = install(fake)

    with pytest.raises(CollectionConditionError) as excinfo:
        await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert excinfo.value.result["updated"] == ["doc-a"]
    assert invalidations


@pytest.mark.asyncio
async def test_a_failed_condition_write_still_invalidates_caches(install, monkeypatch):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    invalidations = install(fake)

    async def broken(os_client, filter_id):
        raise RuntimeError("condition write failed")

    monkeypatch.setattr(collection_membership, "_ensure_filter_condition", broken)

    with pytest.raises(CollectionConditionError):
        await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert invalidations


@pytest.mark.asyncio
async def test_a_partly_applied_failure_still_invalidates_caches(install):
    # Earlier passes changed chunks before the conflicts ran out the retries.
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    partial = {"total": 2, "updated": 1, "noops": 0, "version_conflicts": 1, "failures": []}
    conflicted = {"total": 1, "updated": 0, "noops": 0, "version_conflicts": 1, "failures": []}
    fake.forced = [partial] + [conflicted] * (collection_membership._MAX_WRITE_ATTEMPTS - 1)
    invalidations = install(fake)

    result = await update_filter_documents("f1", "remove", ["doc-a"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert invalidations


@pytest.mark.asyncio
async def test_a_partly_labeled_add_still_writes_the_condition(install):
    # Some chunks joined before the conflicts ran out the retries. Without the
    # condition, an unscoped filter would keep matching every document.
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    partial = {"total": 2, "updated": 1, "noops": 0, "version_conflicts": 1, "failures": []}
    conflicted = {"total": 1, "updated": 0, "noops": 0, "version_conflicts": 1, "failures": []}
    fake.forced = [partial] + [conflicted] * (collection_membership._MAX_WRITE_ATTEMPTS - 1)
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert _labels_condition(fake) == [LABEL]


@pytest.mark.asyncio
async def test_a_sole_document_that_errors_outright_leaves_the_filter_alone(install):
    # Nothing is known to have joined, so the filter is not turned into an
    # empty collection.
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    fake.forced = [RuntimeError("connection reset")]
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert fake.filter_updates == []


@pytest.mark.asyncio
async def test_repairing_the_condition_invalidates_caches(install):
    # A retry after a failed condition write: the chunks are already labeled.
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf", labels=[LABEL])])
    invalidations = install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["unchanged"] == ["doc-a"]
    assert _labels_condition(fake) == [LABEL]
    assert invalidations


@pytest.mark.asyncio
async def test_a_repeated_add_with_the_condition_in_place_keeps_caches(install):
    fake = _FakeOpenSearch(
        [_chunk("doc-a", "a.pdf", labels=[LABEL])],
        {"f1": {"query_data": json.dumps({"filters": {"labels": [LABEL]}})}},
    )
    invalidations = install(fake)

    await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert not invalidations


@pytest.mark.asyncio
async def test_a_retry_that_raises_keeps_the_earlier_partial_write(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf")])
    partial = {"total": 2, "updated": 1, "noops": 0, "version_conflicts": 1, "failures": []}
    fake.forced = [partial, ConnectionError("connection reset")]
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["failed"] == ["doc-a"]
    assert _labels_condition(fake) == [LABEL]


@pytest.mark.parametrize(
    "filters",
    [{"labels": ["important"]}, {"document_types": ["application/pdf"]}],
)
@pytest.mark.asyncio
async def test_a_filter_scoped_since_the_check_is_not_widened(install, filters):
    # Someone edited the filter between the endpoint's scope check and the
    # condition write. Merging collection:f1 next to "important" would match
    # every document labeled "important".
    fake = _FakeOpenSearch(
        [_chunk("doc-a", "a.pdf")], {"f1": {"query_data": json.dumps({"filters": filters})}}
    )
    install(fake)

    with pytest.raises(CollectionConditionError) as excinfo:
        await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert excinfo.value.result["updated"] == ["doc-a"]
    assert fake.filter_updates == []


def _connector_chunk(document_id, connector_type, labels=None, filename="report.pdf"):
    return {
        **_chunk(document_id, filename, labels=labels),
        "connector_file_id": "shared::report.pdf",
        "connector_type": connector_type,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_a_shared_document_id_changes_neither_connector(install, action):
    start = [LABEL] if action == "remove" else None
    fake = _FakeOpenSearch(
        [
            _connector_chunk("same-hash", "aws_s3", labels=start),
            _connector_chunk("same-hash", "ibm_cos", labels=start),
        ],
        {"f1": {"query_data": json.dumps({"filters": {"labels": [LABEL]}})}},
    )
    install(fake)

    result = await update_filter_documents("f1", action, ["same-hash"], "user-1")

    assert result["failed"] == ["same-hash"]
    assert fake.ubq_calls == []
    assert [chunk.get("labels") for chunk in fake.chunks] == [start, start]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_an_id_changes_only_its_own_connector(install, action):
    start = [LABEL] if action == "remove" else None
    other = [LABEL]
    fake = _FakeOpenSearch(
        [
            _connector_chunk("hash-s3", "aws_s3", labels=start),
            _connector_chunk("hash-cos", "ibm_cos", labels=other),
        ],
        {"f1": {"query_data": json.dumps({"filters": {"labels": [LABEL]}})}},
    )
    install(fake)

    result = await update_filter_documents("f1", action, ["hash-s3"], "user-1")

    assert result["updated"] == ["hash-s3"]
    assert fake.chunks[0]["labels"] == ([] if action == "remove" else [LABEL])
    assert fake.chunks[1]["labels"] == other
    written = json.dumps(fake.ubq_calls[0]["body"]["query"])
    assert '"connector_type": "aws_s3"' in written
    assert '"connector_type": "ibm_cos"' not in written


@pytest.mark.asyncio
async def test_an_id_is_not_widened_by_another_documents_filename(install):
    fake = _FakeOpenSearch([_chunk("doc-a", "a.pdf"), _chunk("doc-b", "doc-a")])
    install(fake)

    result = await update_filter_documents("f1", "add", ["doc-a"], "user-1")

    assert result["updated"] == ["doc-a"]
    assert fake.chunks[0]["labels"] == [LABEL]
    assert "labels" not in fake.chunks[1]


def _final_page_with_after_key(fake):
    """OpenSearch returns ``after_key`` even when the composite page is the last."""
    original = fake.search

    async def search(index, body):
        result = await original(index, body)
        documents = (result.get("aggregations") or {}).get("documents")
        if documents is None:
            return result
        composite = body["aggs"]["documents"]["composite"]
        buckets = list(documents.get("buckets") or [])
        buckets.sort(
            key=lambda bucket: (
                bucket["key"].get("document_id") or "",
                bucket["key"].get("connector_file_id") or "",
                bucket["key"].get("connector_type") or "",
            )
        )
        after = composite.get("after")
        if after:
            buckets = [
                bucket
                for bucket in buckets
                if (
                    bucket["key"].get("document_id") or "",
                    bucket["key"].get("connector_file_id") or "",
                    bucket["key"].get("connector_type") or "",
                )
                > (
                    after.get("document_id") or "",
                    after.get("connector_file_id") or "",
                    after.get("connector_type") or "",
                )
            ]
        page = buckets[: composite["size"]]
        documents["buckets"] = page
        if page:
            documents["after_key"] = dict(page[-1]["key"])
        return result

    fake.search = search
    return fake


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_a_final_composite_page_with_after_key_still_names_the_document(install, action):
    start = [LABEL] if action == "remove" else None
    fake = _FakeOpenSearch(
        [_chunk("doc-a", "a.pdf", labels=start)],
        {"f1": {"query_data": json.dumps({"filters": {"labels": [LABEL]}})}},
    )
    _final_page_with_after_key(fake)
    install(fake)

    result = await update_filter_documents("f1", action, ["doc-a"], "user-1")

    assert result["updated"] == ["doc-a"]
    assert fake.chunks[0]["labels"] == ([] if action == "remove" else [LABEL])


@pytest.mark.asyncio
async def test_documents_named_follows_after_key_across_full_pages(install, monkeypatch):
    monkeypatch.setattr(collection_membership, "_DOCUMENTS_NAMED_PAGE", 1)
    fake = _FakeOpenSearch([_chunk("doc-a", "same.pdf"), _chunk("doc-b", "same.pdf")])
    _final_page_with_after_key(fake)
    install(fake)

    named = await collection_membership.documents_named("same.pdf", "user-1")

    assert {document["document_id"] for document in named} == {"doc-a", "doc-b"}
