"""A Google grant that Google permanently rejects must not stay "active".

The group/label ACL lookups call Google through ``googleapiclient``, which
refreshes the access token itself. When Google answers ``invalid_grant``
(revoked or expired refresh token) the failure surfaces there, not in
``GoogleDriveOAuth.load_credentials``, so the stored token used to survive and
every principal refresh warned again.

``_execute_google_request`` now turns a permanent refresh failure into
``GoogleGrantRevokedError``; the lookup helpers let it propagate (every other
error is still swallowed); the connector then discards the token file, so the
next ``authenticate()`` fails cleanly and ``ConnectionManager`` deactivates the
connection.
"""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from google.auth.exceptions import RefreshError, TransportError

ROOT = Path(__file__).resolve().parent.parent.parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

INVALID_GRANT = RefreshError(
    "invalid_grant: Token has been expired or revoked.",
    {"error": "invalid_grant"},
    retryable=False,
)


class _Credentials:
    id_token = jwt.encode(
        {"email": "user@example.com"}, "google-test-secret-with-32-bytes", algorithm="HS256"
    )


class _Request:
    def __init__(self, error: Exception | None = None, response: dict | None = None):
        self._error = error
        self._response = response or {}

    def execute(self):
        if self._error is not None:
            raise self._error
        return self._response


def _fake_build(error: Exception | None):
    """Cloud Identity and Directory clients whose requests fail with ``error``."""

    class _Service:
        def groups(self):
            return self

        def memberships(self):
            return self

        def searchTransitiveGroups(self, **kwargs):
            return _Request(error)

        def list(self, **kwargs):
            return _Request(error)

    return lambda *args, **kwargs: _Service()


# --------------------------------------------------------- request wrapper


@pytest.mark.asyncio
async def test_permanent_refresh_failure_becomes_grant_revoked():
    from connectors.google_drive_acl import GoogleGrantRevokedError, _execute_google_request

    with pytest.raises(GoogleGrantRevokedError) as exc_info:
        await _execute_google_request(_Request(INVALID_GRANT))

    assert exc_info.value.__cause__ is INVALID_GRANT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        RefreshError("server_error", {"error": "server_error"}, retryable=True),
        TransportError("network down"),
        RuntimeError("boom"),
    ],
)
async def test_other_request_errors_are_not_grant_revoked(error):
    from connectors.google_drive_acl import _execute_google_request

    with pytest.raises(type(error)) as exc_info:
        await _execute_google_request(_Request(error))

    assert exc_info.value is error


# ------------------------------------------------------------ lookup helpers


@pytest.mark.asyncio
async def test_group_roles_lookup_propagates_revoked_grant(monkeypatch):
    from connectors.google_drive_acl import (
        GoogleGrantRevokedError,
        get_current_user_google_group_roles,
    )

    monkeypatch.setattr("connectors.google_drive_acl.build", _fake_build(INVALID_GRANT))

    with pytest.raises(GoogleGrantRevokedError):
        await get_current_user_google_group_roles(None, _Credentials())


@pytest.mark.asyncio
async def test_principal_labels_lookup_propagates_revoked_grant(monkeypatch):
    from connectors.google_drive_acl import (
        GoogleGrantRevokedError,
        get_current_user_google_principal_labels,
    )

    monkeypatch.setattr("connectors.google_drive_acl.build", _fake_build(INVALID_GRANT))

    with pytest.raises(GoogleGrantRevokedError):
        await get_current_user_google_principal_labels(None, _Credentials())


@pytest.mark.asyncio
async def test_user_email_lookup_propagates_revoked_grant():
    """No id_token, so the email comes from ``drive.about().get()``."""
    from connectors.google_drive_acl import (
        GoogleGrantRevokedError,
        get_current_user_google_principals,
    )

    drive = MagicMock()
    drive.about.return_value.get.return_value = _Request(INVALID_GRANT)

    with pytest.raises(GoogleGrantRevokedError):
        await get_current_user_google_principals(drive, MagicMock(id_token=None))


@pytest.mark.asyncio
async def test_other_lookup_errors_are_still_swallowed(monkeypatch):
    """Only a dead grant escapes; a transient failure keeps returning ``[]``."""
    from connectors.google_drive_acl import (
        get_current_user_google_group_roles,
        get_current_user_google_principal_labels,
    )

    monkeypatch.setattr(
        "connectors.google_drive_acl.build", _fake_build(TransportError("network down"))
    )

    assert await get_current_user_google_group_roles(None, _Credentials()) == []
    labels = await get_current_user_google_principal_labels(None, _Credentials())
    # Only the current user's own label remains; no group labels.
    assert [label["kind"] for label in labels] == ["user"]


# ---------------------------------------------------------------- connector


def _connector(oauth):
    from connectors.google_drive.connector import GoogleDriveConnector

    connector = GoogleDriveConnector.__new__(GoogleDriveConnector)
    connector.oauth = oauth
    connector.creds = MagicMock()
    connector.service = MagicMock()
    connector._authenticated = True
    return connector


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "patched"),
    [
        ("get_current_user_group_roles", "get_current_user_google_group_roles"),
        ("get_current_user_principals", "get_current_user_google_principals"),
        ("get_current_user_principal_labels", "get_current_user_google_principal_labels"),
    ],
)
async def test_connector_discards_revoked_grant(monkeypatch, method, patched):
    from connectors.google_drive_acl import GoogleGrantRevokedError

    monkeypatch.setattr(
        f"connectors.google_drive.connector.{patched}",
        AsyncMock(side_effect=GoogleGrantRevokedError("invalid_grant")),
    )
    oauth = MagicMock()
    connector = _connector(oauth)

    assert await getattr(connector, method)() == []

    oauth.discard_stored_credentials.assert_called_once_with()
    # The manager evicts a connector that is no longer authenticated.
    assert connector.is_authenticated is False
    assert connector.service is None
    assert connector.creds is None


@pytest.mark.asyncio
async def test_connector_survives_failing_token_removal(monkeypatch):
    from connectors.google_drive_acl import GoogleGrantRevokedError

    monkeypatch.setattr(
        "connectors.google_drive.connector.get_current_user_google_group_roles",
        AsyncMock(side_effect=GoogleGrantRevokedError("invalid_grant")),
    )
    oauth = MagicMock()
    oauth.discard_stored_credentials.side_effect = OSError("read-only filesystem")
    connector = _connector(oauth)

    assert await connector.get_current_user_group_roles() == []
    assert connector.is_authenticated is False


@pytest.mark.asyncio
async def test_connector_keeps_grant_on_other_errors(monkeypatch):
    monkeypatch.setattr(
        "connectors.google_drive.connector.get_current_user_google_group_roles",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    oauth = MagicMock()
    connector = _connector(oauth)

    with pytest.raises(RuntimeError):
        await connector.get_current_user_group_roles()

    oauth.discard_stored_credentials.assert_not_called()
    assert connector.is_authenticated is True


# -------------------------------------------------------------- oauth + manager


def test_discard_stored_credentials_removes_token_file(tmp_path):
    from connectors.google_drive.oauth import GoogleDriveOAuth

    token_file = tmp_path / "token.json"
    token_file.write_text("{}")
    oauth = GoogleDriveOAuth(client_id="id", client_secret="secret", token_file=str(token_file))
    oauth.creds = MagicMock()

    oauth.discard_stored_credentials()

    assert not token_file.exists()
    assert oauth.creds is None
    # Idempotent: a second call on a missing file is fine.
    oauth.discard_stored_credentials()


@pytest.mark.asyncio
async def test_manager_deactivates_connection_after_grant_is_discarded(tmp_path):
    """End to end: lookup hits invalid_grant, then the next get_connector deactivates it."""
    from datetime import datetime, timedelta

    from connectors.connection_manager import ConnectionConfig, ConnectionManager

    token_file = tmp_path / "token.json"
    token_file.write_text("{}")

    class _Connector:
        """Authenticates while its token file exists, like the real connector."""

        def __init__(self):
            self.is_authenticated = False

        async def authenticate(self) -> bool:
            self.is_authenticated = token_file.exists()
            return self.is_authenticated

    manager = ConnectionManager(connections_file=str(tmp_path / "connections.json"))
    manager._create_connector = MagicMock(side_effect=lambda _config: _Connector())
    manager.connections["conn-1"] = ConnectionConfig(
        connection_id="conn-1",
        connector_type="google_drive",
        name="Google Drive",
        config={"token_file": str(token_file), "purpose": "data_source"},
        user_id="user-1",
        created_at=datetime.now() - timedelta(days=2),
    )

    connector = await manager.get_connector("conn-1")
    assert connector is not None

    # What the connector does after Google answers invalid_grant.
    token_file.unlink()
    connector.is_authenticated = False

    assert await manager.get_connector("conn-1") is None
    assert manager.connections["conn-1"].is_active is False
