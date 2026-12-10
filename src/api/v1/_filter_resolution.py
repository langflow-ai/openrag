"""Shared helper to resolve a `filter_id` into concrete filter values for v1 endpoints.

API consumers expect `filter_id` on /v1/chat, /v1/search, /v1/documents to "just work"
without first GETting the filter, parsing its `query_data`, and resending the parts as
inline `filters`. This helper performs that lookup + normalization server-side.

Wildcard handling mirrors `frontend/lib/filter-normalization.ts::buildSearchPayloadFilters`.
Each filter dimension is a list; if that list contains the wildcard value `"*"`
(for example, `data_sources: ["*"]`), the dimension is treated as unscoped.
"""

import json
from typing import Any

from fastapi import HTTPException

_FILTER_DIMENSIONS = (
    "data_sources",
    "document_types",
    "owners",
    "connector_types",
    "document_ids",
    "web_source_ids",
    "labels",
)
_DATE_BOUNDS = ("created_after", "created_before")


def _strip_wildcards(filters: dict[str, Any] | None) -> dict[str, Any]:
    """Keep concrete filter dimensions and any saved date bounds."""
    if not filters:
        return {}
    cleaned: dict[str, Any] = {}
    for key in _FILTER_DIMENSIONS:
        values = filters.get(key)
        if not values or not isinstance(values, list):
            continue
        if "*" in values:
            continue
        cleaned[key] = values
    for key in _DATE_BOUNDS:
        value = filters.get(key)
        if isinstance(value, str) and value:
            cleaned[key] = value
    return cleaned


async def resolve_filter_id(
    filter_id: str,
    knowledge_filter_service,
    user_id: str,
    jwt_token: str | None,
) -> dict[str, Any]:
    """Resolve `filter_id` -> `{"filters": {...}, "limit": int, "score_threshold": float}`.

    Raises HTTPException(404) if the filter does not exist or is not accessible to
    the calling user, and HTTPException(401) if OpenSearch rejected the caller's
    credentials, so the client can sign in again.
    """
    result = await knowledge_filter_service.get_knowledge_filter(
        filter_id, user_id=user_id, jwt_token=jwt_token
    )
    if not result.get("success"):
        from utils.opensearch_utils import AUTH_ERROR_MESSAGE, is_opensearch_auth_error

        if is_opensearch_auth_error(result.get("error") or ""):
            raise HTTPException(status_code=401, detail={"error": AUTH_ERROR_MESSAGE})
        raise HTTPException(
            status_code=404,
            detail={"error": f"Filter {filter_id} not found"},
        )

    filter_doc = result["filter"]
    query_data_raw = filter_doc.get("query_data") or "{}"
    if isinstance(query_data_raw, str):
        try:
            query_data = json.loads(query_data_raw)
        except json.JSONDecodeError:
            query_data = {}
    else:
        query_data = query_data_raw or {}

    return {
        "filters": _strip_wildcards(query_data.get("filters")),
        "limit": query_data.get("limit", 10),
        "score_threshold": query_data.get("scoreThreshold", 0),
    }


def merge_filter_overrides(
    resolved: dict[str, Any],
    request_body: Any,
) -> tuple[dict[str, Any] | None, int, float]:
    """Merge resolved filter values with explicitly provided request fields.

    Inline request fields override saved filter values by field presence, not by
    truthiness. This lets callers intentionally set values such as `limit=10`,
    `score_threshold=0`, or `filters={}`.
    """
    provided_fields: set[str] = getattr(request_body, "model_fields_set", set())

    filters: dict[str, Any] | None = resolved["filters"]
    if "filters" in provided_fields:
        inline_filters = request_body.filters
        if inline_filters:
            filters = {**resolved["filters"], **inline_filters}
        else:
            filters = inline_filters

    limit = request_body.limit
    if "limit" not in provided_fields:
        limit = resolved["limit"]

    score_threshold = request_body.score_threshold
    if "score_threshold" not in provided_fields:
        score_threshold = resolved["score_threshold"]

    return filters, limit, score_threshold


# Keys a request keeps when it also names a saved filter. The Knowledge toolbar
# owns the date range (it sends the effective range, so a range the user
# cleared must not fall back to the saved one), and some views scope a request
# to particular documents or one website source.
_REQUEST_SCOPED_KEYS = ("document_ids", "web_source_ids", *_DATE_BOUNDS)


async def apply_saved_filter(
    filter_id: str | None,
    inline_filters: dict[str, Any] | None,
    knowledge_filter_service,
    user,
) -> dict[str, Any]:
    """Scope the UI's own search, suggest, file list and nudges by a saved filter.

    Every filter dimension comes from the saved filter, including ones the
    browser doesn't know about, such as the ``labels`` condition that holds
    collection membership. The request keeps only its date bounds and its
    request-scoped keys. Without a ``filter_id``, the inline filters are used
    unchanged. Raises HTTPException(404) if the filter can't be loaded.
    """
    inline = dict(inline_filters or {})
    if not filter_id:
        return inline
    resolved = await resolve_filter_id(
        filter_id, knowledge_filter_service, user_id=user.user_id, jwt_token=user.jwt_token
    )
    saved = {key: value for key, value in resolved["filters"].items() if key not in _DATE_BOUNDS}
    kept = {key: value for key, value in inline.items() if key in _REQUEST_SCOPED_KEYS}
    return {**saved, **kept}
