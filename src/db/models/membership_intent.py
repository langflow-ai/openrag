"""Durable record of knowledge-filter membership a file was ingested to join.

Filter membership is written after OpenSearch has indexed the content, by the
backend process that ran the ingest. That process owns the task in memory, so
if it is lost before it finishes, the task and the remaining filter intent
disappear while the indexed chunks (and possibly some labels) survive. One row
per (task, file) keeps the intent and its outcome outside the process, so a
reconciler can finish the work later.

``user_id`` is intentionally NOT a foreign key, matching ``failed_ingestion``:
this is bookkeeping and must never make a user deletion fail.
"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, Text, UniqueConstraint
from sqlmodel import Column, Field, SQLModel

STATE_PENDING = "pending"
STATE_APPLIED = "applied"
# Nothing left to finish: the file failed or was cancelled, no document could be
# identified, or the retry budget is spent. The row stays for visibility.
STATE_ABANDONED = "abandoned"


class MembershipIntent(SQLModel, table=True):
    __tablename__ = "collection_membership_intent"
    __table_args__ = (
        UniqueConstraint("task_id", "file_key", name="uq_membership_intent_task_file"),
    )

    id: str = Field(primary_key=True, max_length=32)
    user_id: str = Field(max_length=64, index=True)
    task_id: str = Field(max_length=64, index=True)
    # ``FileTask.file_path``: the key of the file inside its task.
    file_key: str = Field(max_length=1100)
    # JSON list of the saved knowledge filter ids the file is to join.
    filter_ids: str = Field(sa_column=Column("filter_ids", Text, nullable=False))
    # JSON list of filter ids removed after this row was created. A later
    # checkpoint must not put them back from the in-memory file task.
    removed_filter_ids: str = Field(
        default="[]", sa_column=Column("removed_filter_ids", Text, nullable=False)
    )
    state: str = Field(default=STATE_PENDING, max_length=16, index=True)
    # Identity of the document, filled in as it becomes known. A connector file
    # is identified by its source id; a plain upload only by ``document_id``.
    connector_type: str | None = Field(default=None, max_length=64)
    connector_file_id: str | None = Field(default=None, max_length=1100)
    document_id: str | None = Field(default=None, max_length=1100)
    # Generation the task wrote. Recovery labels only this generation.
    ingest_run_id: str | None = Field(default=None, max_length=1200)
    # True only after the file finished indexing. A checkpoint can save
    # ``document_id`` while chunks are still being written.
    ingest_complete: bool = Field(default=False)
    filename: str | None = Field(default=None, max_length=512)
    attempt_count: int = Field(default=0)
    last_error: str | None = Field(
        default=None, sa_column=Column("last_error", Text, nullable=True)
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_type=DateTime(timezone=True)
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_type=DateTime(timezone=True), index=True
    )
