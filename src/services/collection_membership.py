"""Filter membership ("filters as collections") for ingested documents.

A document joins a saved knowledge filter when its chunks carry the label
``collection:<filter id>`` in the ``labels`` keyword field, and the filter's
``query_data`` holds a matching ``labels`` condition. The existing ``filter_id``
handling on search and chat then scopes results to the filter's members.

Labels are written when an ingest task completes rather than during chunking,
so the Langflow and non-Langflow ingestion paths both get them without flow
edits, and membership is in place before the task reports COMPLETED.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi.responses import JSONResponse

from models.tasks import TaskStatus
from utils.logging_config import get_logger

if TYPE_CHECKING:
    from models.tasks import FileTask, UploadTask

logger = get_logger(__name__)

# One lock per owner, shared by a replacement (snapshot then delete) and every
# membership write. Without it a sync can label chunks a replacement has already
# snapshotted and is about to delete, and both sides report success.
_membership_lock_guard = threading.Lock()
_membership_locks: dict[str, asyncio.Lock] = {}


def membership_lock(user_id: str | None) -> asyncio.Lock:
    """The lock that serializes membership writes for one owner."""
    # The anonymous aliases are one owner (see ``_owner_clause``): one lock.
    key = "" if user_id in _ANONYMOUS_USER_IDS else str(user_id)
    with _membership_lock_guard:
        lock = _membership_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _membership_locks[key] = lock
        return lock


COLLECTION_LABEL_PREFIX = "collection:"
LABELS_FIELD = "labels"
KNOWLEDGE_FILTERS_INDEX = "knowledge_filters"
FILTER_EDIT_PERMISSION = "kf:edit:own"

_ANONYMOUS_USER_IDS = (None, "", "anonymous")
# Attempts for a write that can lose a race with another writer.
_MAX_WRITE_ATTEMPTS = 3

# Appends each label the chunk does not already carry. Idempotent, so a retried
# task can run it again safely.
_ADD_LABELS_SCRIPT = """
if (ctx._source.labels == null) {
    ctx._source.labels = new ArrayList();
} else if (!(ctx._source.labels instanceof List)) {
    def existing = ctx._source.labels;
    ctx._source.labels = new ArrayList();
    ctx._source.labels.add(existing);
}
boolean changed = false;
for (def label : params.labels) {
    if (!ctx._source.labels.contains(label)) {
        ctx._source.labels.add(label);
        changed = true;
    }
}
if (!changed) {
    ctx.op = 'noop';
}
"""

# Takes each label out of the chunk's labels, or leaves the chunk untouched.
_REMOVE_LABELS_SCRIPT = """
if (ctx._source.labels == null) {
    ctx.op = 'noop';
    return;
}
if (!(ctx._source.labels instanceof List)) {
    def existing = ctx._source.labels;
    ctx._source.labels = new ArrayList();
    ctx._source.labels.add(existing);
}
// removeIf rather than remove: Painless resolves List.remove by arity, as
// remove(int index).
if (!ctx._source.labels.removeIf(label -> params.labels.contains(label))) {
    ctx.op = 'noop';
}
"""

FILTER_DOCUMENT_ACTIONS = ("add", "remove")


def collection_label(filter_id: str) -> str:
    """The label that marks a chunk as a member of ``filter_id``."""
    return f"{COLLECTION_LABEL_PREFIX}{filter_id}"


def normalize_filter_ids(raw: Iterable[Any] | None) -> list[str]:
    """Drop blanks and duplicates from a ``filter_ids`` form value, keeping order."""
    if not raw or isinstance(raw, str | bytes):
        # A bare string means a direct call that bypassed form parsing.
        raw = [raw] if isinstance(raw, str) else []
    seen: dict[str, None] = {}
    for value in raw:
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value:
            seen.setdefault(value, None)
    return list(seen)


async def reject_ingest_filter_ids(
    filter_ids: list[str],
    *,
    request,
    user,
    rbac,
    knowledge_filter_service,
) -> JSONResponse | None:
    """Gate ``filter_ids`` on an ingest or sync request before any task exists.

    Rejects them all with 400 while ``OPENRAG_FILTER_COLLECTIONS_ENABLED`` is
    off, then applies ``validate_ingest_filter_ids``.
    """
    if not filter_ids:
        return None

    from config.settings import is_filter_collections_flag_enabled

    if not is_filter_collections_flag_enabled():
        return JSONResponse(
            {
                "error": (
                    "Adding documents to knowledge filters on ingest is disabled. "
                    "Set OPENRAG_FILTER_COLLECTIONS_ENABLED=true to enable filter_ids."
                )
            },
            status_code=400,
        )
    return await validate_ingest_filter_ids(
        filter_ids,
        request=request,
        user=user,
        rbac=rbac,
        knowledge_filter_service=knowledge_filter_service,
    )


async def validate_ingest_filter_ids(
    filter_ids: list[str],
    *,
    request,
    user,
    rbac,
    knowledge_filter_service,
) -> JSONResponse | None:
    """Reject the ingest request if any filter is unknown or not editable.

    The rules match ``PUT /knowledge-filter/{id}``: the caller must be able to
    see the filter (the DLS-scoped lookup finds it) and hold ``kf:edit:own``.
    Returns an error response, or None when every filter is acceptable.
    """
    if not filter_ids:
        return None

    from auth.permission_dependencies import has_effective_permission

    if not await has_effective_permission(request, user, rbac, FILTER_EDIT_PERMISSION):
        return JSONResponse(
            {
                "error": "Insufficient permissions to add documents to a knowledge filter",
                "required_permission": FILTER_EDIT_PERMISSION,
            },
            status_code=403,
        )

    for filter_id in filter_ids:
        rejection = await check_filter_accepts_members(
            filter_id, user=user, knowledge_filter_service=knowledge_filter_service
        )
        if rejection is not None:
            return rejection
    return None


async def check_filter_accepts_members(
    filter_id: str,
    *,
    user,
    knowledge_filter_service,
    adding: bool = True,
) -> JSONResponse | None:
    """Reject a filter the caller can't see (404), or can't add members to (400).

    The lookup is DLS-scoped, so a filter the caller can't see is reported as
    not found. When ``adding``, a filter scoped by anything besides membership
    is rejected: search ANDs conditions, so new members would not come back.
    The caller's ``kf:edit:own`` permission is checked separately.
    """
    result = await knowledge_filter_service.get_knowledge_filter(
        filter_id, user_id=user.user_id, jwt_token=user.jwt_token
    )
    if not result.get("success"):
        return JSONResponse(
            {"error": f"Knowledge filter {filter_id} not found", "filter_id": filter_id},
            status_code=404,
        )
    if not adding:
        return None
    scoped_by = filter_scope(result.get("filter") or {}, own_label=collection_label(filter_id))
    if scoped_by:
        return JSONResponse(
            {
                "error": (
                    f"Knowledge filter {filter_id} is also scoped by "
                    f"{', '.join(scoped_by)}. Documents can only be added to a "
                    "filter that has no other conditions."
                ),
                "filter_id": filter_id,
                "scoped_by": scoped_by,
            },
            status_code=400,
        )
    return None


def filter_scope(filter_doc: dict, own_label: str | None = None) -> list[str]:
    """The conditions, other than membership, that narrow what a filter matches.

    Search requires a document to match every condition, so a member must also
    fall inside this scope to be returned. Adding members is rejected for a
    filter that has one, rather than adding members it would not return.

    ``labels`` counts as scope when it holds anything besides ``"*"`` and
    ``own_label`` (the filter's own ``collection:<id>``). Search ORs the values
    of one dimension, so adding the collection label next to another label
    would widen the filter to everything carrying that label.
    """
    from api.v1._filter_resolution import _strip_wildcards

    filters = _query_data(filter_doc).get("filters")
    filters = filters if isinstance(filters, dict) else {}
    scoped = {key for key in _strip_wildcards(filters) if key != LABELS_FIELD}
    labels = filters.get(LABELS_FIELD)
    if isinstance(labels, list) and any(value not in ("*", own_label) for value in labels):
        scoped.add(LABELS_FIELD)
    return sorted(scoped)


def build_own_document_chunks_query(
    document_id: str,
    user_id: str | None,
    ingest_run_id: str | None = None,
    connector_type: str | None = None,
) -> dict:
    """Chunks of ``document_id`` that belong to ``user_id``.

    Matches the id whether it was stored as ``document_id`` or as
    ``connector_file_id``. Connector sync records one or the other depending
    on the ingest path. For the anonymous (no-auth) user, chunks indexed
    without an owner count as theirs too.

    ``ingest_run_id`` limits the match to the generation this task wrote.
    Langflow keeps the same document id across content versions, so a task
    that finishes after a later sync must not label the successor.

    ``connector_type`` keeps an id that two connectors share (``bucket::key``,
    and the hash of that key used as ``document_id``) from labeling the other
    connector's document. The lookup that found the document already scopes
    by connector type; the write has to keep that constraint, because a
    skipped or recovered file often has no ``ingest_run_id`` to tell the two
    documents apart.
    """
    query = _ids_query([document_id], user_id, connector_type)
    if ingest_run_id:
        query["bool"]["filter"].append({"term": {"ingest_run_id": ingest_run_id}})
    return query


def _owner_clause(user_id: str | None) -> dict:
    from utils.opensearch_queries import build_owner_or_shared_filter

    if user_id in _ANONYMOUS_USER_IDS:
        return build_owner_or_shared_filter("anonymous")
    return {"term": {"owner": user_id}}


def _own_filename_query(filename: str, user_id: str | None) -> dict:
    """Chunks indexed under ``filename`` (or one of its aliases) owned by ``user_id``."""
    from utils.file_utils import get_filename_aliases

    names = get_filename_aliases(filename) or [filename]
    return {"bool": {"filter": [{"terms": {"filename": names}}, _owner_clause(user_id)]}}


async def split_by_membership(
    connector_file_ids: list[str],
    filter_ids: list[str],
    user_id: str | None,
    connector_type: str | None = None,
) -> tuple[set[str], set[str]]:
    """``(members, not_owned)``: the ids that need no labeling, and why.

    A member already carries every requested label on all its chunks, in filters
    whose ``labels`` condition is in place (written here if it was missing). An
    id in neither set needs labeling. When any of this cannot be established,
    ids are left out of both, so the normal labeling path handles and reports it.
    """
    from config.settings import clients, get_index_name

    os_client = clients.opensearch
    ids = list(dict.fromkeys(connector_file_ids))
    if os_client is None or not ids:
        return set(), set()
    labels = [collection_label(filter_id) for filter_id in filter_ids]
    index_name = get_index_name()
    owned: set[str] = set()
    lacking: set[str] = set()
    try:
        for start in range(0, len(ids), _LABEL_ID_BATCH):
            batch = ids[start : start + _LABEL_ID_BATCH]
            owned |= await _owned_ids(os_client, index_name, batch, user_id, connector_type)
            lacking |= await _owned_ids(
                os_client, index_name, batch, user_id, connector_type, lacking_labels=labels
            )
    except Exception as error:
        logger.warning(
            "Could not check which documents are already in their filters", error=str(error)
        )
        return set(), set()
    not_owned = set(ids) - owned
    members = owned - lacking
    if members:
        try:
            conditions = [await _ensure_filter_condition(os_client, fid) for fid in filter_ids]
        except Exception as error:
            logger.warning("Could not check a filter's collection condition", error=str(error))
            return set(), not_owned
        if "written" in conditions:
            from services.search_cache import invalidate_corpus_caches

            invalidate_corpus_caches()
        if not {"present", "written"}.issuperset(conditions):
            return set(), not_owned
    return members, not_owned


# Composite pages for :func:`documents_named`. A short page is the last one;
# OpenSearch still returns ``after_key`` on that final page.
_DOCUMENTS_NAMED_PAGE = 1000
_DOCUMENTS_NAMED_MAX_PAGES = 20


def _own_documents_named_query(identifier: str, user_id: str | None, *, by_id: bool) -> dict:
    """The caller's chunks of the documents ``identifier`` names, by ID or by filename."""
    from utils.file_utils import get_filename_aliases

    if by_id:
        named: dict = {"term": {"document_id": identifier}}
    else:
        named = {"terms": {"filename": get_filename_aliases(identifier) or [identifier]}}
    return {"bool": {"filter": [named, _owner_clause(user_id)]}}


async def documents_named(identifier: str, user_id: str | None) -> list[dict]:
    """The caller's documents that ``identifier`` names.

    A document ID wins: only when none of the caller's documents has it as its
    ID does the identifier name documents by filename. Each document is
    ``{"document_id", "connector_file_id", "connector_type"}``, ``None`` for a
    field its chunks don't have. Two connectors can share an ID or a filename,
    so one identifier can name several documents.
    """
    from config.settings import clients, get_index_name

    async def search(by_id: bool, connector_field: str, after: dict | None):
        terms = lambda field: {"terms": {"field": field, "missing_bucket": True}}  # noqa: E731
        composite: dict = {
            "size": _DOCUMENTS_NAMED_PAGE,
            "sources": [
                {"document_id": terms("document_id")},
                {"connector_file_id": terms(connector_field)},
                {"connector_type": terms("connector_type")},
            ],
        }
        if after:
            composite["after"] = after
        return await clients.opensearch.search(
            index=get_index_name(),
            body={
                "size": 0,
                "query": _own_documents_named_query(identifier, user_id, by_id=by_id),
                "aggs": {"documents": {"composite": composite}},
            },
        )

    async def named(by_id: bool) -> list[dict]:
        connector_field = "connector_file_id"
        found: list[dict] = []
        after: dict | None = None
        for _ in range(_DOCUMENTS_NAMED_MAX_PAGES):
            try:
                response = await search(by_id, connector_field, after)
            except Exception as error:
                if after is not None or not _is_text_field_agg_error(error):
                    raise
                connector_field = "connector_file_id.keyword"
                response = await search(by_id, connector_field, after)
            aggregations = _require_complete_search(response).get("aggregations") or {}
            documents = aggregations.get("documents") or {}
            buckets = documents.get("buckets") or []
            found.extend(bucket["key"] for bucket in buckets)
            next_after = documents.get("after_key")
            # A short page is the last one; a composite aggregation still hands
            # back an ``after_key`` for it.
            if len(buckets) < _DOCUMENTS_NAMED_PAGE or not next_after or next_after == after:
                return found
            after = next_after
        raise RuntimeError("Too many documents match")

    return await named(True) or await named(False)


def document_id_is_shared(identifier: str, documents: list[dict]) -> bool:
    """Whether ``identifier`` is a document ID that more than one document carries.

    Bucket connectors hash only ``bucket::key``, so two providers can store the
    same ID. The add and remove API has no connector field, so that ID cannot
    name one of them.
    """
    matched = [document for document in documents if document.get("document_id") == identifier]
    return len(matched) > 1


def documents_query(documents: list[dict], user_id: str | None) -> dict:
    """The caller's chunks of exactly these documents, each kept to its connector."""
    alternatives = []
    for document in documents:
        filters: list[dict] = []
        if document.get("document_id") is not None:
            filters.append({"term": {"document_id": document["document_id"]}})
        elif document.get("connector_file_id") is not None:
            file_id = document["connector_file_id"]
            filters.append(
                {
                    "bool": {
                        "should": [
                            {"term": {"connector_file_id": file_id}},
                            {"term": {"connector_file_id.keyword": file_id}},
                        ],
                        "minimum_should_match": 1,
                    }
                }
            )
        else:
            raise RuntimeError("A document without an ID cannot be labeled")
        if document.get("connector_type") is not None:
            filters.append({"term": {"connector_type": document["connector_type"]}})
        alternatives.append({"bool": {"filter": filters}})
    return {
        "bool": {
            "filter": [
                {"bool": {"should": alternatives, "minimum_should_match": 1}},
                _owner_clause(user_id),
            ]
        }
    }


async def carry_over_memberships(file_task: FileTask, filename: str, user_id: str | None) -> None:
    """Before a replace deletes a file's chunks, keep the filters they belonged to.

    The new chunks are labeled when the task completes, from
    ``file_task.filter_ids``, so the old memberships are merged in there. The
    caller saves them (``membership_ledger.reserve_generation``) before deleting.
    """
    from config.settings import clients, get_index_name

    if clients.opensearch is None:
        return
    try:
        response = await clients.opensearch.search(
            index=get_index_name(),
            body={
                "size": 0,
                "query": _own_filename_query(filename, user_id),
                "aggs": {
                    "labels": {
                        "terms": {
                            "field": LABELS_FIELD,
                            "include": f"{COLLECTION_LABEL_PREFIX}.*",
                            "size": 1000,
                        }
                    }
                },
            },
        )
    except Exception as e:
        logger.warning(
            "Could not read filter memberships before replacing a document",
            filename=filename,
            error=str(e),
        )
        # The processor overwrites file_task.result when the file finishes, so
        # the warning is added at completion, in apply_collection_labels.
        file_task.collection_carry_over_failed = True
        return
    if not isinstance(response, dict):
        return
    buckets = (response.get("aggregations") or {}).get("labels", {}).get("buckets", [])
    previous = [
        key[len(COLLECTION_LABEL_PREFIX) :]
        for key in (bucket.get("key") for bucket in buckets)
        if isinstance(key, str) and key.startswith(COLLECTION_LABEL_PREFIX)
    ]
    if previous:
        file_task.filter_ids = tuple(dict.fromkeys([*file_task.filter_ids, *previous]))


async def _find_own_document_id(
    os_client,
    index_name: str,
    filename: str,
    user_id: str | None,
    connector_file_id: str | None = None,
    connector_type: str | None = None,
) -> str | None:
    """The caller's document a skipped duplicate stands for.

    A connector file is identified by its source id. Filenames are not unique
    across sources, so with an id the name is never used: a different document
    that happens to share the name must not receive the filter.
    """
    if connector_file_id:
        query = _ids_query([connector_file_id], user_id, connector_type)
    else:
        query = _own_filename_query(filename, user_id)
    response = await os_client.search(
        index=index_name,
        body={"size": 1, "_source": ["document_id"], "query": query},
    )
    hits = ((response or {}).get("hits") or {}).get("hits") or []
    return (hits[0].get("_source") or {}).get("document_id") if hits else None


def _wants_membership(file_task: FileTask) -> bool:
    return bool(file_task.filter_ids) and not file_task.collection_labels_applied


def _labelable(file_task: FileTask) -> bool:
    if not _wants_membership(file_task) or not file_task.document_id:
        return False
    # SKIPPED with a document_id means identical content is already indexed:
    # it still belongs in the requested filters.
    return file_task.status in (TaskStatus.COMPLETED, TaskStatus.SKIPPED)


def _skipped_by_filename(file_task: FileTask) -> bool:
    """A filename duplicate: skipped before its document_id was known."""
    return (
        _wants_membership(file_task)
        and file_task.status == TaskStatus.SKIPPED
        and not file_task.document_id
    )


_UNAVAILABLE_STATUSES = frozenset({429, 502, 503, 504})


def _is_unavailable(error: BaseException | None) -> bool:
    """Whether OpenSearch could not be reached or is shedding load.

    Looks through ``__cause__``, since writes surface as ``ChunkLabelError``.
    Other failures (a missing document, a rejected script) are not outages.
    """
    from opensearchpy import ConnectionError as OpenSearchConnectionError

    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, OpenSearchConnectionError):
            return True
        if getattr(error, "status_code", None) in _UNAVAILABLE_STATUSES:
            return True
        error = error.__cause__
    return False


def _warn(file_task: FileTask) -> None:
    result = file_task.result if isinstance(file_task.result, dict) else {}
    result["collection_warning"] = "The document could not be added to its filters."
    file_task.result = result


def task_filters_applied(upload_task: UploadTask) -> bool | None:
    """Whether every requested filter landed, or None when none were requested.

    Task status stays ``completed`` when the bytes were indexed. Callers that
    treat completion as membership have to read this: it is true only when
    each file that asked for filters was marked labeled, in filters that all
    still exist.
    """
    requested = [file_task for file_task in upload_task.file_tasks.values() if file_task.filter_ids]
    if not requested:
        return None
    return all(
        ft.collection_labels_applied and not ft.collection_filter_missing for ft in requested
    )


def _is_version_conflict(error: Exception) -> bool:
    return getattr(error, "status_code", None) == 409 or "ConflictError" in type(error).__name__


async def _get_filter_hit(os_client, filter_id: str) -> dict | None:
    """The raw ``get`` response for a filter (with seq_no), or None if it's gone."""
    try:
        result = await os_client.get(index=KNOWLEDGE_FILTERS_INDEX, id=filter_id)
    except Exception as e:
        if "not_found" in str(e) or "NotFoundError" in type(e).__name__:
            return None
        raise
    if not result.get("found"):
        return None
    return result


async def _load_filter(os_client, filter_id: str) -> dict | None:
    hit = await _get_filter_hit(os_client, filter_id)
    if hit is None:
        return None
    return hit.get("_source") or {}


def _query_data(filter_doc: dict) -> dict:
    raw = filter_doc.get("query_data") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _with_collection_condition(query_data: dict, label: str) -> dict | None:
    """``query_data`` with ``label`` in its ``labels`` condition, or None if present.

    A ``"*"`` entry is dropped: a dimension holding the wildcard is treated as
    unscoped, which would stop the filter restricting to its members. Other
    concrete labels are kept.
    """
    filters = query_data.get("filters")
    if not isinstance(filters, dict):
        filters = {}
    labels = filters.get(LABELS_FIELD)
    if not isinstance(labels, list):
        labels = []
    if label in labels and "*" not in labels:
        return None
    concrete = [value for value in labels if value != "*" and value != label]
    return {**query_data, "filters": {**filters, LABELS_FIELD: [*concrete, label]}}


async def _ensure_filter_condition(
    os_client, filter_id: str
) -> Literal["missing", "scoped", "present", "written"]:
    """Add ``labels: [collection:<id>]`` to the filter if it isn't there yet.

    Reads the current filter and writes back with its sequence number, so an
    edit made since the read is never overwritten: on a conflict it reloads
    and merges again. Returns ``"missing"`` if the filter no longer exists,
    ``"present"`` if it already had the condition, or ``"written"``.

    Every version read is checked against ``filter_scope``: a filter edited
    since the caller's own check to add another condition returns
    ``"scoped"`` and is left unchanged. Merging the collection label next to,
    say, ``labels: ["important"]`` would widen it to everything labeled
    ``important``.
    """
    label = collection_label(filter_id)
    for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
        hit = await _get_filter_hit(os_client, filter_id)
        if hit is None:
            logger.warning(
                "Knowledge filter no longer exists; skipping collection condition",
                filter_id=filter_id,
            )
            return "missing"
        source = hit.get("_source") or {}
        scoped_by = filter_scope(source, own_label=label)
        if scoped_by:
            logger.warning(
                "Knowledge filter gained other conditions; skipping collection condition",
                filter_id=filter_id,
                scoped_by=scoped_by,
            )
            return "scoped"
        updated = _with_collection_condition(_query_data(source), label)
        if updated is None:
            return "present"
        try:
            await os_client.update(
                index=KNOWLEDGE_FILTERS_INDEX,
                id=filter_id,
                body={
                    "doc": {
                        "query_data": json.dumps(updated),
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                },
                if_seq_no=hit.get("_seq_no"),
                if_primary_term=hit.get("_primary_term"),
                refresh="wait_for",
            )
        except Exception as e:
            if _is_version_conflict(e) and attempt < _MAX_WRITE_ATTEMPTS:
                continue
            raise
        logger.info("Added collection condition to knowledge filter", filter_id=filter_id)
        return "written"
    raise AssertionError("unreachable: the last attempt returns or raises")


class ChunkLabelError(RuntimeError):
    """A label write that didn't finish. ``changed`` chunks were written first."""

    def __init__(self, message: str, *, matched: int, changed: int):
        super().__init__(message)
        self.matched = matched
        self.changed = changed


async def _update_chunk_labels(
    os_client,
    index_name: str,
    query: dict,
    script: str,
    labels: list[str],
    user_id: str | None = None,
    *,
    lock_held: bool = False,
) -> tuple[int, int]:
    """Run a labels script over the chunks ``query`` matches, retrying conflicts.

    ``lock_held`` means the caller already holds ``membership_lock(user_id)``
    (the lock is not reentrant).

    ``conflicts="proceed"`` lets OpenSearch finish the pass when a chunk changes
    under it, but those chunks are left unchanged; the scripts are idempotent,
    so rerunning picks them up. Returns ``(matched, changed)``: the chunks the
    query matched on the first pass and the chunks changed over all passes.
    Raises ``ChunkLabelError``, with the counts so far, on a reported failure
    or if chunks are still conflicted after the last attempt.
    """
    matched: int | None = None
    changed = 0
    conflicts = 0
    if lock_held:
        return await _update_chunk_labels_locked(
            os_client, index_name, query, script, labels, matched, changed, conflicts
        )
    async with membership_lock(user_id):
        return await _update_chunk_labels_locked(
            os_client, index_name, query, script, labels, matched, changed, conflicts
        )


async def _update_chunk_labels_locked(
    os_client,
    index_name: str,
    query: dict,
    script: str,
    labels: list[str],
    matched: int | None,
    changed: int,
    conflicts: int,
) -> tuple[int, int]:
    for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
        try:
            response = await os_client.update_by_query(
                index=index_name,
                body={
                    "query": query,
                    "script": {
                        "lang": "painless",
                        "source": script,
                        "params": {"labels": labels},
                    },
                },
                refresh=True,
                conflicts="proceed",
            )
        except Exception as e:
            # Keep what earlier passes wrote: the caller may need to act on it.
            raise ChunkLabelError(
                f"update_by_query failed: {e}", matched=matched or 0, changed=changed
            ) from e
        response = response if isinstance(response, dict) else {}
        failures = response.get("failures") or []
        conflicts = response.get("version_conflicts") or 0
        if matched is None:
            matched = response.get("total") or 0
        changed += response.get("updated") or 0
        if failures:
            raise ChunkLabelError(
                f"update_by_query reported {len(failures)} failure(s)",
                matched=matched,
                changed=changed,
            )
        if not matched or not conflicts:
            return matched, changed
        logger.debug(
            "Collection label write hit version conflicts; retrying",
            version_conflicts=conflicts,
            attempt=attempt,
        )
    raise ChunkLabelError(
        f"{conflicts} chunk(s) still conflicted after {_MAX_WRITE_ATTEMPTS} attempts",
        matched=matched or 0,
        changed=changed,
    )


async def _label_document_chunks(
    os_client,
    index_name: str,
    document_id: str,
    user_id: str | None,
    labels: list[str],
    ingest_run_id: str | None = None,
    *,
    connector_type: str | None = None,
    lock_held: bool = False,
) -> None:
    """Add ``labels`` to the caller's chunks of a document, retrying conflicts.

    Raises if any chunk is still unlabeled after the last attempt, or if the
    caller owns no chunks of the document. ``ingest_run_id`` keeps the write
    on the generation this task indexed. ``connector_type`` keeps a shared
    bucket key from labeling another connector's document.
    """
    matched, _ = await _update_chunk_labels(
        os_client,
        index_name,
        build_own_document_chunks_query(document_id, user_id, ingest_run_id, connector_type),
        _ADD_LABELS_SCRIPT,
        labels,
        user_id,
        lock_held=lock_held,
    )
    if not matched:
        # The content is indexed, but not as the caller's own document
        # (another user's, shared, or sample data), so nothing joined.
        raise RuntimeError("No chunks of the document are owned by the caller")


async def apply_collection_labels(upload_task: UploadTask, user_id: str | None) -> None:
    """Stamp filter membership on every successfully ingested file in the task.

    Runs after the index refresh and before the task is marked COMPLETED, so a
    caller polling for COMPLETED sees membership already in place. Uses the
    admin client: the caller's JWT may have expired by the time a long task
    finishes, and access was checked when the request came in.

    A file skipped as a filename duplicate joins through the caller's existing
    document with that name. A filter deleted since the request was accepted is
    skipped with a warning logged.

    Anything else that keeps a file out of its filters is logged and recorded
    as ``collection_warning`` on the file's result: no document of the caller's
    to label, a filter that could not be loaded, a failed label write
    (including chunks still conflicted after retries), or a failed condition
    write. The file stays COMPLETED (or SKIPPED), because its chunks were
    indexed, and is not marked labeled. It is retried by a later finalizer of
    the same task (files appended with ``existing_task_id``) or by the
    reconciler, and a success there clears the warning. Every write is idempotent, so running again is safe.

    A file that is still unlabeled when the task finishes, or whose worker is
    lost first, is finished later by ``membership_ledger.reconcile_pending``
    from the intent saved when the task was created.
    """
    from services import membership_ledger

    files = list(upload_task.file_tasks.values())
    # Under the lock removals take, so one made while the task ran is seen here
    # and one made from now on runs after the labels are on.
    async with membership_lock(user_id):
        await membership_ledger.forget_removed_filters(ft for ft in files if _wants_membership(ft))
        await apply_labels_to_files(files, user_id, upload_task.task_id, lock_held=True)


async def apply_labels_to_files(
    file_tasks: list[FileTask], user_id: str | None, task_id: str, *, lock_held: bool = False
) -> None:
    """The work of :func:`apply_collection_labels`, on a list of files.

    ``lock_held``: the caller holds ``membership_lock(user_id)`` around the call,
    so the label writes must not take it again.
    """
    for file_task in file_tasks:
        if file_task.collection_carry_over_failed:
            _warn(file_task)

    candidates = [ft for ft in file_tasks if _labelable(ft) or _skipped_by_filename(ft)]
    if not candidates:
        return
    for file_task in candidates:
        file_task.collection_index_unavailable = False

    from config.settings import clients, get_index_name

    os_client = clients.opensearch
    if os_client is None:
        logger.error("Cannot apply collection labels: OpenSearch client unavailable")
        for file_task in candidates:
            file_task.collection_index_unavailable = True
            _warn(file_task)
        return
    index_name = get_index_name()

    pending: list[FileTask] = []
    for file_task in candidates:
        if file_task.document_id:
            pending.append(file_task)
            continue
        try:
            document_id = await _find_own_document_id(
                os_client,
                index_name,
                file_task.filename or "",
                user_id,
                file_task.connector_file_id,
                file_task.connector_type,
            )
        except Exception as e:
            logger.error(
                "Failed to look up the document a duplicate file was skipped for",
                task_id=task_id,
                filename=file_task.filename,
                error=str(e),
            )
            file_task.collection_index_unavailable = _is_unavailable(e)
            document_id = None
        if document_id:
            file_task.document_id = document_id
            pending.append(file_task)
        else:
            _warn(file_task)
    if not pending:
        return

    filter_docs: dict[str, dict | None] = {}
    unavailable: set[str] = set()
    outage_filters: set[str] = set()  # of those, the ones that failed on an outage
    for filter_id in {fid for ft in pending for fid in ft.filter_ids}:
        try:
            filter_docs[filter_id] = await _load_filter(os_client, filter_id)
        except Exception as e:
            # Not the same as deleted: the file keeps a warning instead of
            # being marked applied.
            logger.error(
                "Failed to load knowledge filter for collection labels",
                filter_id=filter_id,
                error=str(e),
            )
            filter_docs[filter_id] = None
            unavailable.add(filter_id)
            if _is_unavailable(e):
                outage_filters.add(filter_id)
            continue
        if filter_docs[filter_id] is None:
            logger.warning(
                "Knowledge filter no longer exists; skipping collection label",
                filter_id=filter_id,
                task_id=task_id,
            )

    # Files whose chunks were labeled, with the live filters they belong to. A
    # file is marked applied only once each of those filters has its condition.
    labeled_files: list[tuple[FileTask, list[str]]] = []
    labeled_filters: set[str] = set()
    for file_task in pending:
        live_ids = [fid for fid in file_task.filter_ids if filter_docs.get(fid) is not None]
        file_task.collection_filter_missing = any(
            filter_docs.get(fid) is None and fid not in unavailable for fid in file_task.filter_ids
        )
        if not live_ids:
            if unavailable.intersection(file_task.filter_ids):
                file_task.collection_index_unavailable = bool(
                    outage_filters.intersection(file_task.filter_ids)
                )
                _warn(file_task)
            else:
                file_task.collection_labels_applied = True
            continue
        labels = [collection_label(fid) for fid in live_ids]
        try:
            await _label_document_chunks(
                os_client,
                index_name,
                file_task.document_id,
                user_id,
                labels,
                file_task.ingest_run_id,
                connector_type=file_task.connector_type,
                lock_held=lock_held,
            )
        except Exception as e:
            logger.error(
                "Failed to apply collection labels",
                task_id=task_id,
                document_id=file_task.document_id,
                filter_ids=live_ids,
                error=str(e),
            )
            file_task.collection_index_unavailable = _is_unavailable(e)
            _warn(file_task)
            continue
        labeled_files.append((file_task, live_ids))
        labeled_filters.update(live_ids)

    failed_conditions: set[str] = set()
    deleted_filters: set[str] = set()
    for filter_id in labeled_filters:
        try:
            condition = await _ensure_filter_condition(os_client, filter_id)
            if condition == "scoped":
                failed_conditions.add(filter_id)
            elif condition == "missing":
                deleted_filters.add(filter_id)
        except Exception as e:
            failed_conditions.add(filter_id)
            if _is_unavailable(e):
                outage_filters.add(filter_id)
            logger.error(
                "Failed to add collection condition to knowledge filter",
                filter_id=filter_id,
                error=str(e),
            )

    for file_task, live_ids in labeled_files:
        if deleted_filters.intersection(live_ids):
            file_task.collection_filter_missing = True
        if failed_conditions.intersection(live_ids) or unavailable.intersection(
            file_task.filter_ids
        ):
            file_task.collection_index_unavailable = bool(
                outage_filters.intersection(file_task.filter_ids)
            )
            _warn(file_task)
            continue
        file_task.collection_labels_applied = True
        if isinstance(file_task.result, dict):
            file_task.result.pop("collection_warning", None)

    if labeled_filters:
        try:
            from services.search_cache import invalidate_corpus_caches

            invalidate_corpus_caches()
        except Exception:
            pass


class CollectionConditionError(RuntimeError):
    """Documents were added, but the filter's ``labels`` condition wasn't written.

    ``result`` holds the per-document outcome. Running the same request again
    is safe and finishes the job.
    """

    def __init__(self, filter_id: str, result: dict[str, list[str]]):
        super().__init__(f"Failed to add the collection condition to filter {filter_id}")
        self.filter_id = filter_id
        self.result = result


def _label_target(name: str | None, file_id: str | None) -> dict[str, str] | None:
    """One document. ``name`` and ``id`` are alternatives for that document, not a batch."""
    cleaned_name = name.strip() if isinstance(name, str) else ""
    cleaned_id = file_id.strip() if isinstance(file_id, str) else ""
    if not cleaned_name and not cleaned_id:
        return None
    target = {}
    if cleaned_name:
        target["name"] = cleaned_name
    if cleaned_id:
        target["id"] = cleaned_id
    return target


def _label_targets(
    filenames: list[str] | None,
    connector_file_ids: list[str] | None,
    documents: list[dict] | None,
) -> list[dict[str, str]]:
    """Documents to label. Each entry is one document, keyed by id or name.

    ``documents`` pairs a file's name with its connector id. The two lists are
    separate documents: a sync passes ids, or names, but not both for one file.
    """
    targets: list[dict[str, str]] = []
    if documents is not None:
        for document in documents:
            if not isinstance(document, dict):
                continue
            target = _label_target(document.get("name"), document.get("id"))
            if target is not None:
                targets.append(target)
        return targets
    for name in filenames or []:
        target = _label_target(name, None)
        if target is not None:
            targets.append(target)
    for file_id in connector_file_ids or []:
        target = _label_target(None, file_id)
        if target is not None:
            targets.append(target)
    return targets


_LABEL_ID_BATCH = 500
_ID_FIELDS = ("connector_file_id", "connector_file_id.keyword", "document_id")


def _ids_query(ids: list[str], user_id: str | None, connector_type: str | None = None) -> dict:
    """The caller's chunks whose connector file id or document id is in ``ids``.

    ``connector_type`` keeps an id that two connectors share (``bucket::key``)
    from matching the other connector's document.
    """
    filters: list[dict] = [
        {
            "bool": {
                "should": [{"terms": {field: ids}} for field in _ID_FIELDS],
                "minimum_should_match": 1,
            }
        },
        _owner_clause(user_id),
    ]
    if connector_type:
        filters.append({"term": {"connector_type": connector_type}})
    return {"bool": {"filter": filters}}


def _is_text_field_agg_error(error: Exception) -> bool:
    message = str(error)
    return "Text fields are not optimised" in message or "fielddata" in message


def _require_complete_search(response) -> dict:
    """A lookup that missed a shard is a failure, not proof the document is absent."""
    shards = (response or {}).get("_shards") or {}
    if shards.get("failed"):
        raise RuntimeError("OpenSearch shard failures during knowledge filter lookup")
    return response or {}


async def _owned_ids(
    os_client,
    index_name: str,
    ids: list[str],
    user_id: str | None,
    connector_type: str | None = None,
    *,
    lacking_labels: list[str] | None = None,
) -> set[str]:
    """Which of ``ids`` have a chunk matching :func:`_ids_query`.

    With ``lacking_labels``, only chunks missing at least one of those count.

    The aggregations are limited to the requested values with ``include``, so
    other ids on the same chunks can't crowd them out of the buckets.
    """

    query = _ids_query(ids, user_id, connector_type)
    if lacking_labels:
        lacks = [{"bool": {"must_not": {"term": {LABELS_FIELD: x}}}} for x in lacking_labels]
        query["bool"]["filter"].append({"bool": {"should": lacks, "minimum_should_match": 1}})

    def body(connector_field: str) -> dict:
        return {
            "size": 0,
            "query": query,
            "aggs": {
                "connector_ids": {
                    "terms": {"field": connector_field, "size": len(ids), "include": ids}
                },
                "document_ids": {
                    "terms": {"field": "document_id", "size": len(ids), "include": ids}
                },
            },
        }

    try:
        response = await os_client.search(index=index_name, body=body("connector_file_id"))
    except Exception as error:
        # Indices that predate the keyword mapping hold connector_file_id as text.
        if not _is_text_field_agg_error(error):
            raise
        response = await os_client.search(index=index_name, body=body("connector_file_id.keyword"))
    response = _require_complete_search(response)
    found: set[str] = set()
    aggregations = response.get("aggregations") or {}
    for name in ("connector_ids", "document_ids"):
        for bucket in (aggregations.get(name) or {}).get("buckets") or []:
            if bucket.get("key") in ids:
                found.add(bucket["key"])
    return found


async def _label_present(
    os_client,
    index_name: str,
    query: dict,
    keys: list[str],
    filter_ids: list[str],
    result: dict[str, list[str]],
    joined: set[str],
    user_id: str | None,
    confirm: Callable[[], Awaitable[set[str]]],
) -> bool:
    """Label every document in ``keys`` with one write per filter.

    Returns whether chunks may have changed. A miss or a write error marks
    every key failed: the lookup already found them, so a miss is a gap.
    ``confirm`` re-reads which keys still match after the write. An aggregate
    match is not enough: one target can disappear while another still matches.
    """
    changed_any = False
    for filter_id in filter_ids:
        try:
            matched, changed = await _update_chunk_labels(
                os_client,
                index_name,
                query,
                _ADD_LABELS_SCRIPT,
                [collection_label(filter_id)],
                user_id,
            )
        except ChunkLabelError as error:
            result["failed"].extend(keys)
            if error.changed:
                joined.add(filter_id)
            return True
        if not matched:
            # Found a moment ago; deleted since. Not proof the label landed.
            result["failed"].extend(keys)
            return changed_any
        changed_any = changed_any or bool(changed)
        joined.add(filter_id)
    try:
        still = await confirm()
    except Exception as error:
        logger.error(
            "Failed to confirm which documents received collection labels",
            error_type=type(error).__name__,
        )
        result["failed"].extend(keys)
        return True
    missed = [key for key in keys if key not in still]
    kept = [key for key in keys if key in still]
    if missed:
        result["failed"].extend(missed)
    if kept:
        result["updated" if changed_any else "unchanged"].extend(kept)
    return changed_any


async def _label_id_batch(
    os_client,
    index_name: str,
    batch: list[str],
    user_id: str | None,
    filter_ids: list[str],
    result: dict[str, list[str]],
    joined: set[str],
    connector_type: str | None = None,
) -> bool:
    """Label one batch of id-only targets. Returns whether chunks may have changed."""
    try:
        owned = await _owned_ids(os_client, index_name, batch, user_id, connector_type)
    except Exception as error:
        logger.error(
            "Failed to look up indexed documents for knowledge filters",
            error_type=type(error).__name__,
        )
        result["failed"].extend(batch)
        return False
    result["not_found"].extend(file_id for file_id in batch if file_id not in owned)
    present = [file_id for file_id in batch if file_id in owned]
    if not present:
        return False

    async def confirm() -> set[str]:
        return await _owned_ids(os_client, index_name, present, user_id, connector_type)

    return await _label_present(
        os_client,
        index_name,
        _ids_query(present, user_id, connector_type),
        present,
        filter_ids,
        result,
        joined,
        user_id,
        confirm,
    )


def _target_key(target: dict[str, str]) -> str:
    return target.get("id") or target["name"]


def _filename_aliases(name: str) -> list[str]:
    from utils.file_utils import get_filename_aliases

    return list(dict.fromkeys(get_filename_aliases(name) or [name]))


def _documents_query(
    ids: list[str],
    filenames: list[str],
    user_id: str | None,
    connector_type: str | None = None,
) -> dict:
    """The caller's chunks matching any of these connector ids or filenames.

    Filename matches stay cross-source. An id match is limited to
    ``connector_type`` when one is given, so a shared ``bucket::key`` id
    cannot label another connector's document.
    """
    should: list[dict] = []
    if filenames:
        should.append({"terms": {"filename": filenames}})
    if ids:
        id_terms = [{"terms": {field: ids}} for field in _ID_FIELDS]
        if connector_type:
            should.append(
                {
                    "bool": {
                        "filter": [
                            {
                                "bool": {
                                    "should": id_terms,
                                    "minimum_should_match": 1,
                                }
                            },
                            {"term": {"connector_type": connector_type}},
                        ]
                    }
                }
            )
        else:
            should.extend(id_terms)
    return {
        "bool": {
            "filter": [
                {"bool": {"should": should, "minimum_should_match": 1}},
                _owner_clause(user_id),
            ]
        }
    }


async def _owned_filenames(
    os_client, index_name: str, names: list[str], user_id: str | None
) -> set[str]:
    """Which of ``names`` have a chunk the caller owns."""
    response = _require_complete_search(
        await os_client.search(
            index=index_name,
            body={
                "size": 0,
                "query": {
                    "bool": {"filter": [{"terms": {"filename": names}}, _owner_clause(user_id)]}
                },
                "aggs": {
                    "filenames": {
                        "terms": {"field": "filename", "size": len(names), "include": names}
                    }
                },
            },
        )
    )
    found: set[str] = set()
    buckets = (response.get("aggregations") or {}).get("filenames", {}).get("buckets") or []
    for bucket in buckets:
        if bucket.get("key") in names:
            found.add(bucket["key"])
    return found


async def _label_named_batch(
    os_client,
    index_name: str,
    batch: list[dict[str, str]],
    user_id: str | None,
    filter_ids: list[str],
    result: dict[str, list[str]],
    joined: set[str],
    connector_type: str | None = None,
) -> bool:
    """Label targets that carry a filename. A name and an id are alternatives.

    One lookup of the ids, one of the filenames, then one write per filter.
    A target is present when either alternative is owned.
    """
    unique: list[dict[str, str]] = []
    seen: set[str] = set()
    for target in batch:
        key = _target_key(target)
        if key in seen:
            continue
        seen.add(key)
        unique.append(target)
    aliases = {_target_key(target): _filename_aliases(target["name"]) for target in unique}
    ids = [target["id"] for target in unique if "id" in target]
    names = list(dict.fromkeys(name for group in aliases.values() for name in group))
    try:
        owned_ids = (
            await _owned_ids(os_client, index_name, ids, user_id, connector_type) if ids else set()
        )
        owned_names = (
            await _owned_filenames(os_client, index_name, names, user_id) if names else set()
        )
    except Exception as error:
        logger.error(
            "Failed to look up indexed documents for knowledge filters",
            error_type=type(error).__name__,
        )
        result["failed"].extend(_target_key(target) for target in unique)
        return False
    present: list[str] = []
    present_ids: list[str] = []
    present_names: list[str] = []
    matched_by_id: set[str] = set()
    matched_by_name: set[str] = set()
    for target in unique:
        key = _target_key(target)
        id_hit = "id" in target and target["id"] in owned_ids
        owned_aliases = [alias for alias in aliases[key] if alias in owned_names]
        id_supplied = "id" in target and bool(target.get("id"))
        if id_hit:
            # The id is this document. Adding its filename aliases would also
            # label other documents the caller owns under those names.
            present.append(key)
            present_ids.append(target["id"])
            matched_by_id.add(key)
        elif owned_aliases and not (connector_type and id_supplied):
            # A connector id that missed is not this file. The caller's name
            # can match an upload or another connector, so it is not a fallback
            # target for a connector sync.
            present.append(key)
            present_names.extend(owned_aliases)
            matched_by_name.add(key)
        else:
            result["not_found"].append(key)
    if not present:
        return False
    present_set = set(present)

    async def confirm() -> set[str]:
        still_ids = (
            await _owned_ids(os_client, index_name, present_ids, user_id, connector_type)
            if present_ids
            else set()
        )
        still_names = (
            await _owned_filenames(os_client, index_name, present_names, user_id)
            if present_names
            else set()
        )
        kept: set[str] = set()
        for target in unique:
            key = _target_key(target)
            if key not in present_set:
                continue
            if key in matched_by_id and target.get("id") in still_ids:
                kept.add(key)
            elif key in matched_by_name and any(alias in still_names for alias in aliases[key]):
                kept.add(key)
        return kept

    return await _label_present(
        os_client,
        index_name,
        _documents_query(
            list(dict.fromkeys(present_ids)),
            list(dict.fromkeys(present_names)),
            user_id,
            connector_type,
        ),
        present,
        filter_ids,
        result,
        joined,
        user_id,
        confirm,
    )


async def label_indexed_documents(
    filter_ids: list[str],
    user_id: str | None,
    *,
    filenames: list[str] | None = None,
    connector_file_ids: list[str] | None = None,
    documents: list[dict] | None = None,
    connector_type: str | None = None,
) -> dict[str, list[str]]:
    """Add already-indexed documents to ``filter_ids`` without starting an ingest.

    Each filename, connector file id, or ``documents`` entry is one document.
    A document entry's name and id are alternatives for that same file, so a
    sync can match the indexed filename or the connector id without treating
    every name and every id as one pool.

    Returns the same lists as :func:`update_filter_documents`: ``updated``,
    ``unchanged``, ``not_found`` and ``failed``. A document is ``not_found``
    when none of the caller's chunks match it, even if another document in the
    batch did. Raises ``CollectionConditionError`` when a filter's ``labels``
    condition cannot be written after a document joined. Safe to retry.

    Every target is looked up and written in batches of a few hundred, whether
    it is named by connector id, by filename, or by both. ``updated`` vs
    ``unchanged`` is decided per batch. A name and an id on the same target
    are alternatives: the target is present when either one is owned.
    """
    targets = _label_targets(filenames, connector_file_ids, documents)
    result: dict[str, list[str]] = {
        "updated": [],
        "unchanged": [],
        "not_found": [],
        "failed": [],
    }
    if not filter_ids or not targets:
        return result

    from config.settings import clients, get_index_name

    os_client = clients.opensearch
    if os_client is None:
        raise RuntimeError("OpenSearch client unavailable")
    index_name = get_index_name()
    joined: set[str] = set()
    wrote = False
    id_only = list(dict.fromkeys(t["id"] for t in targets if set(t) == {"id"}))
    named = [t for t in targets if "name" in t]
    try:
        for start in range(0, len(id_only), _LABEL_ID_BATCH):
            batch = id_only[start : start + _LABEL_ID_BATCH]
            wrote = (
                await _label_id_batch(
                    os_client,
                    index_name,
                    batch,
                    user_id,
                    filter_ids,
                    result,
                    joined,
                    connector_type,
                )
                or wrote
            )
        for start in range(0, len(named), _LABEL_ID_BATCH):
            wrote = (
                await _label_named_batch(
                    os_client,
                    index_name,
                    named[start : start + _LABEL_ID_BATCH],
                    user_id,
                    filter_ids,
                    result,
                    joined,
                    connector_type,
                )
                or wrote
            )

        condition_failures: list[str] = []
        for filter_id in filter_ids:
            if filter_id not in joined:
                continue
            condition = await _ensure_filter_condition(os_client, filter_id)
            wrote = wrote or condition == "written"
            if condition in ("missing", "scoped"):
                condition_failures.append(filter_id)
        if condition_failures:
            raise CollectionConditionError(condition_failures[0], result)
    finally:
        if wrote:
            try:
                from services.search_cache import invalidate_corpus_caches

                invalidate_corpus_caches()
            except Exception:
                pass
    return result


async def update_filter_documents(
    filter_id: str, action: str, documents: Iterable[str], user_id: str | None
) -> dict[str, list[str]]:
    """Add documents to a filter, or remove them, by document ID or filename.

    Only the caller's own chunks change. Access to the filter is checked by the
    caller of this function. Each entry lands in one list of the result:

    * ``updated``: at least one chunk changed.
    * ``unchanged``: matched, but already in the requested state (a repeated
      add, or a remove of a document that isn't a member).
    * ``not_found``: none of the caller's chunks match.
    * ``failed``: the write errored or stayed conflicted; retrying is safe.

    Adding writes the filter's ``labels`` condition once a document joins.
    Removing leaves the condition in place, so a filter whose last member is
    removed matches nothing rather than every document. Raises
    ``CollectionConditionError`` if the condition can't be written.
    """
    if action not in FILTER_DOCUMENT_ACTIONS:
        raise ValueError(f"Unknown action {action!r}")

    from config.settings import clients, get_index_name

    os_client = clients.opensearch
    if os_client is None:
        raise RuntimeError("OpenSearch client unavailable")
    index_name = get_index_name()
    script = _ADD_LABELS_SCRIPT if action == "add" else _REMOVE_LABELS_SCRIPT
    labels = [collection_label(filter_id)]

    result: dict[str, list[str]] = {"updated": [], "unchanged": [], "not_found": [], "failed": []}
    identifiers = normalize_filter_ids(list(documents))

    async def write(identifier: str, *, lock_held: bool = False) -> tuple[int, int]:
        # Only the documents the identifier names, each within its own
        # connector: two connectors can share an ID or a filename.
        named = await documents_named(identifier, user_id)
        if not named:
            return 0, 0
        if document_id_is_shared(identifier, named):
            raise RuntimeError("Document id matches more than one connector")
        return await _update_chunk_labels(
            os_client,
            index_name,
            documents_query(named, user_id),
            script,
            labels,
            user_id,
            lock_held=lock_held,
        )

    async def remove(identifier: str) -> tuple[int, int]:
        # An add still owed for this document is retired only once its label is
        # off, so a removal that fails or is cut short leaves the add owed.
        # Recovery takes the same lock, so it cannot replay the add in between.
        from services import membership_ledger

        async with membership_lock(user_id):
            owed = await membership_ledger.pending_adds(user_id, filter_id, identifier)
            counts = await write(identifier, lock_held=True)
            await membership_ledger.retire_adds(filter_id, owed)
        return counts

    # Whether any chunk carries the label now (so the filter needs its
    # condition), and whether any chunk may have changed (so caches are stale).
    joined = False
    wrote = False
    for identifier in identifiers:
        try:
            matched, changed = await (write if action == "add" else remove)(identifier)
        except Exception as e:
            logger.error(
                "Failed to update filter membership",
                filter_id=filter_id,
                action=action,
                document=identifier,
                error=str(e),
            )
            result["failed"].append(identifier)
            # Some chunks may have been written before the error. Only a
            # known partial write counts as joined: writing the condition for
            # nothing would turn an unscoped filter into an empty collection.
            partial = e.changed if isinstance(e, ChunkLabelError) else 0
            joined = joined or partial > 0
            wrote = True
            continue
        if not matched:
            result["not_found"].append(identifier)
        elif changed:
            result["updated"].append(identifier)
            wrote = True
        else:
            result["unchanged"].append(identifier)
        joined = joined or bool(matched)

    try:
        if action == "add" and joined:
            # Also on a repeated add: it repairs a condition an earlier call
            # failed to write. A no-op when the condition is already there.
            try:
                condition = await _ensure_filter_condition(os_client, filter_id)
            except Exception as e:
                logger.error(
                    "Failed to add collection condition to knowledge filter",
                    filter_id=filter_id,
                    error=str(e),
                )
                raise CollectionConditionError(filter_id, result) from e
            # A repaired condition changes what the filter matches.
            wrote = wrote or condition == "written"
            if condition in ("missing", "scoped"):
                # Since the access check it was deleted (or is mid-PUT, which
                # deletes and recreates it, so it may come back without the
                # condition), or it gained another condition. A retry gets a
                # clear 404 or 400, or finishes the job.
                raise CollectionConditionError(filter_id, result)
    finally:
        if wrote:
            try:
                from services.search_cache import invalidate_corpus_caches

                invalidate_corpus_caches()
            except Exception:
                pass
    return result
