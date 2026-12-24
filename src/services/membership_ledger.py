"""Keep filter membership intent outside the process that ingests the file.

Membership is written only after OpenSearch has indexed a file, by the backend
that owns the task in memory. If that process is lost first, the task and its
remaining filter intent go with it, while indexed content and any partial
labels stay behind. This module persists the intent when the task is created,
keeps it current as the document becomes known, and records the outcome. A
reconciler finishes what a lost process left (:func:`reconcile_pending`).

Lifecycle of a row (``db.models.membership_intent``):

* ``pending``   — recorded when the task is created. Stays pending until every
  requested filter has been written, or until it is given up on.
* ``applied``   — every requested filter was written to the file's chunks.
* ``abandoned`` — nothing left to finish: the file failed or was cancelled, no
  document could be identified, or the retry budget is spent.

:func:`record_intents` fails the request when the intent cannot be saved: a
request for membership that nothing remembers must not be accepted. The other
writes are best effort, because by then the intent exists and recovery can
still resolve the file from what is stored.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import timedelta

from db.models.membership_intent import STATE_APPLIED, MembershipIntent
from db.repositories.membership_intent_repo import (
    MembershipIntentRepo,
    load_filter_ids,
    load_removed_filter_ids,
)
from models.tasks import FileTask, TaskStatus, UploadTask
from utils.logging_config import get_logger

logger = get_logger(__name__)

# A row touched this recently is left alone: its task may be about to register.
_RECONCILE_IDLE = timedelta(seconds=60)
_RETAIN_FINISHED = timedelta(days=7)
_RECONCILE_BATCH = 500
# Rows finished per hold of an owner's membership lock, so a long pass does not
# keep that owner's ingests and removals waiting.
_RECONCILE_LOCK_BATCH = 25
_ANONYMOUS = "anonymous"


class MembershipIntentError(RuntimeError):
    """The filter intent of an ingest could not be saved, so the ingest was not started."""


def _session_factory():
    from db import engine as db_engine

    if db_engine.SessionLocal is None:
        db_engine.init_engine()
    return db_engine.SessionLocal


async def record_intents(user_id: str, task_id: str, file_tasks: Iterable[FileTask]) -> None:
    """Save the filter intent of every file that asked for filters.

    Raises :class:`MembershipIntentError` when it cannot be saved. Nothing has
    been started yet at that point, so the caller can fail the request cleanly.
    """
    requested = [ft for ft in file_tasks if ft.filter_ids]
    if not requested:
        return
    try:
        async with _session_factory()() as session:
            repo = MembershipIntentRepo(session)
            rows = [
                (
                    ft,
                    await repo.record(
                        user_id,
                        task_id,
                        ft.file_path,
                        ft.filter_ids,
                        filename=ft.filename,
                        connector_type=ft.connector_type,
                        connector_file_id=ft.connector_file_id,
                    ),
                )
                for ft in requested
            ]
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not save knowledge filter membership intent",
            task_id=task_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise MembershipIntentError(
            "The request to add documents to knowledge filters could not be saved"
        ) from exc
    for ft, row in rows:
        ft.membership_intent_id = row.id


async def checkpoint(file_task: FileTask, user_id: str | None = None) -> bool:
    """Persist what is now known about a file: its filters and the document.

    Called when a replace has merged in earlier memberships and when a file
    finishes, so the stored row names the document whose chunks the task wrote.
    A file whose filters only arose from a replace has no row yet; one is
    created here, which needs the file's ``task_id``.

    Returns False when the write failed or could not be made (logged, never
    raised).
    """
    indexed = file_task.status in (TaskStatus.COMPLETED, TaskStatus.SKIPPED)
    run_id = file_task.ingest_run_id or (None if indexed else file_task.reserved_run_id)
    try:
        async with _session_factory()() as session:
            repo = MembershipIntentRepo(session)
            if not file_task.membership_intent_id:
                if not file_task.filter_ids:
                    return True
                if not file_task.task_id:
                    # Not part of a task, so no finalizer exists that could be lost.
                    return True
                row = await repo.record(
                    user_id or _ANONYMOUS,
                    file_task.task_id,
                    file_task.file_path,
                    file_task.filter_ids,
                    filename=file_task.filename,
                    connector_type=file_task.connector_type,
                    connector_file_id=file_task.connector_file_id,
                )
                file_task.membership_intent_id = row.id
            row = await repo.update(
                file_task.membership_intent_id,
                filter_ids=list(file_task.filter_ids),
                connector_type=file_task.connector_type,
                connector_file_id=file_task.connector_file_id,
                document_id=file_task.document_id,
                ingest_run_id=run_id,
                ingest_complete=True if indexed else None,
                filename=file_task.filename,
            )
            if row is not None and indexed and run_id is None:
                # Finished without publishing the reserved generation (skipped or
                # unchanged): the document that is indexed is the one to label.
                row.ingest_run_id = None
            if file_task.status == TaskStatus.FAILED:
                # Failed, or cut short by a cancel or shutdown: not ingested
                # whole, so there is nothing to label. A retry reopens the row.
                await repo.mark_abandoned(
                    file_task.membership_intent_id, file_task.error or "The file was not ingested"
                )
            await session.commit()
        return row is not None
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not update knowledge filter membership intent",
            intent_id=file_task.membership_intent_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False


async def reserve_generation(file_task: FileTask, user_id: str | None) -> None:
    """Save the file's filters and the generation it is about to be indexed under.

    Called before the file's old chunks are deleted, so nothing after the delete
    depends on the database, and recovery never labels a later generation.
    Raises :class:`MembershipIntentError` when it cannot be saved.
    """
    if not file_task.filter_ids:
        return
    file_task.reserved_run_id = uuid.uuid4().hex
    if not await checkpoint(file_task, user_id):
        file_task.reserved_run_id = None
        raise MembershipIntentError(
            "The file's knowledge filters could not be saved, so it was not ingested"
        )


def _deleted_at_source(file_task: FileTask) -> bool:
    result = file_task.result if isinstance(file_task.result, dict) else {}
    return result.get("reason") == "deleted_at_source"


def _warning(file_task: FileTask) -> str:
    result = file_task.result if isinstance(file_task.result, dict) else {}
    return str(result.get("collection_warning") or "Filter membership was not written")


async def record_outcomes(upload_task: UploadTask) -> None:
    """Record, per file, how the task's membership pass ended.

    A file that is still in flight (another batch appended to the task) is left
    alone. Never raises; a row that is not updated stays pending, so the
    reconciler will look at it again.
    """
    files = [ft for ft in upload_task.file_tasks.values() if ft.membership_intent_id]
    if not files:
        return
    try:
        async with _session_factory()() as session:
            repo = MembershipIntentRepo(session)
            for ft in files:
                intent_id = ft.membership_intent_id
                assert intent_id is not None
                if ft.collection_labels_applied:
                    await repo.mark_applied(intent_id)
                elif ft.status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
                    await repo.mark_abandoned(intent_id, ft.error or "The file was not ingested")
                elif _deleted_at_source(ft):
                    # Removed from the index because it vanished at the source:
                    # no document exists to label.
                    await repo.mark_abandoned(intent_id, "The file no longer exists at the source")
                elif ft.status in (TaskStatus.COMPLETED, TaskStatus.SKIPPED):
                    if ft.collection_index_unavailable:
                        # OpenSearch, not the file, was the problem: stay
                        # pending without using up an attempt.
                        continue
                    await repo.record_attempt(intent_id, _warning(ft))
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not record knowledge filter membership outcomes",
            task_id=upload_task.task_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )


async def forget_removed_filters(file_tasks: Iterable[FileTask]) -> None:
    """Drop the filters a removal took these files out of while their task ran.

    The caller holds the owner's membership lock. A failed read is logged, not
    raised: labeling the task's files must not depend on it.
    """
    files = [ft for ft in file_tasks if ft.membership_intent_id]
    if not files:
        return
    try:
        async with _session_factory()() as session:
            for ft in files:
                row = await session.get(MembershipIntent, ft.membership_intent_id)
                removed = load_removed_filter_ids(row) if row is not None else []
                if removed:
                    ft.filter_ids = tuple(fid for fid in ft.filter_ids if fid not in removed)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not read removals made while a task ran",
            error_type=type(exc).__name__,
            error=str(exc),
        )


async def reopen(file_tasks: Iterable[FileTask]) -> None:
    """Take files back up for a retry: their intent is owed again.

    Raises :class:`MembershipIntentError` when that cannot be saved.
    """
    ids = [ft.membership_intent_id for ft in file_tasks if ft.membership_intent_id]
    if not ids:
        return
    try:
        async with _session_factory()() as session:
            repo = MembershipIntentRepo(session)
            for intent_id in ids:
                await repo.reopen(intent_id)
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not reopen knowledge filter membership intent for a retry",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise MembershipIntentError(
            "The files' knowledge filters could not be saved, so they were not retried"
        ) from exc


def _connector_agrees(row_type: str | None, chunk_type: str | None) -> bool:
    return row_type is None or chunk_type is None or row_type == chunk_type


def _row_is_document(row: MembershipIntent, document: dict) -> bool:
    """Whether a pending row is for this indexed document, connector included."""
    if not _connector_agrees(row.connector_type, document.get("connector_type")):
        return False
    if row.document_id is not None and row.document_id == document.get("document_id"):
        return True
    return row.connector_file_id is not None and row.connector_file_id == document.get(
        "connector_file_id"
    )


async def pending_adds(user_id: str | None, filter_id: str, identifier: str) -> list[str]:
    """Rows still owing ``filter_id`` to the document a removal names.

    ``identifier`` is a document id or a filename. A row may know the document
    only by its source id, so the documents are looked up in the index. Two
    connectors can share an id, so a row matches a document only within its own
    connector. A filename counts only when the removal named no document by id.
    """
    from services.collection_membership import document_id_is_shared, documents_named
    from utils.file_utils import get_filename_aliases

    async with _session_factory()() as session:
        rows = await MembershipIntentRepo(session).list_pending_adds(
            user_id or _ANONYMOUS, filter_id
        )
    if not rows:
        return []
    documents = await documents_named(identifier, user_id)
    if document_id_is_shared(identifier, documents):
        return []
    id_hit = any(document.get("document_id") == identifier for document in documents)
    names = set(get_filename_aliases(identifier) or [identifier])

    def names_row(row: MembershipIntent) -> bool:
        if any(_row_is_document(row, document) for document in documents):
            return True
        if row.document_id == identifier or row.connector_file_id == identifier:
            # A row that is not indexed yet is known only by these ids. When the
            # identifier already named a document, keep the row on that connector.
            if not documents:
                return True
            return any(
                _connector_agrees(row.connector_type, document.get("connector_type"))
                for document in documents
            )
        # A filename counts only when the caller named it, not when an ID happened
        # to resolve to a document that shares the name.
        return not id_hit and row.filename in names

    matched = [row for row in rows if names_row(row)]
    if not documents:
        connectors = {row.connector_type for row in matched if row.connector_type}
        if len(connectors) > 1:
            return []
    return [row.id for row in matched]


async def retire_adds(filter_id: str, intent_ids: Collection[str]) -> None:
    """A completed removal supersedes these adds, so recovery must not replay them."""
    if not intent_ids:
        return
    async with _session_factory()() as session:
        await MembershipIntentRepo(session).drop_filter(intent_ids, filter_id)
        await session.commit()


async def sync_retained_files(file_tasks: Iterable[FileTask]) -> None:
    """Copy a successful recovery onto the file tasks a finished process still holds.

    Task status reads ``collection_labels_applied`` from memory. Recovery writes
    the ledger and the index; without this, a retained task keeps reporting
    ``filters_applied: false``.
    """
    files = [
        ft
        for ft in file_tasks
        if ft.membership_intent_id and ft.filter_ids and not ft.collection_labels_applied
    ]
    if not files:
        return
    try:
        async with _session_factory()() as session:
            for ft in files:
                row = await session.get(MembershipIntent, ft.membership_intent_id)
                if row is None or row.state != STATE_APPLIED:
                    continue
                ft.collection_labels_applied = True
                ft.collection_filter_missing = False
                if isinstance(ft.result, dict) and "collection_warning" in ft.result:
                    result = dict(ft.result)
                    result.pop("collection_warning", None)
                    ft.result = result or None
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not update retained tasks after membership recovery",
            error_type=type(exc).__name__,
            error=str(exc),
        )


async def abandon(file_tasks: Iterable[FileTask], reason: str) -> None:
    """Give up on files the user cancelled; nothing is left to label."""
    ids = [ft.membership_intent_id for ft in file_tasks if ft.membership_intent_id]
    if not ids:
        return
    try:
        async with _session_factory()() as session:
            repo = MembershipIntentRepo(session)
            for intent_id in ids:
                await repo.mark_abandoned(intent_id, reason)
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not abandon knowledge filter membership intent",
            error_type=type(exc).__name__,
            error=str(exc),
        )


@dataclass
class ReconcileSummary:
    applied: int = 0
    retry_later: int = 0
    abandoned: int = 0
    pruned: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def examined(self) -> int:
        return self.applied + self.retry_later + self.abandoned


async def _reachable(os_client) -> bool:
    try:
        return bool(await os_client.ping())
    except Exception:  # noqa: BLE001
        return False


def _file_task_for(row: MembershipIntent) -> FileTask | None:
    """A file task describing what the row owes, or None when nothing can be done.

    With a document id the chunks are addressed directly (and only the stored
    generation, when one was recorded). Otherwise a connector file is looked up
    by its source id. A plain upload that never got a document id has no stable
    identity, and a filename can belong to a different document, so it is not
    guessed at.
    """
    if not row.document_id and not row.connector_file_id:
        return None

    def build(status: TaskStatus, document_id: str | None, run_id: str | None) -> FileTask:
        return FileTask(
            file_path=row.file_key,
            status=status,
            filename=row.filename,
            document_id=document_id,
            ingest_run_id=run_id,
            filter_ids=tuple(load_filter_ids(row)),
            connector_file_id=row.connector_file_id,
            connector_type=row.connector_type,
            membership_intent_id=row.id,
        )

    if row.document_id:
        return build(TaskStatus.COMPLETED, row.document_id, row.ingest_run_id)
    return build(TaskStatus.SKIPPED, None, row.ingest_run_id)


async def _reconcile_batch(
    owner: str,
    intent_ids: list[str],
    live_task_ids: Collection[str],
    summary: ReconcileSummary,
) -> None:
    """Finish one owner's rows, holding that owner's membership lock throughout."""
    from config.settings import clients, get_membership_max_attempts
    from services.collection_membership import apply_labels_to_files, membership_lock

    budget = get_membership_max_attempts()
    async with membership_lock(owner):
        async with _session_factory()() as session:
            rows = [
                row
                for row in await MembershipIntentRepo(session).list_pending_by_ids(intent_ids)
                if row.task_id not in live_task_ids
            ]

        entries: list[tuple[MembershipIntent, FileTask]] = []
        unidentifiable: list[str] = []
        unfinished: list[str] = []
        for row in rows:
            if row.document_id and not row.ingest_complete:
                unfinished.append(row.id)
                continue
            file_task = _file_task_for(row)
            if file_task is None:
                unidentifiable.append(row.id)
            else:
                entries.append((row, file_task))

        if entries:
            try:
                await apply_labels_to_files(
                    [file_task for _, file_task in entries],
                    owner,
                    f"membership-reconcile:{owner}",
                    lock_held=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Reconciling knowledge filter membership failed",
                    user_id=owner,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                summary.errors.append(str(exc))

        # A pass that failed because OpenSearch went away says nothing about the
        # rows, so it must not spend their retry budget.
        index_down = any(not ft.collection_labels_applied for _, ft in entries) and not (
            await _reachable(clients.opensearch)
        )
        try:
            async with _session_factory()() as session:
                repo = MembershipIntentRepo(session)
                for intent_id in unidentifiable:
                    await repo.mark_abandoned(
                        intent_id, "The ingest did not record which document it wrote"
                    )
                    summary.abandoned += 1
                # Saved identity without a finished ingest: do not label a
                # partial generation, and do not spend the retry budget.
                summary.retry_later += len(unfinished)
                for row, file_task in entries:
                    if file_task.collection_labels_applied:
                        await repo.mark_applied(row.id)
                        summary.applied += 1
                    elif index_down or file_task.collection_index_unavailable:
                        summary.retry_later += 1
                    else:
                        error = _warning(file_task)
                        updated = await repo.record_attempt(row.id, error)
                        if updated is not None and updated.attempt_count >= budget:
                            await repo.mark_abandoned(row.id, error)
                            summary.abandoned += 1
                        else:
                            summary.retry_later += 1
                await session.commit()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Could not record the outcome of reconciling knowledge filter membership",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            summary.errors.append(str(exc))


async def reconcile_pending(
    *,
    live_task_ids: Collection[str] = (),
    user_id: str | None = None,
    idle_for: timedelta = _RECONCILE_IDLE,
) -> ReconcileSummary:
    """Finish membership that a lost process left undone.

    Writes are the ones the task finalizer makes and are idempotent, so running
    this again, or alongside a late finalizer, is safe. ``live_task_ids`` names
    tasks this process still owns; they finish themselves. ``user_id`` limits
    the pass to one user's files.
    """
    from config.settings import clients

    summary = ReconcileSummary()
    if clients.opensearch is None or not await _reachable(clients.opensearch):
        # Not a failed attempt: the index is not reachable yet.
        return summary

    async with _session_factory()() as session:
        repo = MembershipIntentRepo(session)
        rows = await repo.list_pending(
            exclude_task_ids=live_task_ids,
            user_id=user_id,
            idle_for=idle_for,
            limit=_RECONCILE_BATCH,
        )

    # The read above only plans the pass. Each batch re-reads its rows after
    # taking the owner's membership lock, the lock every removal's label write
    # takes, so a removal that finished in between is seen and not undone.
    by_owner: dict[str, list[str]] = {}
    for row in rows:
        by_owner.setdefault(row.user_id, []).append(row.id)
    for owner, intent_ids in by_owner.items():
        for start in range(0, len(intent_ids), _RECONCILE_LOCK_BATCH):
            await _reconcile_batch(
                owner, intent_ids[start : start + _RECONCILE_LOCK_BATCH], live_task_ids, summary
            )

    try:
        async with _session_factory()() as session:
            summary.pruned = await MembershipIntentRepo(session).prune_finished(_RETAIN_FINISHED)
            await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Could not prune finished knowledge filter membership rows",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        summary.errors.append(str(exc))

    if summary.examined or summary.errors:
        logger.info(
            "Reconciled knowledge filter membership",
            applied=summary.applied,
            retry_later=summary.retry_later,
            abandoned=summary.abandoned,
            pruned=summary.pruned,
        )
    return summary
