"""Versioned, operator-enabled customer connector endpoints.

Only validated form descriptors and non-secret configuration cross back to the browser.
A plugin cannot register its own routes through this interface.
"""

import asyncio
import uuid
import weakref
from typing import Any

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.connectors import _connector_access_denied
from connectors.connection_manager import ConnectionConfig
from connectors.registry import get_plugin_connector_class, plugin_config_fields
from dependencies import (
    get_connector_service,
    get_db_session,
    get_session_manager,
    require_permission,
)
from session_manager import User
from utils.encryption import encrypt_secret, get_master_secret
from utils.logging_config import get_logger
from utils.run_mode_utils import is_run_mode_saas

logger = get_logger(__name__)

# Real entity tags (S3, SharePoint "{GUID},N") are well under 100 characters.
_MAX_ETAG_LENGTH = 256

# Serializes plugin connection writes per (user, connector type) so overlapping
# first-time saves cannot both create an active connection. Process-local:
# correct only under the enforced single-worker constraint (app/lifespan.py);
# move to a shared lock (Redis / DB) when that constraint is lifted. Weak values
# keep a lock alive only while a request holds or awaits it, so the map cannot
# grow without bound and a lock is never reused on another event loop.
_creation_locks: "weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _creation_lock(user_id: str, connector_type: str) -> asyncio.Lock:
    key = (user_id, connector_type)
    lock = _creation_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _creation_locks[key] = lock
    return lock


def _picker_file_metadata(entry: dict[str, Any]) -> dict[str, Any]:
    """Optional file metadata a plugin may report on a picker node.

    ``etag`` feeds the picker's "Update available" comparison against the
    ``content_etag`` stored at ingest. A malformed one is dropped rather than
    failing the page: the comparison then falls back to ``modified_time``, as
    for a plugin that reports no tag.
    """
    metadata: dict[str, Any] = {
        key: entry[key] for key in ("size", "modified_time") if key in entry
    }
    etag = entry.get("etag")
    if isinstance(etag, str) and etag.strip() and len(etag) <= _MAX_ETAG_LENGTH:
        metadata["etag"] = etag
    return metadata


class PluginConnectionExists(HTTPException):
    """A create lost the race to an existing connection and must not overwrite it."""

    def __init__(self, connector_type: str, connection_id: str):
        self.connection_id = connection_id
        super().__init__(409, f"A {connector_type} connection already exists")


class PluginConfigBody(BaseModel):
    # Validate explicitly to avoid Pydantic's 422 response echoing credential input.
    config: Any = None
    connection_id: Any = None
    name: Any = None


_CONNECTION_BODY_FIELDS = frozenset({"config", "connection_id", "name"})


async def _body(request: Request) -> PluginConfigBody:
    # FastAPI validation errors embed rejected input, including secrets.
    try:
        raw = await request.json()
    except ValueError:
        raise HTTPException(422, "Invalid connector configuration") from None
    if not isinstance(raw, dict):
        raise HTTPException(422, "Invalid connector configuration")
    # A password sent next to connection_id, outside config, must not look like
    # a successful re-test of the stored connection.
    if raw.keys() - _CONNECTION_BODY_FIELDS:
        raise HTTPException(422, "Unknown connector configuration field")
    return PluginConfigBody(
        config=raw.get("config"),
        connection_id=raw.get("connection_id"),
        name=raw.get("name"),
    )


def _plugin(connector_type: str):
    if is_run_mode_saas():
        raise HTTPException(404, "Connector not available")
    cls = get_plugin_connector_class(connector_type)
    if cls is None:
        raise HTTPException(404, "Connector not available")
    return cls


async def _allowed_plugin(connector_type: str, request: Request, session: AsyncSession):
    """Resolve an enabled plugin class and enforce the workspace connector-access
    policy, as every generic connector route does. Called before the body is
    parsed or the source contacted, so a blocked connector stores nothing."""
    cls = _plugin(connector_type)
    if await _connector_access_denied(request, session, connector_type):
        raise HTTPException(403, "Connector not available")
    return cls


async def _owned_connection(manager, connector_type: str, connection_id: str, user_id: str):
    connection = await manager.get_connection(connection_id)
    if (
        connection is None
        or not connection.is_active
        or connection.connector_type != connector_type
        or connection.user_id != user_id
    ):
        raise HTTPException(404, "Connection not found")
    return connection


async def _existing_connection(
    manager, connector_type: str, user_id: str, connection_id: str | None
):
    if connection_id is not None:
        if not isinstance(connection_id, str) or len(connection_id) > 128:
            raise HTTPException(422, "Invalid connection ID")
        return await _owned_connection(manager, connector_type, connection_id, user_id)
    connections = await manager.list_connections(user_id=user_id, connector_type=connector_type)
    active = [connection for connection in connections if connection.is_active]
    if len(active) > 1:
        raise HTTPException(409, "Specify a connection ID")
    return active[0] if active else None


def _validated_config(cls, values: Any, existing=None) -> dict[str, str]:
    fields = plugin_config_fields(cls)
    names = {field["name"] for field in fields}
    secret_names = {field["name"] for field in fields if field["type"] == "secret"}
    if not isinstance(values, dict) or not all(isinstance(key, str) for key in values):
        raise HTTPException(422, "Invalid connector configuration")
    if values.keys() - names:
        raise HTTPException(422, "Unknown connector configuration field")
    pair = getattr(cls, "CREDENTIAL_PAIR", None)
    if pair is not None and sum(bool(values.get(key)) for key in pair) == 1:
        raise HTTPException(422, "Both credential fields must be supplied together")
    result = {
        key: value for key, value in (existing.config.items() if existing else ()) if key in names
    }
    for key, value in values.items():
        if not isinstance(value, str) or len(value) > 8192:
            raise HTTPException(422, "Invalid connector configuration field")
        if value or key not in result or key not in secret_names:
            result[key] = value
    for field in fields:
        if field["required"] and not result.get(field["name"], "").strip():
            raise HTTPException(422, f"Missing required field: {field['name']}")
    return result


# Stored secrets are replayed on sign-in. These fields choose the host that
# receives them, so a new value has to come with the secrets themselves.
_HOST_FIELDS = frozenset({"root_url", "endpoint", "endpoint_url", "base_url", "url"})


def _reuses_stored_secrets_for_a_new_host(cls, values: Any, existing) -> bool:
    """True when a new host would be signed in to with a secret this request omitted."""
    if existing is None or not isinstance(getattr(existing, "config", None), dict):
        return False
    if not isinstance(values, dict):
        return False
    fields = plugin_config_fields(cls)
    host_changed = False
    for field in fields:
        if field["type"] == "secret" or field["name"] not in values:
            continue
        new = values[field["name"]]
        old = existing.config.get(field["name"])
        if not isinstance(new, str) or not new.strip() or new == old:
            continue
        if field["name"] in _HOST_FIELDS or "://" in new:
            host_changed = True
    if not host_changed:
        return False
    secret_names = {field["name"] for field in fields if field["type"] == "secret"}
    secret_names.update(getattr(cls, "SECRET_CONFIG_KEYS", ()))
    # An optional secret that was never stored cannot be replayed, so it
    # cannot block a host change. Every secret that is stored still has to
    # be sent again.
    stored_secrets = {
        name
        for name in secret_names
        if isinstance(existing.config.get(name), str) and existing.config[name].strip()
    }
    return any(
        not (isinstance(values.get(name), str) and values[name].strip()) for name in stored_secrets
    )


def _require_encryption(cls, config: dict[str, str], user_id: str) -> None:
    secret_keys = {
        field["name"] for field in plugin_config_fields(cls) if field["type"] == "secret"
    }
    secret_keys.update(cls.SECRET_CONFIG_KEYS)
    if not any(config.get(key) for key in secret_keys):
        return
    if not get_master_secret():
        raise HTTPException(503, "OPENRAG_ENCRYPTION_KEY is required to store plugin credentials")
    for key in secret_keys:
        if config.get(key):
            envelope = encrypt_secret(config[key], tenant_id=user_id)
            if not isinstance(envelope, dict) or envelope.get("algorithm") != "AES-256-GCM":
                raise HTTPException(503, "Plugin secret encryption failed")


async def plugin_defaults(
    connector_type: str,
    request: Request,
    connection_id: str | None = Query(default=None, max_length=128),
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_permission("connectors:use")),
    session: AsyncSession = Depends(get_db_session),
):
    cls = await _allowed_plugin(connector_type, request, session)
    manager = connector_service.connection_manager
    connection = await _existing_connection(manager, connector_type, user.user_id, connection_id)
    fields = plugin_config_fields(cls)
    config = connection.config if connection else {}
    return {
        "connector_type": connector_type,
        "description": cls.CONNECTOR_DESCRIPTION,
        "kind": cls.CONNECTOR_KIND,
        "browse_capability": cls.BROWSE_CAPABILITY,
        "config_fields": fields,
        "connection_id": connection.connection_id if connection else None,
        "config": {
            field["name"]: config[field["name"]]
            for field in fields
            if field["type"] != "secret" and isinstance(config.get(field["name"]), str)
        },
        "secrets_set": {
            field["name"]: bool(config.get(field["name"]))
            for field in fields
            if field["type"] == "secret"
        },
    }


# Client-safe reason a plugin's authenticate() failed. The exception text and the
# source's HTTP status never reach the browser; plugins log those themselves.
_AUTH_FAILURE_DETAIL = {
    "denied": (
        "Connector authentication failed: the source denied access. "
        "Check the account and its permissions."
    ),
    "timeout": (
        "Connector authentication failed: the source did not respond in time. "
        "A server that has just restarted can be slow; try again."
    ),
    "unreachable": (
        "Connector authentication failed: could not reach the source. "
        "Check the URL, DNS, TLS trust and firewall."
    ),
    "invalid": (
        "Connector authentication failed: the configuration was rejected "
        "(for example an unapproved URL or a site path that does not exist). "
        "See the backend log."
    ),
    "unexpected": "Connector authentication failed: the source returned an unexpected response.",
}


def _auth_failure_category(exc: BaseException | None) -> str:
    """Map an authenticate() outcome to a stable category.

    ``None`` means authenticate() returned False, which plugins use for rejected
    credentials. Anything unrecognised is ``failed`` (the generic message).
    """
    if exc is None or isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ConnectionError):
        return "unreachable"
    if isinstance(exc, ValueError | FileNotFoundError):
        return "invalid"
    if isinstance(exc, RuntimeError):
        return "unexpected"
    return "failed"


def _auth_failure(
    connector_type: str, stage: str, exc: BaseException | None = None
) -> HTTPException:
    """Log why a plugin sign-in check failed and build the 400 for the client.

    Only the exception class is logged: its text comes from third-party code
    and could echo user input.
    """
    category = _auth_failure_category(exc)
    logger.warning(
        "Plugin connector authentication failed",
        connector_type=connector_type,
        stage=stage,
        category=category,
        error_type=type(exc).__name__ if exc is not None else None,
    )
    return HTTPException(400, _AUTH_FAILURE_DETAIL.get(category, "Connector authentication failed"))


async def plugin_test(
    connector_type: str,
    request: Request,
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_permission("connectors:create")),
    session: AsyncSession = Depends(get_db_session),
):
    cls = await _allowed_plugin(connector_type, request, session)
    body = await _body(request)
    return await check_plugin_connection(
        connector_type, cls, body, connector_service.connection_manager, user
    )


async def check_plugin_connection(
    connector_type: str, cls, body: PluginConfigBody, manager, user: User
) -> dict[str, str]:
    """Validate a config and sign in with it, without saving anything.

    Shared by the UI's Test button and ``/v1``. Raises HTTPException with a
    client-safe message.
    """
    # Stored secrets fill gaps only when this test names the connection.
    # A test with no id is a new config and must carry its own secrets.
    # A named connection can omit config entirely and reuse what is stored.
    existing = None
    if body.connection_id is not None and body.config is None:
        body.config = {}
    if body.connection_id is not None:
        existing = await _existing_connection(
            manager, connector_type, user.user_id, body.connection_id
        )
    if _reuses_stored_secrets_for_a_new_host(cls, body.config, existing):
        raise HTTPException(422, "Send the credentials again when changing the server URL")
    config = _validated_config(cls, body.config, existing)
    try:
        authenticated = await cls({**config, "user_id": user.user_id}).authenticate()
    except Exception as exc:
        raise _auth_failure(connector_type, "test", exc) from None
    if not authenticated:
        raise _auth_failure(connector_type, "test")
    return {"status": "ok"}


async def plugin_configure(
    connector_type: str,
    request: Request,
    connector_service=Depends(get_connector_service),
    user: User = Depends(require_permission("connectors:create")),
    session: AsyncSession = Depends(get_db_session),
):
    cls = await _allowed_plugin(connector_type, request, session)
    body = await _body(request)
    return await save_plugin_connection(
        connector_type, cls, body, connector_service.connection_manager, user
    )


async def save_plugin_connection(
    connector_type: str,
    cls,
    body: PluginConfigBody,
    manager,
    user: User,
    *,
    create_only: bool = False,
) -> dict[str, str]:
    """Validate, sign in, then create or update the caller's connection.

    Shared by the UI's Save button and ``/v1``. Raises HTTPException with a
    client-safe message. ``create_only`` refuses to update an existing
    connection for this user and connector type, whether it was already
    stored before sign-in or appeared while this request was signing in.
    ``/v1`` create promises 409 instead of replacing stored secrets. The UI
    save leaves ``create_only`` false and still updates.
    """
    existing = await _existing_connection(manager, connector_type, user.user_id, body.connection_id)
    if _reuses_stored_secrets_for_a_new_host(cls, body.config, existing):
        raise HTTPException(422, "Send the credentials again when changing the server URL")
    # Snapshot the stored config this merge was built from. A name-only update
    # authenticates before it writes; another save can rotate secrets in between.
    merged_from = dict(existing.config) if existing and isinstance(existing.config, dict) else None
    config = _validated_config(cls, body.config, existing)
    _require_encryption(cls, config, user.user_id)
    if body.name is not None and (not isinstance(body.name, str) or len(body.name) > 120):
        raise HTTPException(422, "Invalid connection name")
    try:
        authenticated = await cls({**config, "user_id": user.user_id}).authenticate()
    except Exception as exc:
        raise _auth_failure(connector_type, "configure", exc) from None
    if not authenticated:
        raise _auth_failure(connector_type, "configure")

    # Authentication above stays outside the lock so a slow source probe never
    # blocks other saves; only the recheck and the write are serialized.
    async with _creation_lock(user.user_id, connector_type):
        if body.connection_id is None:
            # Recheck under the lock. A create that already saw a connection
            # before sign-in must not update it, and one that appeared during
            # sign-in must not be overwritten either.
            current = await _existing_connection(manager, connector_type, user.user_id, None)
            if current is not None and create_only:
                raise PluginConnectionExists(connector_type, current.connection_id)
            if existing is None and current is not None:
                logger.warning(
                    "Concurrent first-time plugin save detected; updating the existing connection.",
                    connector_type=connector_type,
                    connection_id=current.connection_id,
                )
                existing = current
        if existing:
            connection_id = existing.connection_id
            latest = await manager.get_connection(connection_id)
            if (
                latest is None
                or not latest.is_active
                or latest.user_id != user.user_id
                or latest.connector_type != connector_type
            ):
                raise HTTPException(404, "Connection not found")
            if isinstance(latest.config, dict) and latest.config != merged_from:
                if _reuses_stored_secrets_for_a_new_host(cls, body.config, latest):
                    raise HTTPException(
                        422, "Send the credentials again when changing the server URL"
                    )
                config = _validated_config(cls, body.config, latest)
                _require_encryption(cls, config, user.user_id)
                try:
                    authenticated = await cls({**config, "user_id": user.user_id}).authenticate()
                except Exception as exc:
                    raise _auth_failure(connector_type, "configure", exc) from None
                if not authenticated:
                    raise _auth_failure(connector_type, "configure")
                existing = latest
            logger.info(
                "Updating plugin connection...",
                connector_type=connector_type,
                connection_id=connection_id,
            )
            previous_config, previous_name = existing.config, existing.name
            try:
                updated = await manager.update_connection(
                    connection_id, config=config, name=body.name or existing.name
                )
                if updated is False:
                    raise HTTPException(404, "Connection not found")
            except Exception as error:
                existing.config, existing.name = previous_config, previous_name
                logger.error(
                    "Failed to update plugin connection.",
                    connector_type=connector_type,
                    connection_id=connection_id,
                    error=type(error).__name__,
                )
                raise
            manager.active_connectors.pop(connection_id, None)
            logger.info(
                "Successfully updated plugin connection.",
                connector_type=connector_type,
                connection_id=connection_id,
            )
        else:
            connection_id = str(uuid.uuid4())
            logger.info(
                "Creating plugin connection...",
                connector_type=connector_type,
                user_id=user.user_id,
            )
            connection = ConnectionConfig(
                connection_id=connection_id,
                connector_type=connector_type,
                name=body.name or cls.CONNECTOR_NAME or connector_type,
                config=config,
                user_id=user.user_id,
            )
            manager.connections[connection_id] = connection
            try:
                await manager.save_connections()
            except Exception as error:
                if manager.connections.get(connection_id) is connection:
                    manager.connections.pop(connection_id)
                logger.error(
                    "Failed to persist plugin connection.",
                    connector_type=connector_type,
                    connection_id=connection_id,
                    error=type(error).__name__,
                )
                raise
            logger.info(
                "Successfully created plugin connection.",
                connector_type=connector_type,
                connection_id=connection_id,
            )
    return {"connection_id": connection_id, "status": "connected"}


async def plugin_picker_children(
    connector_type: str,
    connection_id: str,
    request: Request,
    parent_id: str | None = Query(default=None, max_length=2048),
    cursor: str | None = Query(default=None, max_length=2048),
    page_size: int = Query(default=100, ge=1, le=200),
    connector_service=Depends(get_connector_service),
    session_manager=Depends(get_session_manager),
    user: User = Depends(require_permission("connectors:use")),
    session: AsyncSession = Depends(get_db_session),
):
    cls = await _allowed_plugin(connector_type, request, session)
    if cls.BROWSE_CAPABILITY not in ("hierarchical", "flat"):
        raise HTTPException(404, "Picker unavailable")
    manager = connector_service.connection_manager
    await _owned_connection(manager, connector_type, connection_id, user.user_id)
    try:
        connector = await manager.get_connector(connection_id)
    except Exception as exc:
        logger.warning(
            "Plugin connector authentication failed",
            connector_type=connector_type,
            stage="picker",
            category=_auth_failure_category(exc),
            error_type=type(exc).__name__,
        )
        raise HTTPException(502, "Connector authentication failed") from None
    if connector is None:
        raise HTTPException(401, "Connector authentication failed")
    if cls.BROWSE_CAPABILITY == "flat" and parent_id is not None:
        raise HTTPException(400, "Flat connector has no folders")
    try:
        if cls.BROWSE_CAPABILITY == "flat":
            listing = await connector.list_files(page_token=cursor, max_files=page_size)
        else:
            page = await connector.list_children(
                parent_id=parent_id, cursor=cursor, page_size=page_size
            )
    except ValueError:
        raise HTTPException(400, "Invalid browse scope or cursor") from None
    except Exception as exc:
        logger.warning(
            "Plugin connector browse failed",
            connector_type=connector_type,
            category=_auth_failure_category(exc),
            error_type=type(exc).__name__,
        )
        raise HTTPException(502, "Connector browse failed") from None
    if cls.BROWSE_CAPABILITY == "flat":
        if (
            not isinstance(listing, dict)
            or not isinstance(listing.get("files"), list)
            or any(not isinstance(file, dict) for file in listing["files"])
        ):
            raise HTTPException(502, "Invalid connector browse response")
        page = {
            "nodes": [
                {
                    "id": file.get("id"),
                    "parent_id": None,
                    "kind": "file",
                    "name": file.get("name"),
                    **_picker_file_metadata(file),
                }
                for file in listing["files"]
            ],
            "next_cursor": listing.get("next_page_token"),
        }
    if (
        not isinstance(page, dict)
        or not isinstance(page.get("nodes"), list)
        or len(page["nodes"]) > page_size
    ):
        raise HTTPException(502, "Invalid connector browse response")
    next_cursor = page.get("next_cursor")
    if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 2048):
        raise HTTPException(502, "Invalid connector browse response")
    nodes: list[dict[str, Any]] = []
    for node in page["nodes"]:
        if (
            not isinstance(node, dict)
            or not isinstance(node.get("id"), str)
            or not isinstance(node.get("name"), str)
            or node.get("kind") not in ("file", "folder")
            or (node.get("parent_id") is not None and not isinstance(node.get("parent_id"), str))
        ):
            raise HTTPException(502, "Invalid connector browse response")
        nodes.append(
            {
                "id": node["id"],
                "parent_id": node.get("parent_id"),
                "kind": node["kind"],
                "name": node["name"],
                **_picker_file_metadata(node),
            }
        )
    from api.connectors import enrich_plugin_picker_nodes

    try:
        nodes = await enrich_plugin_picker_nodes(
            connector_type, nodes, session_manager, user.user_id, user.jwt_token
        )
    except Exception:
        raise HTTPException(503, "Picker status unavailable") from None
    return {"nodes": nodes, "next_cursor": next_cursor}
