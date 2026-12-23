from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from models.processors import TaskProcessor


class TaskStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class TaskDeleteResult(Enum):
    """Outcome of a single-task delete attempt."""

    DELETED = "deleted"
    NOT_FOUND = "not_found"
    IN_PROGRESS = "in_progress"


class DoclingPhaseStatus(Enum):
    """Tracks the state of the Docling conversion sub-phase for a single file."""

    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESS = "success"
    FAILED = "failed"
    EXPIRED = "expired"


class IngestionPhase(Enum):
    """Tracks which phase of the two-phase ingestion pipeline a file is in.

    DOCLING: file has been submitted to Docling Serve and the backend is
        polling for conversion completion. Langflow has not been called.
    LANGFLOW: Docling conversion succeeded; Langflow ingestion flow is running.
    COMPLETE: Langflow ingestion finished and the document is indexed.
    """

    DOCLING = "docling"
    LANGFLOW = "langflow"
    COMPLETE = "complete"


@dataclass
class FileTask:
    file_path: str
    status: TaskStatus = TaskStatus.PENDING
    result: dict | None = None
    error: str | None = None
    retry_count: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    filename: str | None = None  # Original filename for display
    # Two-phase ingestion fields. Only meaningful for processors that submit
    # files to Docling Serve and then trigger Langflow (i.e. LangflowFileProcessor).
    docling_task_id: str | None = None
    docling_status: DoclingPhaseStatus = DoclingPhaseStatus.PENDING
    phase: IngestionPhase = IngestionPhase.DOCLING
    document_id: str | None = None
    # Generation written onto the chunks. The finalizer labels only this
    # generation, so a later sync of the same connector file is not stamped
    # with this task's filters.
    ingest_run_id: str | None = None
    # Generation saved to the ledger before the old chunks are deleted, for the
    # ingest to publish under (services.membership_ledger.reserve_generation).
    reserved_run_id: str | None = None
    # Saved knowledge filters this file joins once its task completes
    # (services.collection_membership).
    filter_ids: tuple[str, ...] = ()
    collection_labels_applied: bool = False
    # The membership pass could not finish because OpenSearch was unreachable
    # or overloaded. Not a verdict on the file, so it does not count against
    # the retry budget (services.membership_ledger).
    collection_index_unavailable: bool = False
    # A replace could not read the filters the old chunks belonged to, so the
    # file may have left them. Reported as collection_warning at completion.
    collection_carry_over_failed: bool = False
    # A requested filter was deleted before the file could join it. Nothing is
    # left to retry, but the file did not land in every filter asked for.
    collection_filter_missing: bool = False
    # Source identity of a connector file. A filename is not unique across
    # sources, so membership for a file skipped as a filename duplicate is
    # resolved through this id instead of the name.
    connector_file_id: str | None = None
    connector_type: str | None = None
    # Row in collection_membership_intent holding this file's filter intent
    # outside the process (services.membership_ledger).
    membership_intent_id: str | None = None
    # Task this file belongs to; the intent row is keyed by (task_id, file_path).
    task_id: str | None = None

    @property
    def duration_seconds(self) -> float:
        """Duration in seconds from creation to last update"""
        return self.updated_at - self.created_at


@dataclass
class UploadTask:
    _id_counter: ClassVar[itertools.count] = itertools.count(1)

    task_id: str
    total_files: int
    processed_files: int = 0
    successful_files: int = 0
    failed_files: int = 0
    file_tasks: dict[str, FileTask] = field(default_factory=dict)
    status: TaskStatus = TaskStatus.PENDING
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    processor: TaskProcessor | None = field(default=None, repr=False)
    background_task: asyncio.Task[None] | None = field(default=None, repr=False)
    temp_file_paths: list[str] | None = field(default=None, repr=False)
    preview_mode: bool = False
    # Batches (the first plus any appended with existing_task_id) still running,
    # including their finalizer. Only the last one to finish marks COMPLETED.
    active_batches: int = 0
    _sequence_number: int = field(init=False, repr=False)

    def __post_init__(self):
        self._sequence_number = next(UploadTask._id_counter)

    @property
    def sequence_number(self) -> int:
        return self._sequence_number

    @property
    def duration_seconds(self) -> float:
        """Duration in seconds from creation to last update"""
        return self.updated_at - self.created_at
