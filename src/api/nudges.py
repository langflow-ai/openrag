from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from api.v1._filter_resolution import apply_saved_filter
from dependencies import (
    get_chat_service,
    get_current_user,
    get_knowledge_filter_service,
    get_search_service,
    get_session_manager,
)
from services.llm_gateway import LlmGatewayError
from session_manager import User
from utils.logging_config import get_logger

logger = get_logger(__name__)


def _openrag_user_id(user: User) -> str:
    return getattr(user, "db_user_id", None) or user.user_id


def _gateway_error(exc: LlmGatewayError) -> JSONResponse:
    """Log internal gateway details and return the caller-safe message and status."""
    logger.error("Nudges LLM gateway error", status_code=exc.status_code, error=exc.detail)
    return JSONResponse({"error": exc.message}, status_code=exc.status_code)


class NudgesBody(BaseModel):
    filters: dict | None = None
    # A saved filter whose dimensions replace the inline ones; see apply_saved_filter.
    filter_id: str | None = None
    limit: int | None = None
    score_threshold: float | None = None


async def nudges_from_kb_endpoint(
    body: NudgesBody,
    chat_service=Depends(get_chat_service),
    session_manager=Depends(get_session_manager),
    search_service=Depends(get_search_service),
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    user: User = Depends(get_current_user),
):
    """Get nudges for a user"""
    jwt_token = user.jwt_token
    storage_user_id = _openrag_user_id(user)
    filters = await apply_saved_filter(body.filter_id, body.filters, knowledge_filter_service, user)

    try:
        result = await chat_service.nudges_chat(
            user.user_id,
            jwt_token,
            filters=filters or None,
            limit=body.limit,
            score_threshold=body.score_threshold,
            storage_user_id=storage_user_id,
            search_service=search_service,
        )
        return JSONResponse(result)
    except HTTPException:
        raise
    except LlmGatewayError as exc:
        return _gateway_error(exc)
    except Exception:
        logger.exception("Unexpected error while getting nudges from KB")
        return JSONResponse({"error": "Failed to get nudges."}, status_code=500)


async def nudges_from_chat_id_endpoint(
    chat_id: str,
    body: NudgesBody,
    chat_service=Depends(get_chat_service),
    session_manager=Depends(get_session_manager),
    search_service=Depends(get_search_service),
    knowledge_filter_service=Depends(get_knowledge_filter_service),
    user: User = Depends(get_current_user),
):
    """Get nudges for a user based on a previous conversation"""
    jwt_token = user.jwt_token
    storage_user_id = _openrag_user_id(user)
    filters = await apply_saved_filter(body.filter_id, body.filters, knowledge_filter_service, user)

    try:
        from api.chat import _assert_owns

        await _assert_owns(chat_id, storage_user_id)
        result = await chat_service.nudges_chat(
            user.user_id,
            jwt_token,
            previous_response_id=chat_id,
            filters=filters or None,
            limit=body.limit,
            score_threshold=body.score_threshold,
            storage_user_id=storage_user_id,
            search_service=search_service,
        )
        return JSONResponse(result)
    except HTTPException:
        raise
    except LlmGatewayError as exc:
        return _gateway_error(exc)
    except Exception:
        logger.exception("Unexpected error while getting nudges from chat_id")
        return JSONResponse({"error": "Failed to get nudges."}, status_code=500)
