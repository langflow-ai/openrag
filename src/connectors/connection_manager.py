import copy
import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import aiofiles

from utils.logging_config import get_logger

from .base import BaseConnector
from .registry import (
    get_all_secret_keys,
    get_connector_class,
    get_connector_classes,
    get_plugin_connector_class,
    plugin_config_fields,
)

logger = get_logger(__name__)

# A connection created by ``init_oauth`` has no token file until its OAuth
# callback arrives. Within this window a missing token file means "OAuth in
# progress", not "credentials gone", so the connection is left active. The
# callback also re-activates a connection it finds inactive, so a flow that
# outlives the window still completes.
_PENDING_OAUTH_GRACE = timedelta(hours=1)

TokenFileState = Literal["absent", "present", "unknown", "not_applicable"]

# What a failed authentication turned out to mean (see
# ``ConnectionManager._deactivate_if_credentials_gone``). Only ``unexpected``
# is worth a warning: the others are a token the connector itself discarded
# or an OAuth flow that has not completed yet.
CredentialCheckOutcome = Literal[
    "deactivated", "oauth_pending", "credentials_missing", "unexpected"
]


def _plugin_secret_keys(cls: type[BaseConnector] | None) -> set[str]:
    if cls is None:
        return set()
    return set(cls.SECRET_CONFIG_KEYS) | {
        field["name"] for field in plugin_config_fields(cls) if field["type"] == "secret"
    }


class _UnloadableConnection(Exception):
    """A stored connection that must not be loaded; its raw record is preserved."""


@dataclass
class ConnectionConfig:
    """Configuration for a connector connection"""

    connection_id: str
    connector_type: str  # "google_drive", "box", etc.
    name: str  # User-friendly name
    config: dict[str, Any]  # Connector-specific config
    user_id: str | None = None  # For multi-tenant support
    created_at: datetime = None
    last_sync: datetime | None = None
    is_active: bool = True

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.now()


def _parse_webhook_expiration(value: Any) -> datetime | None:
    """Parse a stored webhook expiration into an aware UTC datetime.

    Accepts ISO-8601 strings (Microsoft Graph, including 7-digit fractional
    seconds and trailing 'Z') and epoch-milliseconds (legacy raw Google Drive
    values). Returns None for missing/unparseable values, which callers treat
    as unknown expiry (renew now).
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value) / 1000, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        try:
            return datetime.fromtimestamp(int(text) / 1000, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Graph returns 7-digit fractional seconds; fromisoformat needs <= 6
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _stored_webhook_subscription_id(config: dict[str, Any]) -> Any:
    """Return the persisted webhook id, honoring legacy config aliases."""
    channel_id = config.get("webhook_channel_id")
    if channel_id and channel_id != "no-webhook-configured":
        return channel_id
    subscription_id = config.get("subscription_id")
    if subscription_id and subscription_id != "no-webhook-configured":
        return subscription_id
    return None


class ConnectionManager:
    """Manages multiple connector connections with persistence"""

    def __init__(self, connections_file: str | None = None):
        if connections_file is None:
            data_dir = Path(os.getenv("OPENRAG_DATA_PATH", "data"))
            self.connections_file = data_dir / "connections.json"
        else:
            self.connections_file = Path(connections_file)
        # Ensure data directory exists
        self.connections_file.parent.mkdir(parents=True, exist_ok=True)
        self.connections: dict[str, ConnectionConfig] = {}
        self.active_connectors: dict[str, BaseConnector] = {}
        # Stored records that failed to load, kept in their at-rest form so a
        # save never drops them (e.g. a plugin secret under a rotated key).
        self._unloadable_records: list[dict[str, Any]] = []

    async def load_connections(self):
        """Load connections from persistent storage"""
        from utils.encryption import decrypt_secret, get_master_secret

        needs_encryption_upgrade = False
        decryption_failed = False
        secret_keys = get_all_secret_keys()
        # Plugin keys are resolved per connection below: one wheel's field names
        # must never change how another provider's config is persisted.

        if self.connections_file.exists():
            async with aiofiles.open(self.connections_file) as f:
                data = json.loads(await f.read())

            # Rebuilt on every load so a record fixed since (e.g. key restored)
            # loads normally instead of staying quarantined.
            self._unloadable_records = []
            for conn_data in data.get("connections", []):
                # Snapshot the at-rest form before decryption mutates it, so a
                # record that cannot be loaded is written back byte-for-byte.
                raw = copy.deepcopy(conn_data)
                plugin_cls = None
                try:
                    if not isinstance(conn_data, dict):
                        raise _UnloadableConnection("Connection record is not an object")
                    plugin_cls = get_plugin_connector_class(conn_data.get("connector_type"))
                    plugin_keys = _plugin_secret_keys(plugin_cls)
                    # A disabled plugin has no available schema. Its keys that a
                    # save would not re-encrypt stay opaque, so an unrelated save
                    # cannot write them back decrypted. Known secret keys (e.g.
                    # ibm_credentials' basic_credentials) round-trip safely.
                    unknown_connector = (
                        plugin_cls is None
                        and get_connector_class(conn_data.get("connector_type")) is None
                    )
                    # Decrypt sensitive fields
                    if "config" in conn_data and isinstance(conn_data["config"], dict):
                        for k, v in conn_data["config"].items():
                            keep_opaque = unknown_connector and k not in secret_keys
                            if (
                                not keep_opaque
                                and isinstance(v, dict)
                                and v.get("algorithm") == "AES-256-GCM"
                            ):
                                try:
                                    tenant = conn_data.get("user_id") or "openrag"
                                    conn_data["config"][k] = decrypt_secret(
                                        v, expected_tenant_id=tenant
                                    )
                                except ValueError as e:
                                    if plugin_cls and k in plugin_keys:
                                        raise _UnloadableConnection(
                                            "Cannot decrypt plugin connection secret"
                                        ) from e
                                    logger.error(f"Failed to decrypt connection secret {k}: {e}")
                                    decryption_failed = True
                            elif plugin_cls is not None and k in plugin_keys and v:
                                raise _UnloadableConnection(
                                    "Plugin connection has an unencrypted secret"
                                )
                            elif k in secret_keys and isinstance(v, str) and v:
                                if get_master_secret() is not None:
                                    needs_encryption_upgrade = True

                    # Convert datetime strings back to datetime objects
                    if conn_data.get("created_at"):
                        conn_data["created_at"] = datetime.fromisoformat(conn_data["created_at"])
                    if conn_data.get("last_sync"):
                        conn_data["last_sync"] = datetime.fromisoformat(conn_data["last_sync"])

                    config = ConnectionConfig(**conn_data)
                except Exception as e:
                    # Quarantine this record only: a partial load followed by any
                    # save would otherwise drop every record after it.
                    details = raw if isinstance(raw, dict) else {}
                    logger.error(
                        "Skipping stored connection that cannot be loaded; "
                        "it is preserved unchanged in the connections file",
                        connection_id=details.get("connection_id"),
                        connector_type=details.get("connector_type"),
                        error_type=type(e).__name__,
                        # Plugin failures may involve credential material.
                        **({} if plugin_cls is not None else {"error": str(e)}),
                    )
                    self._unloadable_records.append(raw)
                    decryption_failed = True  # never rewrite the file during this load
                    continue
                self.connections[config.connection_id] = config

            if needs_encryption_upgrade:
                if decryption_failed:
                    logger.warning(
                        "Detected unencrypted connection secrets in %s but skipped "
                        "encryption upgrade because some secrets failed to decrypt.",
                        self.connections_file,
                    )
                else:
                    logger.info(
                        "Upgrading unencrypted connection secrets in %s to AES-256-GCM",
                        self.connections_file,
                    )
                    await self.save_connections()

            # Now that connections are loaded, clean up duplicates
            await self.cleanup_duplicate_connections(remove_duplicates=True)

    async def save_connections(self):
        """Save connections to persistent storage"""
        from utils.encryption import encrypt_secret

        secret_keys = get_all_secret_keys()
        # Keep plugin secret declarations scoped to their own connection type.

        data = {"connections": []}

        for config in self.connections.values():
            plugin_cls = get_plugin_connector_class(config.connector_type)
            plugin_keys = _plugin_secret_keys(plugin_cls)
            conn_data = asdict(config)

            # Encrypt sensitive fields in config
            if "config" in conn_data and isinstance(conn_data["config"], dict):
                for k, v in conn_data["config"].items():
                    if (k in secret_keys or k in plugin_keys) and isinstance(v, str):
                        tenant_id = conn_data.get("user_id") or "openrag"
                        conn_data["config"][k] = encrypt_secret(v, tenant_id=tenant_id)
                        if (
                            plugin_cls is not None
                            and k in plugin_keys
                            and v
                            and not (
                                isinstance(conn_data["config"][k], dict)
                                and conn_data["config"][k].get("algorithm") == "AES-256-GCM"
                            )
                        ):
                            raise RuntimeError(
                                "Plugin secret encryption failed; check OPENRAG_ENCRYPTION_KEY"
                            )
                    elif plugin_cls is not None and k in plugin_keys and v:
                        raise RuntimeError("Plugin secret must be a nonempty string")

            # Convert datetime objects to strings
            if conn_data.get("created_at"):
                conn_data["created_at"] = conn_data["created_at"].isoformat()
            if conn_data.get("last_sync"):
                conn_data["last_sync"] = conn_data["last_sync"].isoformat()
            data["connections"].append(conn_data)

        # Records that could not be loaded are written back verbatim (already in
        # their at-rest form), unless a loaded connection now owns that id.
        for raw in self._unloadable_records:
            raw_id = raw.get("connection_id") if isinstance(raw, dict) else None
            if raw_id is None or raw_id not in self.connections:
                data["connections"].append(raw)

        # A fresh 0600 file avoids exposing credentials through a permissive
        # legacy connections.json mode; replace only after all encryption succeeds.
        fd, temporary_path = tempfile.mkstemp(
            prefix=".connections-", dir=self.connections_file.parent
        )
        os.close(fd)
        try:
            async with aiofiles.open(temporary_path, "w") as f:
                await f.write(json.dumps(data, indent=2))
            os.replace(temporary_path, self.connections_file)
        finally:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)

    async def _get_existing_connection(
        self, connector_type: str, user_id: str | None = None
    ) -> ConnectionConfig | None:
        """Find existing active connection for the same connector type and user"""
        for connection in self.connections.values():
            if (
                connection.connector_type == connector_type
                and connection.user_id == user_id
                and connection.is_active
            ):
                return connection
        return None

    async def upsert_ibm_credentials(
        self, user_id: str, basic_credentials: str, username: str
    ) -> str:
        """Store or update IBM OpenSearch credentials for a user in connections.json.

        Uses connector_type='ibm_credentials' — this entry is a credentials store only
        and is never passed to _create_connector.
        """
        for conn in self.connections.values():
            if (
                conn.connector_type == "ibm_credentials"
                and conn.user_id == user_id
                and conn.is_active
            ):
                conn.config["basic_credentials"] = basic_credentials
                conn.config["username"] = username
                await self.save_connections()
                return conn.connection_id

        conn_id = str(uuid.uuid4())
        new_conn = ConnectionConfig(
            connection_id=conn_id,
            connector_type="ibm_credentials",
            name=f"IBM Credentials ({username})",
            config={"basic_credentials": basic_credentials, "username": username},
            user_id=user_id,
        )
        self.connections[conn_id] = new_conn
        await self.save_connections()
        return conn_id

    async def cleanup_duplicate_connections(self, remove_duplicates=False):
        """
        Clean up duplicate connections, keeping only the most recent connection
        per provider per user

        Args:
            remove_duplicates: If True, physically removes duplicates from connections.json
                            If False (default), just deactivates them
        """
        logger.info("Starting cleanup of duplicate connections")

        # Group connections by (connector_type, user_id)
        grouped_connections = {}

        for connection_id, connection in self.connections.items():
            if not connection.is_active:
                continue  # Skip inactive connections

            key = (connection.connector_type, connection.user_id)

            if key not in grouped_connections:
                grouped_connections[key] = []

            grouped_connections[key].append((connection_id, connection))

        # For each group, keep only the most recent connection
        connections_to_remove = []

        for (connector_type, user_id), connections in grouped_connections.items():
            if len(connections) <= 1:
                continue  # No duplicates

            logger.info(
                f"Found {len(connections)} duplicate connections for {connector_type}, user {user_id}"
            )

            # Sort by created_at, keep the most recent
            connections.sort(key=lambda x: x[1].created_at, reverse=True)

            # Keep the first (most recent), remove/deactivate the rest
            for connection_id, connection in connections[1:]:
                connections_to_remove.append((connection_id, connection))
                logger.info(
                    f"Marking connection {connection_id} for {'removal' if remove_duplicates else 'deactivation'}"
                )

        # Remove or deactivate duplicate connections
        for connection_id, _connection in connections_to_remove:
            if remove_duplicates:
                await self.delete_connection(connection_id)  # Handles token cleanup
            else:
                await self.deactivate_connection(connection_id)

        action = "Removed" if remove_duplicates else "Deactivated"
        logger.info(
            f"Cleanup complete. {action} {len(connections_to_remove)} duplicate connections"
        )
        return len(connections_to_remove)

    async def update_connection(
        self,
        connection_id: str,
        connector_type: str = None,
        name: str = None,
        config: dict[str, Any] = None,
        user_id: str = None,
    ) -> bool:
        """Update an existing connection configuration"""
        if connection_id not in self.connections:
            return False

        connection = self.connections[connection_id]

        # Check if this update is adding authentication and webhooks are configured
        should_setup_webhook = (
            config is not None
            and config.get("token_file")
            and config.get("webhook_url")  # Only if webhook URL is configured
            and not connection.config.get("webhook_channel_id")
            and connection.is_active
        )

        # Update fields if provided
        if connector_type is not None:
            connection.connector_type = connector_type
        if name is not None:
            connection.name = name
        if config is not None:
            connection.config = config
        if user_id is not None:
            connection.user_id = user_id

        await self.save_connections()

        # Setup webhook subscription if this connection just got authenticated with webhook URL
        if should_setup_webhook:
            await self._setup_webhook_for_new_connection(connection_id, connection)

        return True

    async def create_connection(
        self,
        connector_type: str,
        name: str,
        config: dict[str, Any],
        user_id: str | None = None,
    ) -> str:
        """Create a new connection configuration, ensuring only one per provider per user"""

        # Check if we already have an active connection for this provider and user
        existing_connection = await self._get_existing_connection(connector_type, user_id)

        if existing_connection:
            # Check if the existing connection has a valid token
            try:
                connector = self._create_connector(existing_connection)
                if await connector.authenticate():
                    logger.info(
                        f"Using existing valid connection for {connector_type}",
                        connection_id=existing_connection.connection_id,
                    )
                    # Update the existing connection with new config if needed
                    if config != existing_connection.config:
                        logger.info("Updating existing connection config")
                        await self.update_connection(
                            existing_connection.connection_id, config=config
                        )
                    return existing_connection.connection_id
            except Exception as e:
                logger.warning(
                    f"Existing connection authentication failed: {e}",
                    connection_id=existing_connection.connection_id,
                )
                # If authentication fails, we'll create a new connection and clean up the old one

        # Create new connection
        connection_id = str(uuid.uuid4())

        connection_config = ConnectionConfig(
            connection_id=connection_id,
            connector_type=connector_type,
            name=name,
            config=config,
            user_id=user_id,
        )

        self.connections[connection_id] = connection_config

        # Clean up duplicates (will keep the newest, which is the one we just created)
        await self.cleanup_duplicate_connections(remove_duplicates=True)

        await self.save_connections()
        return connection_id

    async def list_connections(
        self, user_id: str | None = None, connector_type: str | None = None
    ) -> list[ConnectionConfig]:
        """List connections, optionally filtered by user or connector type"""
        connections = list(self.connections.values())

        if user_id is not None:
            connections = [c for c in connections if c.user_id == user_id]

        if connector_type is not None:
            connections = [c for c in connections if c.connector_type == connector_type]

        return connections

    async def delete_connection(self, connection_id: str) -> bool:
        """Delete a connection"""
        if connection_id not in self.connections:
            return False

        connection = self.connections[connection_id]

        # Clean up token file if it exists
        if connection.config.get("token_file"):
            token_file = Path(connection.config["token_file"])
            if token_file.exists():
                try:
                    token_file.unlink()
                    logger.info(f"Deleted token file: {token_file}")
                except Exception as e:
                    logger.warning(f"Failed to delete token file {token_file}: {e}")

        # Clean up active connector if exists
        if connection_id in self.active_connectors:
            connector = self.active_connectors[connection_id]
            # Try to cleanup subscriptions if applicable
            try:
                if hasattr(connector, "webhook_channel_id") and connector.webhook_channel_id:
                    await connector.cleanup_subscription(connector.webhook_channel_id)
            except Exception:
                pass  # Best effort cleanup

            del self.active_connectors[connection_id]

        del self.connections[connection_id]
        await self.save_connections()
        return True

    async def get_connector(self, connection_id: str) -> BaseConnector | None:
        """Get an active connector instance"""
        logger.debug(f"Getting connector for connection_id: {connection_id}")

        # Return cached connector if available
        if connection_id in self.active_connectors:
            connector = self.active_connectors[connection_id]
            if connector.is_authenticated:
                logger.debug(f"Returning cached authenticated connector for {connection_id}")
                return connector
            else:
                # Remove unauthenticated connector from cache
                logger.debug(f"Removing unauthenticated connector from cache for {connection_id}")
                del self.active_connectors[connection_id]

        # Try to create and authenticate connector
        connection_config = self.connections.get(connection_id)
        if not connection_config or not connection_config.is_active:
            logger.debug(f"No active connection config found for {connection_id}")
            return None

        logger.debug(f"Creating connector for {connection_config.connector_type}")
        connector = self._create_connector(connection_config)

        logger.debug(f"Attempting authentication for {connection_id}")
        try:
            auth_result = await connector.authenticate()
        except Exception:
            # Callers map the connector's own exception (e.g. a plugin rejecting
            # its settings), so re-raise it unchanged after the dead-credential
            # check; the helper never raises.
            await self._deactivate_if_credentials_gone(connection_id, connection_config)
            raise
        logger.debug(f"Authentication result for {connection_id}: {auth_result}")

        if auth_result:
            self.active_connectors[connection_id] = connector
            # ... rest of the method
            return connector
        else:
            outcome = await self._deactivate_if_credentials_gone(connection_id, connection_config)
            if outcome == "unexpected":
                logger.warning(f"Authentication failed for {connection_id}")
            else:
                # Token file gone (already reported at info/warning by the
                # helper) or OAuth still in progress: expected, and repeated on
                # every request until resolved, so keep it out of WARNING.
                logger.debug(
                    f"Authentication failed for {connection_id}",
                    connector_type=connection_config.connector_type,
                    reason=outcome,
                )
            return None

    @staticmethod
    def _token_file_state(connection: ConnectionConfig) -> TokenFileState:
        """Classify a connection's OAuth token file without reading its contents.

        Only a confirmed ``FileNotFoundError`` inside an existing parent
        directory counts as ``absent``: a missing data directory (e.g. an
        unmounted volume) or an unreadable path is ``unknown``, so it can never
        trigger a deactivation of every connection at once.
        """
        token_file = (connection.config or {}).get("token_file")
        if not isinstance(token_file, str) or not token_file.strip():
            return "not_applicable"

        token_path = Path(token_file)
        try:
            os.stat(token_path)
            return "present"
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(
                "Unable to check connection token file; leaving connection active",
                connection_id=connection.connection_id,
                connector_type=connection.connector_type,
                error=type(e).__name__,
            )
            return "unknown"

        try:
            parent_is_dir = token_path.parent.is_dir()
        except OSError as e:
            logger.warning(
                "Unable to check connection token directory; leaving connection active",
                connection_id=connection.connection_id,
                connector_type=connection.connector_type,
                error=type(e).__name__,
            )
            return "unknown"
        if not parent_is_dir:
            logger.warning(
                "Connection token directory is missing; leaving connection active",
                connection_id=connection.connection_id,
                connector_type=connection.connector_type,
            )
            return "unknown"
        return "absent"

    @staticmethod
    def _is_oauth_pending(connection: ConnectionConfig, now: datetime | None = None) -> bool:
        """Whether the connection is young enough that its OAuth may be in progress.

        ``created_at`` is normally naive local time (``datetime.now()``); an
        aware value is compared in UTC. Anything missing or unparseable is
        treated as not pending, so it cannot pin a dead record active forever.
        """
        created_at = connection.created_at
        if isinstance(created_at, str):
            try:
                created_at = datetime.fromisoformat(created_at)
            except ValueError:
                return False
        if not isinstance(created_at, datetime):
            return False

        if created_at.tzinfo is None:
            current = now if now is not None else datetime.now()
            if current.tzinfo is not None:
                current = current.astimezone().replace(tzinfo=None)
        else:
            current = now if now is not None else datetime.now(UTC)
            if current.tzinfo is None:
                current = current.astimezone(UTC)
        return current - created_at < _PENDING_OAUTH_GRACE

    async def _deactivate_if_credentials_gone(
        self, connection_id: str, connection_config: ConnectionConfig
    ) -> CredentialCheckOutcome:
        """Deactivate a connection whose OAuth token file is confirmed gone.

        An OAuth connector deletes its token file when the stored token can no
        longer be used (missing scopes, corrupt file, revoked refresh token).
        Such a connection can only be recovered by reconnecting, which creates a
        new connection, so leaving it active just makes every caller that walks
        a user's active connections retry a doomed authentication.

        Called only after authentication failed. Never raises. Returns:

        - ``deactivated``: token file gone; the connection is now inactive.
        - ``oauth_pending``: token file not written yet, OAuth may be in progress.
        - ``credentials_missing``: token file gone but deactivating failed.
        - ``unexpected``: the token file is present, not applicable or could
          not be checked, so the failure has some other cause.
        """
        try:
            token_state = self._token_file_state(connection_config)
            if token_state != "absent":
                return "unexpected"
            if self._is_oauth_pending(connection_config):
                logger.debug(
                    "Connection token file absent but OAuth may still be in progress",
                    connection_id=connection_id,
                    connector_type=connection_config.connector_type,
                )
                return "oauth_pending"
        except Exception as e:
            logger.warning(
                "Failed to evaluate connection credentials; leaving connection active",
                connection_id=connection_id,
                connector_type=connection_config.connector_type,
                error=str(e),
            )
            return "unexpected"

        logger.info(
            "Deactivating connection with missing credentials (token file removed); "
            "the user must reconnect",
            connection_id=connection_id,
            connector_type=connection_config.connector_type,
        )
        try:
            deactivated = await self.deactivate_connection(connection_id)
        except Exception as e:
            logger.warning(
                "Failed to deactivate connection with missing credentials",
                connection_id=connection_id,
                connector_type=connection_config.connector_type,
                error=str(e),
            )
            return "credentials_missing"
        if deactivated:
            logger.info(
                "Successfully deactivated connection with missing credentials",
                connection_id=connection_id,
                connector_type=connection_config.connector_type,
            )
        else:
            logger.debug(
                "Connection disappeared before it could be deactivated",
                connection_id=connection_id,
            )
            return "credentials_missing"
        return "deactivated"

    def get_available_connector_types(
        self, user_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Get available connector types with their metadata.

        Each connector class decides its own availability via `is_available`.
        OAuth connectors default to "env credentials present OR user has a saved
        connection"; bucket-kind connectors gate on their own feature flag.
        """
        from utils.run_mode_utils import is_run_mode_saas

        result: dict[str, dict[str, Any]] = {}
        for cls in get_connector_classes():
            plugin = get_plugin_connector_class(cls.CONNECTOR_TYPE) is not None
            if plugin and is_run_mode_saas():
                continue  # Workspace approval for third-party code is not supported in SaaS.
            metadata = {
                "name": cls.CONNECTOR_NAME,
                "description": cls.CONNECTOR_DESCRIPTION,
                "icon": cls.CONNECTOR_ICON,
                "available": True if plugin else cls.is_available(self, user_id),
                "kind": cls.CONNECTOR_KIND,
                "always_connected": cls.ALWAYS_CONNECTED,
            }
            if plugin:
                metadata["config_fields"] = plugin_config_fields(cls)
                metadata["browse_capability"] = cls.BROWSE_CAPABILITY
            result[cls.CONNECTOR_TYPE] = metadata
        return result

    def get_auth_user_principals(self, user: Any) -> list[str]:
        """Return connector ACL principals derivable from the OpenRAG auth user."""
        from utils.group_acl import unique_acl_principals

        principals: list[str] = []
        for connector_cls in get_connector_classes():
            try:
                principals.extend(connector_cls.get_auth_user_principals(user) or [])
            except Exception as e:
                logger.debug(
                    "Connector auth-user principal resolver failed",
                    connector=connector_cls.__name__,
                    error=str(e),
                )
        return unique_acl_principals(principals)

    def _has_saved_credentials_for_user(self, connector_type: str, user_id: str | None) -> bool:
        """Check if user has an active saved connection with usable credentials."""
        for connection in self.connections.values():
            if connection.connector_type != connector_type or not connection.is_active:
                continue
            if user_id is not None and connection.user_id != user_id:
                continue
            try:
                connector = self._create_connector(connection)
                connector.get_client_id()
                connector.get_client_secret()
                return True
            except (ValueError, NotImplementedError, RuntimeError):
                continue
        return False

    def has_env_credentials(self, connector_type: str) -> bool:
        """Check if OAuth connector has credentials configured in environment.

        Returns True if the connector is OAuth-based and has valid environment
        credentials (CLIENT_ID and CLIENT_SECRET), False otherwise.
        """
        try:
            connector_cls = get_connector_class(connector_type)
            if not connector_cls or connector_cls.CONNECTOR_KIND != "oauth":
                return False
            # Try to instantiate and check for credentials
            test_connector = connector_cls({})
            test_connector.get_client_id()
            test_connector.get_client_secret()
            return True
        except Exception:
            return False

    def _create_connector(self, config: ConnectionConfig) -> BaseConnector:
        """Factory method to create connector instances via the registry."""
        try:
            cls = get_connector_class(config.connector_type)
            if cls is None:
                raise ValueError(f"Unknown connector type: {config.connector_type}")
            if get_plugin_connector_class(config.connector_type) is not None:
                if not config.user_id:
                    raise ValueError("Plugin connection requires an owner")
                return cls({**config.config, "user_id": config.user_id})
            return cls(config.config)
        except Exception as e:
            logger.error(f"Failed to create {config.connector_type} connector: {e}")
            raise

    async def update_last_sync(self, connection_id: str):
        """Update the last sync timestamp for a connection"""
        if connection_id in self.connections:
            self.connections[connection_id].last_sync = datetime.now()
            await self.save_connections()

    async def activate_connection(self, connection_id: str) -> bool:
        """Activate a connection"""
        if connection_id in self.connections:
            self.connections[connection_id].is_active = True
            await self.save_connections()
            return True
        return False

    async def deactivate_connection(self, connection_id: str) -> bool:
        """Deactivate a connection"""
        if connection_id in self.connections:
            self.connections[connection_id].is_active = False
            await self.save_connections()

            # Remove from active connectors
            if connection_id in self.active_connectors:
                del self.active_connectors[connection_id]

            return True
        return False

    async def get_connection(self, connection_id: str) -> ConnectionConfig | None:
        """Get connection configuration"""
        return self.connections.get(connection_id)

    async def get_connection_by_webhook_id(self, webhook_id: str) -> ConnectionConfig | None:
        """Find a connection by its webhook/subscription ID"""
        connection = self._find_connection_by_webhook_id(webhook_id)
        if connection:
            return connection

        # The subscription may have been created by another replica or before a
        # restart; re-read the persisted store once before giving up.
        try:
            await self.load_connections()
        except Exception as e:
            logger.error(f"Failed to reload connections for webhook lookup: {e}")
            return None
        return self._find_connection_by_webhook_id(webhook_id)

    def _find_connection_by_webhook_id(self, webhook_id: str) -> ConnectionConfig | None:
        for connection in self.connections.values():
            # Check if the webhook ID is stored in the connection config
            if connection.config.get("webhook_channel_id") == webhook_id:
                return connection
            # Also check for subscription_id (alternative field name)
            if connection.config.get("subscription_id") == webhook_id:
                return connection
        return None

    async def _setup_webhook_if_needed(
        self,
        connection_id: str,
        connection_config: ConnectionConfig,
        connector: BaseConnector,
    ):
        """Setup webhook subscription if not already configured"""
        # Check if webhook is already set up
        if connection_config.config.get("webhook_channel_id") or connection_config.config.get(
            "subscription_id"
        ):
            logger.info("Webhook subscription already exists", connection_id=connection_id)
            return

        # Check if webhook URL is configured
        webhook_url = connection_config.config.get("webhook_url")
        if not webhook_url:
            logger.info(
                "No webhook URL configured, skipping subscription setup",
                connection_id=connection_id,
            )
            return

        try:
            logger.info("Setting up webhook subscription", connection_id=connection_id)
            subscription_id = await connector.setup_subscription()

            # Store the subscription state in connection config and save
            await self._persist_subscription_state(connection_config, connector, subscription_id)

            logger.info(
                "Successfully set up webhook subscription",
                connection_id=connection_id,
                subscription_id=subscription_id,
            )

        except Exception as e:
            logger.error(
                "Failed to setup webhook subscription",
                connection_id=connection_id,
                error=str(e),
            )
            # Don't fail the entire connection setup if webhook fails

    async def _setup_webhook_for_new_connection(
        self, connection_id: str, connection_config: ConnectionConfig
    ):
        """Setup webhook subscription for a newly authenticated connection"""
        try:
            logger.info(
                "Setting up subscription for newly authenticated connection",
                connection_id=connection_id,
            )

            # Create and authenticate connector
            connector = self._create_connector(connection_config)
            if not await connector.authenticate():
                logger.error(
                    "Failed to authenticate connector for webhook setup",
                    connection_id=connection_id,
                )
                return

            # Setup subscription
            subscription_id = await connector.setup_subscription()

            # Store the subscription state in connection config and save
            await self._persist_subscription_state(connection_config, connector, subscription_id)

            logger.info(
                "Successfully set up webhook subscription",
                connection_id=connection_id,
                subscription_id=subscription_id,
            )

        except Exception as e:
            logger.error(
                "Failed to setup webhook subscription for new connection",
                connection_id=connection_id,
                error=str(e),
            )
            # Don't fail the connection setup if webhook fails

    async def _persist_subscription_state(
        self,
        connection_config: ConnectionConfig,
        connector: BaseConnector,
        subscription_id: str,
    ) -> None:
        """Store subscription identifiers/expiration on the connection and save."""
        cfg = connection_config.config
        cfg["webhook_channel_id"] = subscription_id
        cfg["subscription_id"] = subscription_id  # Alternative field
        resource_id = getattr(connector, "webhook_resource_id", None)
        if resource_id:
            cfg["resource_id"] = resource_id
        expiration = getattr(connector, "webhook_expiration", None)
        if expiration:
            cfg["webhook_expiration"] = expiration
        # Google Drive: keep the changes cursor across restarts (the connector
        # reads it from config at construction time)
        page_token = getattr(getattr(connector, "cfg", None), "changes_page_token", None)
        if page_token:
            cfg["changes_page_token"] = page_token
        await self.save_connections()

    async def renew_expiring_subscriptions(self, threshold_seconds: int) -> dict[str, int]:
        """Renew webhook subscriptions that are expired, near expiry, or missing.

        Connections with a webhook_url but no live subscription (failed initial
        setup) are healed here too. Failures are per-connection; one bad
        connection never blocks the rest. Returns counters for logging.
        """
        stats = {"checked": 0, "renewed": 0, "failed": 0, "skipped": 0}
        now = datetime.now(UTC)

        for connection in list(self.connections.values()):
            if not connection.is_active or not connection.config.get("webhook_url"):
                continue

            stats["checked"] += 1

            channel_id = _stored_webhook_subscription_id(connection.config)
            has_subscription = bool(channel_id)
            if has_subscription:
                expiration = _parse_webhook_expiration(connection.config.get("webhook_expiration"))
                if expiration and (expiration - now).total_seconds() > threshold_seconds:
                    stats["skipped"] += 1
                    continue

            try:
                renewed = await self._renew_subscription(connection)
            except Exception as e:
                logger.error(
                    "Webhook subscription renewal failed",
                    connection_id=connection.connection_id,
                    error=str(e),
                )
                renewed = False
            stats["renewed" if renewed else "failed"] += 1

        return stats

    async def _renew_subscription(self, connection: ConnectionConfig) -> bool:
        """Renew (extend or recreate) the webhook subscription for one connection."""
        connector = await self.get_connector(connection.connection_id)
        if not connector:
            logger.warning(
                "Cannot renew webhook subscription: connector authentication failed",
                connection_id=connection.connection_id,
            )
            return False

        old_id = _stored_webhook_subscription_id(connection.config)
        has_old = bool(old_id)

        if has_old:
            # Cheap path: extend in place (Microsoft Graph PATCH). Connectors
            # without in-place renewal (Google Drive) return None.
            new_expiration = await connector.renew_subscription(old_id)
            if new_expiration:
                connection.config["webhook_expiration"] = new_expiration
                await self.save_connections()
                logger.info(
                    "Webhook subscription extended",
                    connection_id=connection.connection_id,
                    expiration=new_expiration,
                )
                return True

            # Recreate only after the old subscription is confirmed stopped.
            # Google Drive requires both channel id and resource_id to stop a
            # channel; if either is missing, creating a replacement would leak
            # duplicate notifications until the old channel expires.
            try:
                cleanup_ok = await connector.cleanup_subscription(old_id)
            except Exception as e:
                logger.warning(
                    "Old webhook subscription cleanup failed; skipping recreation",
                    connection_id=connection.connection_id,
                    subscription_id=old_id,
                    error=str(e),
                )
                return False

            if not cleanup_ok:
                logger.warning(
                    "Old webhook subscription cleanup was not confirmed; skipping recreation",
                    connection_id=connection.connection_id,
                    subscription_id=old_id,
                )
                return False

        subscription_id = await connector.setup_subscription()
        if not subscription_id or subscription_id == "no-webhook-configured":
            logger.warning(
                "Webhook subscription recreation returned no subscription",
                connection_id=connection.connection_id,
            )
            return False

        await self._persist_subscription_state(connection, connector, subscription_id)
        logger.info(
            "Webhook subscription recreated",
            connection_id=connection.connection_id,
            subscription_id=subscription_id,
        )
        return True
