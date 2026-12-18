"""OpenRAG SDK connectors client."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .exceptions import ValidationError
from .models import (
    ConnectionTestResponse,
    ConnectorConnectionResponse,
    ConnectorListResponse,
    ConnectorSyncResponse,
    IngestTaskStatus,
)

if TYPE_CHECKING:
    from .client import OpenRAGClient


def _path(connector_type: str, *parts: str) -> str:
    segments = [quote(connector_type, safe=""), *(quote(p, safe="") for p in parts)]
    return "/api/v1/connectors/" + "/".join(segments)


class ConnectorsClient:
    """Client for connector sync and connection operations."""

    def __init__(self, client: OpenRAGClient):
        self._client = client

    async def list(self) -> ConnectorListResponse:
        """
        List connector types, what each can sync, and your connections.

        Returns:
            ConnectorListResponse. Connection config and secrets are never
            included.
        """
        response = await self._client._request("GET", "/api/v1/connectors")
        return ConnectorListResponse(**response.json())

    async def sync(
        self,
        connector_type: str,
        *,
        connection_id: str | None = None,
        selected_files: list[str | dict[str, Any]] | None = None,
        bucket_filter: list[str] | None = None,
        sync_all: bool = False,
        max_files: int | None = None,
        replace_duplicates: bool = False,
        filter_ids: list[str] | None = None,
    ) -> ConnectorSyncResponse:
        """
        Start a sync for a connector type.

        Pass at most one scope: selected_files, bucket_filter or sync_all.
        With none, the files already indexed from this connector are re-synced.
        The scopes a type supports are in capabilities.sync_scopes from list().

        Args:
            connector_type: Connector type, e.g. "sharepoint_onprem".
            connection_id: The connection to sync. Defaults to the first of
                your active connections that signs in. Required with
                selected_files for plugin connectors.
            selected_files: File IDs (or file dicts) to sync.
            bucket_filter: Buckets to sync (bucket connectors only).
            sync_all: Sync everything the connection can reach.
            max_files: Upper bound on files to sync.
            replace_duplicates: Re-ingest files that are already indexed.
            filter_ids: Knowledge filter IDs to label the synced documents with.

        Returns:
            ConnectorSyncResponse with task_ids, or status "no_files".

        Raises:
            NotFoundError: Unknown connector type, or no working connection.
            ValidationError: Unsupported scope, unknown field or invalid filter.
            AuthenticationError: Not allowed to use this connector.
        """
        body: dict[str, Any] = {}
        if connection_id is not None:
            body["connection_id"] = connection_id
        if selected_files is not None:
            if not selected_files:
                raise ValidationError("selected_files must list at least one file")
            body["selected_files"] = list(selected_files)
        if bucket_filter is not None:
            if not bucket_filter:
                raise ValidationError("bucket_filter must list at least one bucket")
            body["bucket_filter"] = list(bucket_filter)
        if sync_all:
            body["sync_all"] = True
        if max_files is not None:
            body["max_files"] = max_files
        if replace_duplicates:
            body["replace_duplicates"] = True
        if filter_ids:
            body["filter_ids"] = list(filter_ids)

        response = await self._client._request(
            "POST", _path(connector_type, "sync"), json=body
        )
        return ConnectorSyncResponse(**response.json())

    async def wait(
        self,
        result: ConnectorSyncResponse,
        *,
        poll_interval: float = 1.0,
        timeout: float = 600.0,
    ) -> list[IngestTaskStatus]:
        """
        Wait for every task a sync started.

        Args:
            result: The response from sync().
            poll_interval: Seconds between status checks.
            timeout: Maximum seconds to wait for all tasks together.

        Returns:
            Final IngestTaskStatus of each task, in task_ids order. Empty when
            the sync had no files.

        Raises:
            TimeoutError: If the tasks don't all finish within timeout.
        """
        deadline = time.monotonic() + timeout
        statuses = []
        for task_id in result.task_ids:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Connector sync tasks did not complete within {timeout}s"
                )
            statuses.append(
                await self._client.documents.wait_for_task(
                    task_id, poll_interval=poll_interval, timeout=remaining
                )
            )
        return statuses

    async def create_connection(
        self,
        connector_type: str,
        *,
        config: dict[str, Any],
        name: str | None = None,
    ) -> ConnectorConnectionResponse:
        """
        Create your connection for a connector type.

        Only types with capabilities.connection_api (plugin connectors such as
        SharePoint on-prem) accept this; the fields are in config_fields from
        list(). The config is signed in before it is saved, and secrets are
        stored encrypted and never returned.

        Args:
            connector_type: Connector type, e.g. "sharepoint_onprem".
            config: Field values, secrets included.
            name: Display name for the connection.

        Returns:
            ConnectorConnectionResponse with the new connection_id.

        Raises:
            ValidationError: Sign-in failed, or the config has a missing field,
                an unknown field, or half of a credential pair.
            NotFoundError: The type doesn't accept connections through the API.
            OpenRAGError: 409 if you already have a connection for this type.
                ``error.connection_id`` is the existing connection; pass it to
                update_connection.
        """
        body: dict[str, Any] = {"config": config}
        if name is not None:
            body["name"] = name
        response = await self._client._request(
            "POST", _path(connector_type, "connections"), json=body
        )
        return ConnectorConnectionResponse(**response.json())

    async def update_connection(
        self,
        connector_type: str,
        connection_id: str,
        *,
        config: dict[str, Any] | None = None,
        name: str | None = None,
    ) -> ConnectorConnectionResponse:
        """
        Update a connection.

        Fields left out of config, and secret fields sent empty, keep their
        stored value. The merged config is signed in again before it is saved.

        Args:
            connector_type: Connector type, e.g. "sharepoint_onprem".
            connection_id: The connection to update.
            config: Field values to change.
            name: New display name.

        Returns:
            ConnectorConnectionResponse.

        Raises:
            NotFoundError: No such connection of yours.
            ValidationError: Sign-in failed.
        """
        body: dict[str, Any] = {}
        if config is not None:
            body["config"] = config
        if name is not None:
            body["name"] = name
        response = await self._client._request(
            "PATCH",
            _path(connector_type, "connections", connection_id),
            json=body,
        )
        return ConnectorConnectionResponse(**response.json())

    async def test_connection(
        self,
        connector_type: str,
        *,
        config: dict[str, Any] | None = None,
        connection_id: str | None = None,
    ) -> ConnectionTestResponse:
        """
        Check a config against the source without saving it.

        Args:
            connector_type: Connector type, e.g. "sharepoint_onprem".
            config: Field values to check.
            connection_id: Fill the fields config leaves out from this
                stored connection, so it can be re-checked without resending
                secrets.

        Returns:
            ConnectionTestResponse with status "ok".

        Raises:
            ValidationError: Sign-in failed.
        """
        body: dict[str, Any] = {"config": config or {}}
        if connection_id is not None:
            body["connection_id"] = connection_id
        response = await self._client._request(
            "POST", _path(connector_type, "connections", "test"), json=body
        )
        return ConnectionTestResponse(**response.json())
