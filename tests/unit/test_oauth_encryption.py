import json

import pytest
from google.auth.exceptions import RefreshError, TransportError

from connectors.google_drive.oauth import GoogleDriveOAuth
from connectors.onedrive.oauth import OneDriveOAuth


@pytest.mark.asyncio
async def test_google_drive_auth_upgrade(tmp_path, monkeypatch):
    """Test that Google Drive credentials are encrypted on load if not already."""
    import utils.encryption

    # Reset internal cache to ensure it reads from env
    utils.encryption._cached_master_secret = None
    monkeypatch.setenv(
        "OPENRAG_ENCRYPTION_KEY",
        "dGVzdC1rZXktMzItYnl0ZXMtZm9yLXVuaXQtdGVzdGluZy1vbmx5",
    )  # 32-byte base64

    print("Testing Google Drive Auth Upgrade...")
    g_token_path = tmp_path / "fake_gdrive_token.json"
    g_plain = {
        "token": "fake-google-token",
        "refresh_token": "fake-refresh",
        "scopes": GoogleDriveOAuth.SCOPES,
        "expiry": "2028-03-02T15:46:11.368083",
    }
    with open(g_token_path, "w") as f:
        json.dump(g_plain, f)

    g_oauth = GoogleDriveOAuth(client_id="abc", client_secret="def", token_file=str(g_token_path))
    await g_oauth.load_credentials()

    # Check if upgraded
    with open(g_token_path) as f:
        upgraded = json.load(f)
    assert "algorithm" in upgraded and upgraded["algorithm"] == "AES-256-GCM"
    print("Google Drive Auth OK")


@pytest.mark.asyncio
async def test_google_drive_auth_missing_scopes_forces_reauth(tmp_path, monkeypatch):
    import utils.encryption

    utils.encryption._cached_master_secret = None
    monkeypatch.setenv(
        "OPENRAG_ENCRYPTION_KEY",
        "dGVzdC1rZXktMzItYnl0ZXMtZm9yLXVuaXQtdGVzdGluZy1vbmx5",
    )

    g_token_path = tmp_path / "fake_gdrive_token.json"
    g_plain = {
        "token": "old-google-token",
        "refresh_token": "old-refresh",
        "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
        "expiry": "2028-03-02T15:46:11.368083",
    }
    with open(g_token_path, "w") as f:
        json.dump(g_plain, f)

    g_oauth = GoogleDriveOAuth(client_id="abc", client_secret="def", token_file=str(g_token_path))

    assert await g_oauth.load_credentials() is None
    assert g_oauth.creds is None
    assert not g_token_path.exists()


@pytest.mark.asyncio
async def test_google_drive_auth_allows_missing_optional_group_scopes(tmp_path, monkeypatch):
    import utils.encryption

    utils.encryption._cached_master_secret = None
    monkeypatch.setenv(
        "OPENRAG_ENCRYPTION_KEY",
        "dGVzdC1rZXktMzItYnl0ZXMtZm9yLXVuaXQtdGVzdGluZy1vbmx5",
    )

    g_token_path = tmp_path / "fake_gdrive_token.json"
    g_plain = {
        "token": "google-token",
        "refresh_token": "refresh",
        "scopes": GoogleDriveOAuth.REQUIRED_SCOPES,
        "expiry": "2028-03-02T15:46:11.368083",
    }
    with open(g_token_path, "w") as f:
        json.dump(g_plain, f)

    g_oauth = GoogleDriveOAuth(client_id="abc", client_secret="def", token_file=str(g_token_path))

    assert await g_oauth.load_credentials() is not None
    assert g_oauth.creds is not None
    assert g_token_path.exists()


@pytest.mark.asyncio
async def test_msal_auth_upgrade(tmp_path, monkeypatch):
    """Test that MSAL credentials are encrypted on load if not already."""
    import utils.encryption

    # Reset internal cache to ensure it reads from env
    utils.encryption._cached_master_secret = None
    monkeypatch.setenv(
        "OPENRAG_ENCRYPTION_KEY",
        "dGVzdC1rZXktMzItYnl0ZXMtZm9yLXVuaXQtdGVzdGluZy1vbmx5",
    )  # 32-byte base64

    print("Testing MSAL Auth Upgrade...")
    m_token_path = tmp_path / "fake_msal_token.json"
    m_plain = {"refresh_token": "legacy-flat-refresh-token"}
    with open(m_token_path, "w") as f:
        json.dump(m_plain, f)

    m_oauth = OneDriveOAuth(client_id="abc", client_secret="def", token_file=str(m_token_path))

    # We monkey patch MSAL acquire_token_by_refresh_token to pretend it worked
    m_oauth.app.acquire_token_by_refresh_token = lambda refresh_token, scopes: {
        "access_token": "new-access-token"
    }
    m_oauth.app.get_accounts = lambda: [{"username": "fake-user"}]

    result = await m_oauth.load_credentials()
    assert result

    with open(m_token_path) as f:
        upgraded_m = json.load(f)
    assert "algorithm" in upgraded_m and upgraded_m["algorithm"] == "AES-256-GCM"
    print("MSAL Auth OK")


# ---------------------------------------------------------------------------
# Token refresh failures: only a permanent failure removes the stored token.
# A transient failure (network/timeout/retryable provider error) used to delete
# the refresh token too, forcing a reconnect for no reason.
# ---------------------------------------------------------------------------


def _write_expired_google_token(tmp_path, monkeypatch):
    import utils.encryption

    utils.encryption._cached_master_secret = None
    monkeypatch.setenv(
        "OPENRAG_ENCRYPTION_KEY",
        "dGVzdC1rZXktMzItYnl0ZXMtZm9yLXVuaXQtdGVzdGluZy1vbmx5",
    )
    token_path = tmp_path / "fake_gdrive_token.json"
    with open(token_path, "w") as f:
        json.dump(
            {
                "token": "expired-google-token",
                "refresh_token": "stored-refresh",
                "scopes": GoogleDriveOAuth.SCOPES,
                "expiry": "2020-01-01T00:00:00",
            },
            f,
        )
    return token_path


def _patch_refresh(monkeypatch, error):
    from google.oauth2.credentials import Credentials

    def _refresh(self, request):
        raise error

    monkeypatch.setattr(Credentials, "refresh", _refresh)


@pytest.mark.asyncio
async def test_google_drive_permanent_refresh_failure_removes_token(tmp_path, monkeypatch):
    token_path = _write_expired_google_token(tmp_path, monkeypatch)
    _patch_refresh(
        monkeypatch,
        RefreshError("invalid_grant: Token has been expired or revoked.", retryable=False),
    )
    g_oauth = GoogleDriveOAuth(client_id="abc", client_secret="def", token_file=str(token_path))

    with pytest.raises(ValueError, match="expired or been revoked"):
        await g_oauth.load_credentials()

    assert g_oauth.creds is None
    assert not token_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_factory",
    [
        pytest.param(lambda: TransportError("timed out"), id="transport-error"),
        pytest.param(
            lambda: RefreshError("server_error: backend unavailable", retryable=True),
            id="retryable-refresh-error",
        ),
        pytest.param(lambda: RuntimeError("unexpected"), id="unexpected-error"),
    ],
)
async def test_google_drive_transient_refresh_failure_keeps_token(
    tmp_path, monkeypatch, error_factory
):
    token_path = _write_expired_google_token(tmp_path, monkeypatch)
    _patch_refresh(monkeypatch, error_factory())
    g_oauth = GoogleDriveOAuth(client_id="abc", client_secret="def", token_file=str(token_path))

    with pytest.raises(ValueError, match="Temporarily unable to refresh"):
        await g_oauth.load_credentials()

    assert g_oauth.creds is None
    assert token_path.exists()
