"""Async CRUD over the ``collection_membership_intent`` table."""

import json
import uuid
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import CursorResult, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from db.models import MembershipIntent
from db.models.membership_intent import STATE_ABANDONED, STATE_APPLIED, STATE_PENDING

_MAX_ERROR_CHARS = 2000

# Columns a caller may change through ``update``.
_UPDATABLE = frozenset(
    {
        "filter_ids",
        "connector_type",
        "connector_file_id",
        "document_id",
        "ingest_run_id",
        "ingest_complete",
        "filename",
        "last_error",
    }
)


def _dump_filter_ids(filter_ids: Iterable[str]) -> str:
    return json.dumps(list(dict.fromkeys(filter_ids)))


def load_filter_ids(row: MembershipIntent) -> list[str]:
    try:
        value = json.loads(row.filter_ids)
    except ValueError:
        return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def load_removed_filter_ids(row: MembershipIntent) -> list[str]:
    try:
        value = json.loads(row.removed_filter_ids or "[]")
    except ValueError:
        return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


class MembershipIntentRepo:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_key(self, task_id: str, file_key: str) -> MembershipIntent | None:
        result = await self.session.execute(
            select(MembershipIntent).where(
                col(MembershipIntent.task_id) == task_id,
                col(MembershipIntent.file_key) == file_key,
            )
        )
        return result.scalar_one_or_none()

    async def record(
        self,
        user_id: str,
        task_id: str,
        file_key: str,
        filter_ids: Iterable[str],
        *,
        filename: str | None = None,
        connector_type: str | None = None,
        connector_file_id: str | None = None,
    ) -> MembershipIntent:
        """Record that this file is to join ``filter_ids``.

        A second call for the same (task, file), as when a failed file is retried
        or a file is appended to a task, keeps the filters already recorded,
        adds the new ones, and reopens the row.
        """
        now = datetime.now(UTC)
        existing = await self.get_by_key(task_id, file_key)
        if existing is None:
            row = MembershipIntent(
                id=uuid.uuid4().hex,
                user_id=user_id,
                task_id=task_id,
                file_key=file_key,
                filter_ids=_dump_filter_ids(filter_ids),
                removed_filter_ids="[]",
                state=STATE_PENDING,
                filename=filename,
                connector_type=connector_type,
                connector_file_id=connector_file_id,
                created_at=now,
                updated_at=now,
            )
            self.session.add(row)
            await self.session.flush()
            return row
        requested = list(filter_ids)
        removed = [fid for fid in load_removed_filter_ids(existing) if fid not in requested]
        existing.removed_filter_ids = _dump_filter_ids(removed)
        existing.filter_ids = _dump_filter_ids(
            [fid for fid in [*load_filter_ids(existing), *requested] if fid not in removed]
        )
        existing.state = STATE_PENDING
        existing.attempt_count = 0
        existing.last_error = None
        existing.filename = filename or existing.filename
        existing.connector_type = connector_type or existing.connector_type
        existing.connector_file_id = connector_file_id or existing.connector_file_id
        existing.ingest_complete = False
        existing.updated_at = now
        self.session.add(existing)
        await self.session.flush()
        return existing

    async def update(self, intent_id: str, **fields) -> MembershipIntent | None:
        """Set known columns. ``None`` leaves a column as it was."""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"Cannot update {sorted(unknown)}")
        row = await self.session.get(MembershipIntent, intent_id)
        if row is None:
            return None
        for name, value in fields.items():
            if value is None:
                continue
            if name == "filter_ids":
                removed = set(load_removed_filter_ids(row))
                value = _dump_filter_ids(
                    [fid for fid in [*load_filter_ids(row), *value] if fid not in removed]
                )
            elif name == "last_error":
                value = value[:_MAX_ERROR_CHARS]
            setattr(row, name, value)
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()
        return row

    async def mark_applied(self, intent_id: str) -> None:
        row = await self.session.get(MembershipIntent, intent_id)
        if row is None:
            return
        row.state = STATE_APPLIED
        row.last_error = None
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()

    async def reopen(self, intent_id: str) -> None:
        """Make an abandoned or applied row pending again, for a retried file."""
        row = await self.session.get(MembershipIntent, intent_id)
        if row is None:
            return
        row.state = STATE_PENDING
        row.attempt_count = 0
        row.last_error = None
        # The failed attempt's document and generation are not the retry's.
        row.document_id = None
        row.ingest_run_id = None
        row.ingest_complete = False
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()

    async def list_pending_adds(self, user_id: str, filter_id: str) -> list[MembershipIntent]:
        """The user's pending rows that still owe a file to ``filter_id``."""
        result = await self.session.execute(
            select(MembershipIntent).where(
                col(MembershipIntent.state) == STATE_PENDING,
                col(MembershipIntent.user_id) == user_id,
            )
        )
        return [row for row in result.scalars().all() if filter_id in load_filter_ids(row)]

    async def drop_filter(self, intent_ids: Collection[str], filter_id: str) -> None:
        """Take ``filter_id`` out of these pending rows.

        A row left with no filters is abandoned.
        """
        for row in await self.list_pending_by_ids(intent_ids):
            remaining = [fid for fid in load_filter_ids(row) if fid != filter_id]
            row.filter_ids = _dump_filter_ids(remaining)
            row.removed_filter_ids = _dump_filter_ids([*load_removed_filter_ids(row), filter_id])
            if not remaining:
                row.state = STATE_ABANDONED
                row.last_error = "Removed from the filter before it was added"
            row.updated_at = datetime.now(UTC)
            self.session.add(row)
        await self.session.flush()

    async def mark_abandoned(self, intent_id: str, reason: str | None = None) -> None:
        row = await self.session.get(MembershipIntent, intent_id)
        if row is None:
            return
        row.state = STATE_ABANDONED
        if reason:
            row.last_error = reason[:_MAX_ERROR_CHARS]
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()

    async def record_attempt(self, intent_id: str, error: str | None) -> MembershipIntent | None:
        """Count one unsuccessful pass and keep the row pending."""
        row = await self.session.get(MembershipIntent, intent_id)
        if row is None:
            return None
        row.attempt_count += 1
        row.last_error = error[:_MAX_ERROR_CHARS] if error else error
        row.updated_at = datetime.now(UTC)
        self.session.add(row)
        await self.session.flush()
        return row

    async def list_pending(
        self,
        *,
        exclude_task_ids: Collection[str] = (),
        user_id: str | None = None,
        idle_for: timedelta | None = None,
        limit: int = 500,
    ) -> list[MembershipIntent]:
        """Pending rows, oldest first.

        ``exclude_task_ids`` are tasks a live process still owns. ``idle_for``
        leaves out rows touched more recently than that, so a row written a
        moment ago by a task that is only now registering is not picked up.
        """
        stmt = select(MembershipIntent).where(col(MembershipIntent.state) == STATE_PENDING)
        if exclude_task_ids:
            stmt = stmt.where(col(MembershipIntent.task_id).not_in(list(exclude_task_ids)))
        if user_id is not None:
            stmt = stmt.where(col(MembershipIntent.user_id) == user_id)
        if idle_for is not None:
            stmt = stmt.where(col(MembershipIntent.updated_at) < datetime.now(UTC) - idle_for)
        stmt = stmt.order_by(col(MembershipIntent.created_at)).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_pending_by_ids(self, intent_ids: Collection[str]) -> list[MembershipIntent]:
        """The rows among ``intent_ids`` that are still pending, as stored now."""
        if not intent_ids:
            return []
        result = await self.session.execute(
            select(MembershipIntent).where(
                col(MembershipIntent.id).in_(list(intent_ids)),
                col(MembershipIntent.state) == STATE_PENDING,
            )
        )
        return list(result.scalars().all())

    async def list_for_task(self, task_id: str) -> list[MembershipIntent]:
        result = await self.session.execute(
            select(MembershipIntent).where(col(MembershipIntent.task_id) == task_id)
        )
        return list(result.scalars().all())

    async def prune_finished(self, older_than: timedelta) -> int:
        """Delete applied and abandoned rows not touched for ``older_than``."""
        result = cast(
            CursorResult,
            await self.session.execute(
                delete(MembershipIntent).where(
                    col(MembershipIntent.state).in_([STATE_APPLIED, STATE_ABANDONED]),
                    col(MembershipIntent.updated_at) < datetime.now(UTC) - older_than,
                )
            ),
        )
        await self.session.flush()
        return result.rowcount or 0
