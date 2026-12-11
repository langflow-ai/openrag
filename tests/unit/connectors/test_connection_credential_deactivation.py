"""Deactivating OAuth connections whose token file is gone.

An OAuth connector deletes its token file when the stored token can no longer
be used (missing scopes, corrupt file, revoked refresh token). The connection
record used to stay ``is_active=True`` forever, so every caller that walks a
user's active connections (DLS principal refresh runs on every request)
rebuilt the connector and logged ``Authentication failed`` again.

``ConnectionManager.get_connector`` now deactivates such a connection after a
failed authentication, but only when the token file is *confirmed* gone and the
connection is past its OAuth grace window; the OAuth callback re-activates a
connection it finds inactive.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from connectors import connection_manager as connection_manager_module
from connectors.connection_manager import ConnectionConfig, ConnectionManager

OLD = datetime.now() - timedelta(days=2)


class _StubConnector:
    """Minimal connector: authenticate() returns or raises what the test says."""

    def __init__(self, auth_result=False, auth_error: Exception | None = None):
        self._auth_result = auth_result
        self._auth_error = auth_error
        self.is_authenticated = bool(auth_result)

    async def authenticate(self) -> bool:
        if self._auth_error is not None:
            raise self._auth_error
        return self._auth_result


def _manager(tmp_path: Path, connector: _StubConnector) -> ConnectionManager:
    manager = ConnectionManager(connections_file=str(tmp_path / "connections.json"))
    manager._create_connector = MagicMock(return_value=connector)
    return manager


def _add_connection(
    manager: ConnectionManager,
    token_file: str | None,
    created_at: datetime | None = OLD,
    connection_id: str = "conn-1",
) -> ConnectionConfig:
    config: dict = {"connector_type": "google_drive", "purpose": "data_source"}
    if token_file is not None:
        config["token_file"] = token_file
    connection = ConnectionConfig(
        connection_id=connection_id,
        connector_type="google_drive",
        name="Google Drive",
        config=config,
        user_id="user-1",
        created_at=created_at,
    )
    manager.connections[connection_id] = connection
    return connection


def _persisted_is_active(manager: ConnectionManager, connection_id: str) -> bool:
    data = json.loads(Path(manager.connections_file).read_text())
    records = {c["connection_id"]: c for c in data["connections"]}
    return records[connection_id]["is_active"]


# ---------------------------------------------------------------------------
# Deactivation happens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_token_file_deactivates_and_persists(tmp_path):
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))
    manager.active_connectors["conn-1"] = _StubConnector(auth_result=False)

    assert await manager.get_connector("conn-1") is None

    assert manager.connections["conn-1"].is_active is False
    assert "conn-1" not in manager.active_connectors
    assert _persisted_is_active(manager, "conn-1") is False


@pytest.mark.asyncio
async def test_deactivated_connection_is_not_retried(tmp_path):
    connector = _StubConnector(auth_result=False)
    manager = _manager(tmp_path, connector)
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))

    assert await manager.get_connector("conn-1") is None
    assert await manager.get_connector("conn-1") is None

    # The second lookup short-circuits on is_active; no connector is rebuilt.
    assert manager._create_connector.call_count == 1


@pytest.mark.asyncio
async def test_authenticate_exception_deactivates_and_reraises(tmp_path):
    error = ValueError("settings rejected")
    manager = _manager(tmp_path, _StubConnector(auth_error=error))
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))

    with pytest.raises(ValueError, match="settings rejected") as raised:
        await manager.get_connector("conn-1")

    assert raised.value is error
    assert manager.connections["conn-1"].is_active is False


@pytest.mark.asyncio
async def test_aware_created_at_past_grace_deactivates(tmp_path):
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(
        manager,
        str(tmp_path / "google_drive_token.json"),
        created_at=datetime.now(UTC) - timedelta(days=1),
    )

    assert await manager.get_connector("conn-1") is None
    assert manager.connections["conn-1"].is_active is False


# ---------------------------------------------------------------------------
# Deactivation is refused (fail safe)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_file_present_stays_active(tmp_path):
    token_file = tmp_path / "google_drive_token.json"
    token_file.write_text("{}")
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(token_file))

    assert await manager.get_connector("conn-1") is None

    assert manager.connections["conn-1"].is_active is True
    assert token_file.exists()


@pytest.mark.asyncio
async def test_oauth_in_progress_stays_active(tmp_path):
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(
        manager,
        str(tmp_path / "google_drive_token.json"),
        created_at=datetime.now() - timedelta(minutes=5),
    )

    assert await manager.get_connector("conn-1") is None
    assert manager.connections["conn-1"].is_active is True


@pytest.mark.asyncio
async def test_missing_token_directory_stays_active(tmp_path):
    """An unmounted data volume must not deactivate every connection."""
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(tmp_path / "not-mounted" / "google_drive_token.json"))

    assert await manager.get_connector("conn-1") is None
    assert manager.connections["conn-1"].is_active is True


@pytest.mark.asyncio
async def test_unreadable_token_path_stays_active(tmp_path, monkeypatch):
    real_stat = os.stat
    token_file = str(tmp_path / "google_drive_token.json")

    def _stat(path, *args, **kwargs):
        if str(path) == token_file:
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(connection_manager_module.os, "stat", _stat)
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, token_file)

    assert await manager.get_connector("conn-1") is None
    assert manager.connections["conn-1"].is_active is True


@pytest.mark.asyncio
async def test_connection_without_token_file_stays_active(tmp_path):
    """Plugin, bucket and direct-auth connections have no token file."""
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, token_file=None)

    assert await manager.get_connector("conn-1") is None
    assert manager.connections["conn-1"].is_active is True


@pytest.mark.asyncio
async def test_successful_authentication_never_deactivates(tmp_path):
    connector = _StubConnector(auth_result=True)
    manager = _manager(tmp_path, connector)
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))

    assert await manager.get_connector("conn-1") is connector
    assert manager.connections["conn-1"].is_active is True


@pytest.mark.asyncio
async def test_save_failure_is_swallowed(tmp_path):
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))
    manager.save_connections = AsyncMock(side_effect=OSError("disk full"))

    assert await manager.get_connector("conn-1") is None


@pytest.mark.asyncio
async def test_save_failure_does_not_mask_authenticate_exception(tmp_path):
    manager = _manager(tmp_path, _StubConnector(auth_error=RuntimeError("auth boom")))
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))
    manager.save_connections = AsyncMock(side_effect=OSError("disk full"))

    with pytest.raises(RuntimeError, match="auth boom"):
        await manager.get_connector("conn-1")


# ---------------------------------------------------------------------------
# _is_oauth_pending edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "created_at,expected",
    [
        (datetime.now() - timedelta(minutes=1), True),
        (datetime.now() - timedelta(hours=2), False),
        (datetime.now(UTC) - timedelta(minutes=1), True),
        ((datetime.now() - timedelta(minutes=1)).isoformat(), True),
        ("not-a-date", False),
        (None, False),
    ],
)
def test_is_oauth_pending(created_at, expected):
    connection = ConnectionConfig(
        connection_id="c", connector_type="google_drive", name="n", config={}
    )
    connection.created_at = created_at  # bypass __post_init__ defaulting

    assert ConnectionManager._is_oauth_pending(connection) is expected


# ---------------------------------------------------------------------------
# OAuth callback re-activates a connection deactivated mid-flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_callback_reactivates_before_purpose_handler(tmp_path, monkeypatch):
    import httpx

    import connectors.google_drive.oauth as google_oauth
    from services.auth_service import AuthService

    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(google_oauth, "_verify_id_token", lambda _token: None)

    class _FakeTokenClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            return httpx.Response(
                200,
                json={
                    "access_token": "access",
                    "refresh_token": "refresh",
                    "expires_in": 3600,
                    "scope": " ".join(google_oauth.GoogleDriveOAuth.SCOPES),
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeTokenClient)

    manager = ConnectionManager(connections_file=str(tmp_path / "connections.json"))
    connection = _add_connection(manager, str(tmp_path / "google_drive_token.json"))
    connection.config["redirect_uri"] = "http://localhost:3000/auth/callback"
    connection.is_active = False

    connector_service = MagicMock()
    connector_service.connection_manager = manager
    service = AuthService(session_manager=MagicMock(), connector_service=connector_service)

    seen_active: list[bool] = []

    async def _record(connection_id, connection_config):
        seen_active.append(manager.connections[connection_id].is_active)
        return {"status": "authenticated"}

    service._handle_data_source_auth = _record

    result = await service.handle_oauth_callback("conn-1", "auth-code")

    assert result == {"status": "authenticated"}
    assert seen_active == [True]
    assert _persisted_is_active(manager, "conn-1") is True
    assert (tmp_path / "google_drive_token.json").exists()


@pytest.mark.asyncio
async def test_reactivation_failure_is_swallowed():
    from services.auth_service import AuthService

    manager = MagicMock()
    manager.activate_connection = AsyncMock(side_effect=OSError("disk full"))
    connector_service = MagicMock()
    connector_service.connection_manager = manager
    service = AuthService(session_manager=MagicMock(), connector_service=connector_service)

    connection_config = MagicMock(is_active=False, connector_type="google_drive")

    await service._reactivate_connection_if_inactive("conn-1", connection_config)

    manager.activate_connection.assert_awaited_once_with("conn-1")


@pytest.mark.asyncio
async def test_active_connection_is_not_reactivated():
    from services.auth_service import AuthService

    manager = MagicMock()
    manager.activate_connection = AsyncMock()
    connector_service = MagicMock()
    connector_service.connection_manager = manager
    service = AuthService(session_manager=MagicMock(), connector_service=connector_service)

    await service._reactivate_connection_if_inactive(
        "conn-1", MagicMock(is_active=True, connector_type="google_drive")
    )

    manager.activate_connection.assert_not_awaited()


# ---------------------------------------------------------------------------
# "Authentication failed" log level: WARNING only for unexpected failures
# ---------------------------------------------------------------------------


def _auth_failed_calls(mock_method) -> list:
    return [
        c for c in mock_method.call_args_list if c.args and "Authentication failed" in c.args[0]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "created_at,expected_reason",
    [
        (OLD, "deactivated"),
        (datetime.now() - timedelta(minutes=5), "oauth_pending"),
    ],
)
async def test_expected_auth_failure_logs_at_debug(
    tmp_path, monkeypatch, created_at, expected_reason
):
    mock_logger = MagicMock()
    monkeypatch.setattr(connection_manager_module, "logger", mock_logger)
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(tmp_path / "google_drive_token.json"), created_at=created_at)

    assert await manager.get_connector("conn-1") is None

    assert _auth_failed_calls(mock_logger.warning) == []
    debug_calls = _auth_failed_calls(mock_logger.debug)
    assert len(debug_calls) == 1
    assert debug_calls[0].kwargs["reason"] == expected_reason


@pytest.mark.asyncio
async def test_deactivation_save_failure_still_not_an_auth_warning(tmp_path, monkeypatch):
    """The helper warns about the failed save; the auth failure itself is expected."""
    mock_logger = MagicMock()
    monkeypatch.setattr(connection_manager_module, "logger", mock_logger)
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(tmp_path / "google_drive_token.json"))
    manager.save_connections = AsyncMock(side_effect=OSError("disk full"))

    assert await manager.get_connector("conn-1") is None

    assert _auth_failed_calls(mock_logger.warning) == []
    assert _auth_failed_calls(mock_logger.debug)[0].kwargs["reason"] == "credentials_missing"
    assert any("Failed to deactivate" in c.args[0] for c in mock_logger.warning.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("token_file_exists", [True, False])
async def test_unexpected_auth_failure_still_warns(tmp_path, monkeypatch, token_file_exists):
    """Token present (or no token file at all): the failure has another cause."""
    mock_logger = MagicMock()
    monkeypatch.setattr(connection_manager_module, "logger", mock_logger)
    token_file = tmp_path / "google_drive_token.json"
    if token_file_exists:
        token_file.write_text("{}")
    manager = _manager(tmp_path, _StubConnector(auth_result=False))
    _add_connection(manager, str(token_file) if token_file_exists else None)

    assert await manager.get_connector("conn-1") is None

    assert len(_auth_failed_calls(mock_logger.warning)) == 1
    assert _auth_failed_calls(mock_logger.debug) == []
