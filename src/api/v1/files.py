"""
Public API v1 Files endpoints.

GET /v1/files/get_all lists the ingested knowledge base (FileService, v1 offset
pagination). POST /v1/files/find, /grep and /read are read-only, filesystem-style
retrieval over the indexed text (KnowledgeFsService). All use API-key auth.
"""

from typing import Any

from fastapi import Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from api.files import validate_date_filter_bounds
from api.v1._filter_resolution import resolve_filter_id
from dependencies import (
    get_file_service,
    get_knowledge_filter_service,
    get_knowledge_fs_service,
    require_api_key_permission,
)
from services.knowledge_fs_service import (
    MAX_CONTEXT_LINES,
    MAX_FIND_RESULTS,
    MAX_GLOB_LENGTH,
    MAX_GREP_FILES,
    MAX_GREP_MATCHES,
    MAX_PATTERN_LENGTH,
    KnowledgeFsError,
)
from session_manager import User
from utils.logging_config import get_logger

logger = get_logger(__name__)


class _ScopedBody(BaseModel):
    filters: dict[str, Any] | None = Field(
        None, description="Same filters as /v1/search. They override those of `filter_id`."
    )
    filter_id: str | None = Field(None, description="Only look in this knowledge filter.")
    cursor: str | None = Field(None, description="`next_cursor` from the previous response.")


class FindFilesBody(_ScopedBody):
    pattern: str = Field(
        min_length=1,
        max_length=MAX_GLOB_LENGTH,
        description="File name glob. `*` and `?` stay in one folder, `**` crosses folders.",
    )
    limit: int = Field(50, ge=1, le=MAX_FIND_RESULTS)


class GrepFilesBody(_ScopedBody):
    pattern: str = Field(
        min_length=1, max_length=MAX_PATTERN_LENGTH, description="Text to find within one line."
    )
    path: str | None = Field(
        None, max_length=MAX_GLOB_LENGTH, description="Only look in files matching this glob."
    )
    regex: bool = Field(False, description="Treat `pattern` as a regular expression.")
    ignore_case: bool = False
    context: int = Field(
        0, ge=0, le=MAX_CONTEXT_LINES, description="Lines to include before and after each match."
    )
    max_matches: int = Field(100, ge=1, le=MAX_GREP_MATCHES)
    max_files: int = Field(50, ge=1, le=MAX_GREP_FILES, description="Files to scan per request.")


class ReadFileBody(BaseModel):
    filename: str | None = Field(None, description="Exact file name.")
    document_id: str | None = Field(
        None, description="Needed as well when several files share the name."
    )
    start_line: int = Field(1, ge=1)
    end_line: int | None = Field(None, ge=1, description="Inclusive. Defaults to the last line.")

    @model_validator(mode="after")
    def _check(self) -> "ReadFileBody":
        if not self.filename and not self.document_id:
            raise ValueError("Provide filename or document_id")
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must not be before start_line")
        return self


async def _resolve_filters(
    body: _ScopedBody, knowledge_filter_service: Any, user: User
) -> dict[str, Any]:
    filters = dict(body.filters or {})
    if body.filter_id:
        resolved = await resolve_filter_id(
            body.filter_id,
            knowledge_filter_service,
            user_id=user.user_id,
            jwt_token=user.jwt_token,
        )
        # As in /v1/search, an explicit empty value clears the saved filters.
        if filters or "filters" not in body.model_fields_set:
            filters = {**resolved["filters"], **filters}
    validate_date_filter_bounds(filters)
    return filters


def _error_response(operation: str, error: Exception) -> JSONResponse:
    from utils.opensearch_utils import AUTH_ERROR_MESSAGE, is_opensearch_auth_error

    if isinstance(error, KnowledgeFsError):
        return JSONResponse({"error": str(error), **error.details}, status_code=error.status_code)
    logger.error("Knowledge file operation failed", operation=operation, error=str(error))
    if is_opensearch_auth_error(error):
        return JSONResponse({"error": AUTH_ERROR_MESSAGE}, status_code=401)
    return JSONResponse({"error": f"Failed to {operation}"}, status_code=500)


async def find_files(
    body: FindFilesBody,
    fs_service=Depends(get_knowledge_fs_service),
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    user: User = Depends(require_api_key_permission("knowledge:read:own")),
):
    """Find files by name with a glob. POST /v1/files/find"""
    filters = await _resolve_filters(body, knowledge_filter_service, user)
    try:
        result = await fs_service.find(
            user_id=user.user_id,
            jwt_token=user.jwt_token,
            pattern=body.pattern,
            filters=filters,
            limit=body.limit,
            cursor=body.cursor,
        )
        return JSONResponse(result)
    except Exception as e:
        return _error_response("find files", e)


async def grep_files(
    body: GrepFilesBody,
    fs_service=Depends(get_knowledge_fs_service),
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    user: User = Depends(require_api_key_permission("search:use")),
):
    """Find exact text, line by line, across files. POST /v1/files/grep"""
    filters = await _resolve_filters(body, knowledge_filter_service, user)
    try:
        result = await fs_service.grep(
            user_id=user.user_id,
            jwt_token=user.jwt_token,
            pattern=body.pattern,
            path=body.path,
            is_regex=body.regex,
            ignore_case=body.ignore_case,
            context=body.context,
            filters=filters,
            max_matches=body.max_matches,
            max_files=body.max_files,
            cursor=body.cursor,
        )
        return JSONResponse(result)
    except Exception as e:
        return _error_response("search file contents", e)


async def read_file(
    body: ReadFileBody,
    fs_service=Depends(get_knowledge_fs_service),
    user: User = Depends(require_api_key_permission("search:use")),
):
    """Read a range of lines from one file. POST /v1/files/read"""
    try:
        result = await fs_service.read(
            user_id=user.user_id,
            jwt_token=user.jwt_token,
            filename=body.filename,
            document_id=body.document_id,
            start_line=body.start_line,
            end_line=body.end_line,
        )
        return JSONResponse(result)
    except Exception as e:
        return _error_response("read file", e)


async def get_all_files(
    file_service=Depends(get_file_service),
    user: User = Depends(require_api_key_permission("knowledge:read:own")),
):
    """
    Return all ingested files.

    GET /v1/files/get_all
    """
    try:
        result = await file_service.list_files(
            user_id=user.user_id,
            jwt_token=user.jwt_token,
            page=1,
            page_size=500,
        )
        return JSONResponse(result)
    except Exception as e:
        logger.error("Failed to get all files (v1)", error=str(e))
        from utils.opensearch_utils import AUTH_ERROR_MESSAGE, is_opensearch_auth_error

        if is_opensearch_auth_error(e):
            return JSONResponse({"error": AUTH_ERROR_MESSAGE}, status_code=401)
        return JSONResponse({"error": "Failed to get files"}, status_code=500)
