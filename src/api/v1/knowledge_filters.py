"""
Public API v1 Knowledge Filters endpoints.

Provides knowledge filter management.
Uses API key authentication — delegates to the main api/knowledge_filter.py handlers
but overrides the user dependency to use API keys.
"""

from typing import Literal

from fastapi import Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from api import knowledge_filter
from dependencies import (
    get_knowledge_filter_service,
    get_session_manager,
    require_api_key_permission,
)
from session_manager import User
from utils.logging_config import get_logger

logger = get_logger(__name__)

MAX_FILTER_DOCUMENTS = 100


async def create_endpoint(
    body: knowledge_filter.CreateFilterBody,
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_api_key_permission("kf:create")),
):
    """
    Create a new knowledge filter.

    POST /v1/knowledge-filters
    """
    return await knowledge_filter.create_knowledge_filter(
        body=body,
        knowledge_filter_service=knowledge_filter_service,
        session_manager=session_manager,
        user=user,
    )


async def search_endpoint(
    body: knowledge_filter.SearchFiltersBody,
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_api_key_permission("kf:read")),
):
    """
    Search knowledge filters.

    POST /v1/knowledge-filters/search
    """
    return await knowledge_filter.search_knowledge_filters(
        body=body,
        knowledge_filter_service=knowledge_filter_service,
        session_manager=session_manager,
        user=user,
    )


async def get_endpoint(
    filter_id: str,
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_api_key_permission("kf:read")),
):
    """
    Get a specific knowledge filter by ID.

    GET /v1/knowledge-filters/{filter_id}
    """
    return await knowledge_filter.get_knowledge_filter(
        filter_id=filter_id,
        knowledge_filter_service=knowledge_filter_service,
        session_manager=session_manager,
        user=user,
    )


async def update_endpoint(
    filter_id: str,
    body: knowledge_filter.UpdateFilterBody,
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_api_key_permission("kf:edit:own")),
):
    """
    Update a knowledge filter.

    PUT /v1/knowledge-filters/{filter_id}
    """
    return await knowledge_filter.update_knowledge_filter(
        filter_id=filter_id,
        body=body,
        knowledge_filter_service=knowledge_filter_service,
        session_manager=session_manager,
        user=user,
    )


async def delete_endpoint(
    filter_id: str,
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_api_key_permission("kf:edit:own")),
):
    """
    Delete a knowledge filter.

    DELETE /v1/knowledge-filters/{filter_id}
    """
    return await knowledge_filter.delete_knowledge_filter(
        filter_id=filter_id,
        knowledge_filter_service=knowledge_filter_service,
        session_manager=session_manager,
        user=user,
    )


class UpdateFilterDocumentsBody(BaseModel):
    action: Literal["add", "remove"] = Field(
        description="`add` puts the documents in the filter; `remove` takes them out."
    )
    documents: list[str] = Field(
        min_length=1,
        max_length=MAX_FILTER_DOCUMENTS,
        description=(
            "Document IDs or filenames of documents you own. A filename also "
            "matches its .txt/.md alias."
        ),
    )

    @field_validator("documents")
    @classmethod
    def _no_blank_documents(cls, documents: list[str]) -> list[str]:
        trimmed = [document.strip() for document in documents]
        if not all(trimmed):
            raise ValueError("Document IDs and filenames must not be blank")
        return trimmed


async def update_documents_endpoint(
    filter_id: str,
    body: UpdateFilterDocumentsBody,
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    user: User = Depends(require_api_key_permission("kf:edit:own")),
):
    """
    Add documents to a knowledge filter, or remove them.

    POST /v1/knowledge-filters/{filter_id}/documents

    Membership takes effect at once for search and chat with this filter_id.
    The response lists each document under ``updated``, ``unchanged`` (already
    in that state), ``not_found`` or ``failed``. Repeating a request is safe.
    """
    from config.settings import is_filter_collections_flag_enabled
    from services.collection_membership import (
        CollectionConditionError,
        check_filter_accepts_members,
        update_filter_documents,
    )

    if not is_filter_collections_flag_enabled():
        return JSONResponse(
            {
                "error": (
                    "Adding documents to knowledge filters is disabled. "
                    "Set OPENRAG_FILTER_COLLECTIONS_ENABLED=true to enable it."
                )
            },
            status_code=400,
        )

    rejection = await check_filter_accepts_members(
        filter_id,
        user=user,
        knowledge_filter_service=knowledge_filter_service,
        adding=body.action == "add",
    )
    if rejection is not None:
        return rejection

    payload = {"filter_id": filter_id, "action": body.action}
    try:
        result = await update_filter_documents(filter_id, body.action, body.documents, user.user_id)
    except CollectionConditionError as e:
        return JSONResponse(
            {
                "success": False,
                "error": (
                    "The documents were updated, but the filter could not be "
                    "scoped to its members. Retry the request."
                ),
                **payload,
                **e.result,
            },
            status_code=500,
        )
    except Exception as e:
        logger.error(
            "Failed to update knowledge filter documents", filter_id=filter_id, error=str(e)
        )
        return JSONResponse(
            {"success": False, "error": "Failed to update filter documents", **payload},
            status_code=500,
        )
    return JSONResponse({"success": True, **payload, **result}, status_code=200)
