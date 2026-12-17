"""
Public API v1 connector endpoints.

Lists connector types with the caller's connections and starts a sync for any
connector type, using the same sync engine as the internal
``/connectors/{type}/sync`` route. Uses API key authentication.
See docs/design/v1-connector-api.md for the contract.
"""

import json
from datetime import datetime
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.connectors import ConnectorSyncBody, connector_sync
from api.plugin_connectors import (
    PluginConnectionExists,
    _allowed_plugin,
    _body,
    _existing_connection,
    check_plugin_connection,
    save_plugin_connection,
)
from connectors.registry import is_plugin_connector_type
from dependencies import (
    get_connector_service,
    get_db_session,
    get_knowledge_filter_service,
    get_rbac_service,
    get_session_manager,
    require_api_key_permission,
)
from services.connector_access_service import (
    filter_connectors_for_user,
    get_access_map,
    is_connector_access_policy_enforced,
)
from session_manager import User
from utils.logging_config import get_logger

logger = get_logger(__name__)

SCOPE_INDEXED = "indexed"
SCOPE_FILES = "files"
SCOPE_BUCKETS = "buckets"
SCOPE_ALL = "all"


class V1ConnectorSyncBody(BaseModel):
    """Body of ``POST /v1/connectors/{type}/sync``.

    Unknown fields are rejected so a client never believes a provisional
    option (``mode``, ``page_size``, ...) took effect before it exists.
    """

    model_config = ConfigDict(extra="forbid")

    connection_id: str | None = Field(default=None, max_length=128)
    selected_files: list[str | dict[str, Any]] | None = None
    bucket_filter: list[str] | None = None
    sync_all: bool = False
    max_files: int | None = Field(default=None, ge=1)
    replace_duplicates: bool = False
    filter_ids: list[str] | None = None

    @field_validator("connection_id")
    @classmethod
    def _connection_id_not_blank(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            raise ValueError("connection_id must not be blank")
        return value

    def scopes(self) -> list[str]:
        scopes = []
        # An empty list is that scope with nothing selected, not "field omitted".
        # Omitting the field is the indexed re-sync.
        if self.selected_files is not None:
            scopes.append(SCOPE_FILES)
        if self.bucket_filter is not None:
            scopes.append(SCOPE_BUCKETS)
        if self.sync_all:
            scopes.append(SCOPE_ALL)
        return scopes or [SCOPE_INDEXED]


# The upload UI may hand the internal route a download URL it just received
# from the source. A public caller must not choose where the bytes come from.
_PUBLIC_FILE_KEYS = frozenset(
    {"id", "name", "mimeType", "mime_type", "mimetype", "size", "isFolder"}
)


def _public_selected_files(selected: list | None) -> list | None:
    if selected is None:
        return None
    cleaned = []
    for item in selected:
        if isinstance(item, dict):
            cleaned.append({key: value for key, value in item.items() if key in _PUBLIC_FILE_KEYS})
        else:
            cleaned.append(item)
    return cleaned


def connector_capabilities(connector_type: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """What the ``/v1`` connector routes accept for this connector type.

    Sync scopes mirror the internal route: plugin connectors sync explicit
    files from a named connection (or re-sync what is indexed); only built-in
    bucket connectors can scope a sync to buckets; managed connectors have
    their own routes. Connections can be created through ``/v1`` only for
    plugin connectors, whose config is a form; OAuth needs a browser.
    """
    kind = metadata.get("kind")
    plugin = is_plugin_connector_type(connector_type)
    if kind == "managed":
        scopes: list[str] = []
    elif plugin:
        scopes = [SCOPE_INDEXED, SCOPE_FILES]
    elif kind == "bucket":
        scopes = [SCOPE_INDEXED, SCOPE_FILES, SCOPE_BUCKETS, SCOPE_ALL]
    else:
        scopes = [SCOPE_INDEXED, SCOPE_FILES, SCOPE_ALL]
    return {
        "sync_scopes": scopes,
        "sync_modes": ["full"] if scopes else [],
        "connection_api": plugin,
    }


def _timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _connection_summary(connection) -> dict[str, Any]:
    # Config is never listed: it can hold secrets and source URLs.
    return {
        "connection_id": connection.connection_id,
        "name": connection.name,
        "is_active": connection.is_active,
        "created_at": _timestamp(connection.created_at),
        "last_sync": _timestamp(connection.last_sync),
    }


async def _available_connector_types(
    connector_service, user: User, session: AsyncSession
) -> dict[str, dict[str, Any]]:
    connector_types = connector_service.connection_manager.get_available_connector_types(
        user_id=user.user_id
    )
    if is_connector_access_policy_enforced():
        access_map = await get_access_map(session)
        connector_types = filter_connectors_for_user(connector_types, access_map)
    return connector_types


async def list_connectors_endpoint(
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_api_key_permission("connectors:list:own")),
    session: AsyncSession = Depends(get_db_session),
):
    """List connector types, their sync capabilities and the caller's connections.

    GET /v1/connectors
    """
    connector_types = await _available_connector_types(connector_service, user, session)
    connections = await connector_service.connection_manager.list_connections(user_id=user.user_id)
    by_type: dict[str, list[dict[str, Any]]] = {}
    for connection in connections:
        by_type.setdefault(connection.connector_type, []).append(_connection_summary(connection))

    connectors = []
    for connector_type, metadata in connector_types.items():
        capabilities = connector_capabilities(connector_type, metadata)
        entry = {
            "type": connector_type,
            "name": metadata.get("name"),
            "kind": metadata.get("kind"),
            "available": bool(metadata.get("available")),
            "capabilities": capabilities,
            "connections": by_type.get(connector_type, []),
        }
        if capabilities["connection_api"]:
            # Field descriptors only (name, label, type, required); no values.
            entry["config_fields"] = metadata.get("config_fields", [])
        connectors.append(entry)
    return JSONResponse({"connectors": connectors})


def _validation_error(error: ValidationError) -> JSONResponse:
    details = [
        {"field": ".".join(str(part) for part in err["loc"]), "error": err["msg"]}
        for err in error.errors()
    ]
    return JSONResponse({"error": "Invalid sync request", "details": details}, status_code=400)


async def sync_connector_endpoint(
    connector_type: str,
    request: Request,
    connector_service=Depends(get_connector_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_api_key_permission("connectors:use")),
    session: AsyncSession = Depends(get_db_session),
    rbac=Depends(get_rbac_service),
    knowledge_filter_service=Depends(get_knowledge_filter_service),
):
    """Start a sync for a connector type.

    POST /v1/connectors/{connector_type}/sync

    Returns 202 with ``task_ids`` to poll through ``/v1/tasks/{task_id}``, or
    200 with ``status: "no_files"`` when there is nothing to sync.
    """
    # An omitted body is the documented indexed re-sync. Broken JSON is not.
    raw_bytes = await request.body()
    if not raw_bytes or not raw_bytes.strip():
        raw = {}
    else:
        try:
            raw = json.loads(raw_bytes)
        except ValueError:
            return JSONResponse({"error": "Request body must be valid JSON"}, status_code=400)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)
    try:
        body = V1ConnectorSyncBody.model_validate(raw)
    except ValidationError as error:
        return _validation_error(error)

    # Not policy-filtered: connector_sync answers a blocked type with 403.
    metadata = connector_service.connection_manager.get_available_connector_types(
        user_id=user.user_id
    ).get(connector_type)
    if metadata is None:
        return JSONResponse({"error": f"Unknown connector type: {connector_type}"}, status_code=404)

    supported = connector_capabilities(connector_type, metadata)["sync_scopes"]
    scopes = body.scopes()
    if len(scopes) > 1:
        return JSONResponse(
            {"error": "Choose one of selected_files, bucket_filter or sync_all"},
            status_code=400,
        )
    if scopes[0] not in supported:
        return JSONResponse(
            {
                "error": f"{connector_type} does not support the '{scopes[0]}' sync scope",
                "supported_scopes": supported,
            },
            status_code=400,
        )
    if body.selected_files is not None and not body.selected_files:
        return JSONResponse(
            {"error": "selected_files must list at least one file"}, status_code=400
        )
    if body.bucket_filter is not None and not body.bucket_filter:
        return JSONResponse(
            {"error": "bucket_filter must list at least one bucket"}, status_code=400
        )

    response = await connector_sync(
        connector_type,
        ConnectorSyncBody(
            connection_id=body.connection_id,
            selected_files=_public_selected_files(body.selected_files),
            bucket_filter=body.bucket_filter,
            sync_all=body.sync_all,
            max_files=body.max_files,
            replace_duplicates=body.replace_duplicates,
            filter_ids=body.filter_ids,
        ),
        request=request,
        connector_service=connector_service,
        session_manager=session_manager,
        user=user,
        session=session,
        rbac=rbac,
        knowledge_filter_service=knowledge_filter_service,
    )
    if response.status_code != 201:
        return response

    started = json.loads(response.body)
    response_body: dict[str, Any] = {
        "status": "sync_started",
        "task_ids": started.get("task_ids", []),
    }
    if started.get("filters_skipped"):
        response_body["filters_skipped"] = started["filters_skipped"]
    return JSONResponse(response_body, status_code=202)


def _http_error(exc: HTTPException) -> JSONResponse:
    # /v1 errors use {"error": ...}; the shared plugin helpers raise
    # HTTPException with client-safe details only. A lost create race also
    # carries the connection that won, so the caller can update it.
    body: dict[str, Any] = {"error": exc.detail}
    connection_id = getattr(exc, "connection_id", None)
    if isinstance(connection_id, str):
        body["connection_id"] = connection_id
    return JSONResponse(body, status_code=exc.status_code)


async def create_connection_endpoint(
    connector_type: str,
    request: Request,
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_api_key_permission("connectors:create")),
    session: AsyncSession = Depends(get_db_session),
):
    """Create a connection from ``{"name", "config"}``.

    POST /v1/connectors/{connector_type}/connections

    Validated and signed in exactly like the UI's Save. Secrets in ``config``
    are stored encrypted and never returned. Each caller has one connection
    per plugin connector type: a second create is 409 with the existing ID.
    """
    try:
        cls = await _allowed_plugin(connector_type, request, session)
        body = await _body(request)
        if body.connection_id is not None:
            return JSONResponse(
                {
                    "error": (
                        "connection_id is not accepted here; update a connection with "
                        f"PATCH /v1/connectors/{connector_type}/connections/{{connection_id}}"
                    )
                },
                status_code=400,
            )
        manager = connector_service.connection_manager
        # Checked before sign-in too, so a conflict doesn't probe the source.
        existing = await _existing_connection(manager, connector_type, user.user_id, None)
        if existing is not None:
            raise PluginConnectionExists(connector_type, existing.connection_id)
        result = await save_plugin_connection(
            connector_type, cls, body, manager, user, create_only=True
        )
    except HTTPException as exc:
        return _http_error(exc)
    return JSONResponse(result, status_code=201)


async def update_connection_endpoint(
    connector_type: str,
    connection_id: str,
    request: Request,
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_api_key_permission("connectors:create")),
    session: AsyncSession = Depends(get_db_session),
):
    """Update a connection's ``config`` and/or ``name``.

    PATCH /v1/connectors/{connector_type}/connections/{connection_id}

    Omitted fields, and secret fields sent empty, keep their stored values.
    The merged config is signed in again before it is saved.
    """
    try:
        cls = await _allowed_plugin(connector_type, request, session)
        body = await _body(request)
        if body.connection_id not in (None, connection_id):
            return JSONResponse(
                {"error": "connection_id in the body does not match the URL"}, status_code=400
            )
        body.connection_id = connection_id
        if body.config is None:
            body.config = {}
        result = await save_plugin_connection(
            connector_type, cls, body, connector_service.connection_manager, user
        )
    except HTTPException as exc:
        return _http_error(exc)
    return JSONResponse(result)


async def check_connection_endpoint(
    connector_type: str,
    request: Request,
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_api_key_permission("connectors:create")),
    session: AsyncSession = Depends(get_db_session),
):
    """Check a config against the source without saving it.

    POST /v1/connectors/{connector_type}/connections/test

    With ``connection_id``, omitted secrets are taken from that connection,
    so a stored connection can be re-checked without resending them.
    """
    try:
        cls = await _allowed_plugin(connector_type, request, session)
        body = await _body(request)
        result = await check_plugin_connection(
            connector_type, cls, body, connector_service.connection_manager, user
        )
    except HTTPException as exc:
        return _http_error(exc)
    return JSONResponse(result)
