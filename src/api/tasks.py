from fastapi import Body, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dependencies import get_current_user, get_task_service
from models.tasks import TaskDeleteResult
from session_manager import User
from utils.telemetry import Category, MessageId, TelemetryClient


class _DeletedTaskResponse(BaseModel):
    status: str = Field("deleted", description="Always 'deleted' on success.")
    task_id: str = Field(description="ID of the deleted task.")


class _TaskNotFoundResponse(BaseModel):
    error: str = Field("Task not found", description="Task ID does not exist.")


class _TaskInProgressResponse(BaseModel):
    error: str = Field(
        "Task is still in progress",
        description="Task exists but has not reached a terminal state yet.",
    )


async def task_status(
    task_id: str,
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Get the status of a specific task"""
    task_status_result = task_service.get_task_status(user.user_id, task_id)
    if not task_status_result:
        return JSONResponse({"error": "Task not found"}, status_code=404)

    return JSONResponse(task_status_result)


async def task_status_enhanced(
    task_id: str,
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Get the status of a specific task with structured failure metadata."""
    task_status_result = task_service.get_task_status2(user.user_id, task_id)
    if not task_status_result:
        return JSONResponse({"error": "Task not found"}, status_code=404)

    return JSONResponse(task_status_result)


async def all_tasks(
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Get all tasks for the authenticated user"""
    tasks = task_service.get_all_tasks(user.user_id)
    return JSONResponse({"tasks": tasks})


async def all_tasks_enhanced(
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Get all tasks with structured failure metadata on failed files."""
    tasks = task_service.get_all_tasks2(user.user_id)
    return JSONResponse({"tasks": tasks})


class RetryTaskBody(BaseModel):
    file_paths: list[str] | None = Field(
        default=None,
        description=(
            "Optional subset of task file paths to retry. Omit to retry all failed RETRYABLE files."
        ),
    )


async def retry_task(
    task_id: str,
    body: RetryTaskBody = Body(default_factory=RetryTaskBody),
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Re-run ingestion for failed RETRYABLE files in an existing task."""
    result = await task_service.retry_failed_files(
        user.user_id, task_id, file_paths=body.file_paths
    )
    if result is None:
        return JSONResponse({"error": "Task not found"}, status_code=404)

    if result.get("error") == "task_in_progress":
        return JSONResponse(result, status_code=409)

    if result.get("error") == "no_processor":
        return JSONResponse(result, status_code=400)

    if result.get("error") == "membership_not_saved":
        return JSONResponse(result, status_code=503)

    if result.get("status") == "no_op":
        return JSONResponse(result, status_code=400)

    await TelemetryClient.send_event(Category.TASK_OPERATIONS, MessageId.ORB_TASK_RETRIED)
    return JSONResponse(result, status_code=202)


async def cancel_task(
    task_id: str,
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Cancel a task"""
    success = await task_service.cancel_task(user.user_id, task_id)
    if not success:
        await TelemetryClient.send_event(Category.TASK_OPERATIONS, MessageId.ORB_TASK_CANCEL_FAILED)
        return JSONResponse({"error": "Task not found or cannot be cancelled"}, status_code=400)

    await TelemetryClient.send_event(Category.TASK_OPERATIONS, MessageId.ORB_TASK_CANCELLED)
    return JSONResponse({"status": "cancelled", "task_id": task_id})


class CancelFileRequest(BaseModel):
    file_path: str = Field(..., description="The file path to cancel within the task")


async def cancel_file(
    task_id: str,
    body: CancelFileRequest = Body(...),
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Cancel a single file within a task"""
    success = await task_service.cancel_file(user.user_id, task_id, body.file_path)
    if not success:
        await TelemetryClient.send_event(Category.TASK_OPERATIONS, MessageId.ORB_TASK_CANCEL_FAILED)
        return JSONResponse({"error": "File not found or cannot be cancelled"}, status_code=400)

    await TelemetryClient.send_event(Category.TASK_OPERATIONS, MessageId.ORB_TASK_CANCELLED)
    return JSONResponse({"status": "cancelled", "task_id": task_id, "file_path": body.file_path})


async def delete_task(
    task_id: str,
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Permanently delete a terminal (completed/failed) task from the task store."""
    result = task_service.delete_task(user.user_id, task_id)
    if result is TaskDeleteResult.NOT_FOUND:
        return JSONResponse({"error": "Task not found"}, status_code=404)
    if result is TaskDeleteResult.IN_PROGRESS:
        return JSONResponse({"error": "Task is still in progress"}, status_code=409)
    return JSONResponse({"status": "deleted", "task_id": task_id})


async def delete_all_terminal_tasks(
    task_service=Depends(get_task_service),
    user: User = Depends(get_current_user),
):
    """Delete all completed/failed tasks visible to the authenticated user."""
    deleted_ids = task_service.delete_all_terminal_tasks(user.user_id)
    return JSONResponse(
        {"status": "deleted", "count": len(deleted_ids), "deleted_ids": deleted_ids}
    )
