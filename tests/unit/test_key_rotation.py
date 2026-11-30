"""Online rotation from OPENRAG_ENCRYPTION_KEY2 to OPENRAG_ENCRYPTION_KEY."""

import base64
import importlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from sqlalchemy.ext.asyncio import create_async_engine

from db.migrations_runtime import run_alembic_upgrade
from utils import encryption, key_rotation

OLD_KEY = base64.b64encode(b"o" * 32).decode()
NEW_KEY = base64.b64encode(b"n" * 32).decode()
OTHER_KEY = base64.b64encode(b"x" * 32).decode()
ROOT = Path(__file__).resolve().parents[2]


def use_keys(monkeypatch, primary, secondary=None):
    monkeypatch.setattr(encryption, "_cached_master_secret", None)
    monkeypatch.setattr(encryption, "_cached_secondary_secret", None)
    monkeypatch.setenv("OPENRAG_ENCRYPTION_KEY", primary)
    if secondary is None:
        monkeypatch.delenv("OPENRAG_ENCRYPTION_KEY2", raising=False)
    else:
        monkeypatch.setenv("OPENRAG_ENCRYPTION_KEY2", secondary)


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    """A single-key deployment with ciphertext in every store the backend writes."""
    data, config = tmp_path / "data", tmp_path / "config"
    data.mkdir()
    config.mkdir()
    db = data / "openrag.db"
    url = f"sqlite+aiosqlite:///{db}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("OPENRAG_DATA_PATH", str(data))
    monkeypatch.setenv("OPENRAG_CONFIG_PATH", str(config))
    monkeypatch.setenv("OPENRAG_TENANT_ID", "tenant")
    run_alembic_upgrade()
    use_keys(monkeypatch, OLD_KEY)
    enc = encryption.encrypt_secret

    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO users (id, oauth_provider, oauth_subject, email, display_name, "
            "email_lookup_hash, created_at, updated_at) VALUES "
            "('owner', 'google', 'subject', ?, ?, 'lookup', '2026-01-01', '2026-01-01')",
            (
                json.dumps(enc("user@example.test", "user_pii")),
                json.dumps(enc("Owner", "user_pii")),
            ),
        )
        conn.execute(
            "INSERT INTO user_preferences (user_id, provider_overrides, "
            "agent_system_prompt_override, preferences_json, updated_at) "
            "VALUES ('owner', ?, ?, 'plain prefs', '2026-01-01')",
            (json.dumps(enc('{"k":1}', "user_pref")), json.dumps(enc("prompt", "user_pref"))),
        )
        conn.execute(
            "INSERT INTO workspace_config (section, value, updated_at, updated_by) "
            "VALUES ('providers', ?, '2026-01-01', 'owner')",
            (json.dumps({"openai": {"api_key": enc("sk-workspace"), "model": "m"}}),),
        )
    token = data / "google_drive_token_owner.json"
    token.write_text(json.dumps(enc('{"refresh_token":"r"}', "tenant")))
    token.chmod(0o640)
    custom_token = data / "nested" / "custom.json"
    custom_token.parent.mkdir()
    custom_token.write_text(json.dumps(enc('{"refresh_token":"c"}', "tenant")))
    (data / "connections.json").write_text(
        json.dumps(
            {
                "connections": [
                    {
                        "user_id": "owner",
                        "connector_type": "aws_s3",
                        "config": {
                            "secret_key": enc("aws-secret", "owner"),
                            "token_file": str(custom_token),
                        },
                    },
                    "not-a-record",
                ]
            }
        )
    )
    (config / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"anthropic": {"api_key": enc("sk-config")}}})
    )
    return db, data, config, url


def stored(db, sql):
    with sqlite3.connect(db) as conn:
        return conn.execute(sql).fetchone()[0]


async def status(url):
    engine = create_async_engine(url)
    try:
        return await key_rotation.run_pass(engine, rewrite=False)
    finally:
        await engine.dispose()


async def rotate(url):
    engine = create_async_engine(url)
    try:
        return await key_rotation.rotate_until_converged(engine, pause=0)
    finally:
        await engine.dispose()


def test_inventory_matches_the_standalone_offline_tool(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/legacy/offline-key-rotation"))
    offline = importlib.import_module("rotate_encryption_key")

    assert offline._DB_FIELDS == key_rotation.DB_FIELDS
    assert offline._CACHE_NAME.pattern == key_rotation.TOKEN_CACHE_NAME.pattern
    assert offline._LEGACY_FILES == {Path(name) for name in key_rotation.LEGACY_FILES}
    assert offline._CONNECTIONS == Path(key_rotation.CONNECTIONS_FILE)
    assert offline._encrypt_with_key("v", NEW_KEY, "t")["kid"] == encryption.key_id(NEW_KEY)


@pytest.mark.asyncio
async def test_rotation_moves_every_store_to_the_primary_key(deployment, monkeypatch):
    db, data, config, url = deployment
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)

    before = await status(url)
    assert before.total("secondary") == 9
    assert not before.safe_to_remove_secondary

    report = await rotate(url)
    assert report.safe_to_remove_secondary

    # KEY2 removed: every store reads with the new key alone.
    use_keys(monkeypatch, NEW_KEY)
    after = await status(url)
    assert after.safe_to_remove_secondary
    assert after.total("primary") == 9
    dec = encryption.decrypt_secret
    assert dec(json.loads(stored(db, "SELECT email FROM users")), "user_pii") == (
        "user@example.test"
    )
    assert stored(db, "SELECT preferences_json FROM user_preferences") == "plain prefs"
    workspace = json.loads(stored(db, "SELECT value FROM workspace_config"))
    assert dec(workspace["openai"]["api_key"]) == "sk-workspace"
    assert workspace["openai"]["model"] == "m"
    connections = json.loads((data / "connections.json").read_text())["connections"]
    assert dec(connections[0]["config"]["secret_key"], "owner") == "aws-secret"
    assert connections[1] == "not-a-record"
    token = data / "google_drive_token_owner.json"
    assert json.loads(dec(json.loads(token.read_text()), "tenant")) == {"refresh_token": "r"}
    assert token.stat().st_mode & 0o777 == 0o640
    custom = json.loads((data / "nested" / "custom.json").read_text())
    assert custom["kid"] == encryption.key_id(NEW_KEY)
    providers = yaml.safe_load((config / "config.yaml").read_text())["providers"]
    assert dec(providers["anthropic"]["api_key"]) == "sk-config"


@pytest.mark.asyncio
async def test_concurrent_write_wins_over_the_rotation(deployment, monkeypatch):
    db, _, _, url = deployment
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    fresh = json.dumps(encryption.encrypt_secret("changed@example.test", "user_pii"))
    plan = key_rotation._plan_rows

    def plan_then_user_edits(run, table, rows, *args):
        updates = plan(run, table, rows, *args)
        if table.name == "users":
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE users SET email = ?", (fresh,))
        return updates

    monkeypatch.setattr(key_rotation, "_plan_rows", plan_then_user_edits)
    report = await rotate(url)

    assert stored(db, "SELECT email FROM users") == fresh
    assert report.safe_to_remove_secondary


def test_file_is_not_replaced_when_it_changed_after_reading(tmp_path):
    path = tmp_path / "connections.json"
    path.write_text("written by the app")

    assert not key_rotation._replace_if_unchanged(path, "read by the rotation", "rotated")
    assert path.read_text() == "written by the app"


@pytest.mark.asyncio
async def test_undecryptable_value_is_kept_and_blocks_removal(deployment, monkeypatch, caplog):
    db, _, _, url = deployment
    use_keys(monkeypatch, OTHER_KEY)
    foreign = json.dumps(encryption.encrypt_secret("lost", "user_pii"))
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE users SET display_name = ?", (foreign,))
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)

    report = await rotate(url)

    assert stored(db, "SELECT display_name FROM users") == foreign
    assert report.stores["users"].undecryptable == 1
    assert not report.safe_to_remove_secondary


def run_status_cli(env_overrides, *args):
    # Same invocation as the runbook: working directory = app root, src on PYTHONPATH.
    env = {**os.environ, **env_overrides, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-m", "utils.key_rotation", "status", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.asyncio
async def test_status_command_gates_removing_key2(deployment, monkeypatch):
    db, data, config, url = deployment
    env = {
        "DATABASE_URL": url,
        "OPENRAG_DATA_PATH": str(data),
        "OPENRAG_CONFIG_PATH": str(config),
        "OPENRAG_TENANT_ID": "tenant",
        "OPENRAG_ENCRYPTION_KEY": NEW_KEY,
        "OPENRAG_ENCRYPTION_KEY2": OLD_KEY,
    }

    before = run_status_cli(env, "--require-primary")
    assert before.returncode == 1, before.stderr
    assert "NOT READY" in before.stderr

    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    await rotate(url)

    after = run_status_cli(env, "--require-primary")
    assert after.returncode == 0, after.stderr
    assert "OK: every stored secret decrypts with OPENRAG_ENCRYPTION_KEY" in after.stderr
    for result in (before, after):
        for private in (OLD_KEY, NEW_KEY, "user@example.test", "aws-secret", "sk-config"):
            assert private not in result.stdout + result.stderr


@pytest.mark.asyncio
async def test_saving_connections_after_rotation_keeps_opaque_secrets_on_the_new_key(
    deployment, monkeypatch
):
    from connectors.connection_manager import ConnectionManager

    _, data, _, url = deployment
    path = data / "connections.json"
    document = json.loads(path.read_text())
    document["connections"] += [
        # Uninstalled connector: its secret stays an opaque envelope in memory.
        {
            "connection_id": "opaque-1",
            "connector_type": "uninstalled_plugin",
            "name": "Opaque",
            "config": {
                "plugin_secret": encryption.encrypt_secret("opaque", "owner"),
                "auth": {"tokens": [encryption.encrypt_secret("nested", "owner")]},
            },
            "user_id": "owner",
            "created_at": "2026-01-01T00:00:00",
        },
        # Quarantined record: written back from its at-rest form.
        {
            "connection_id": "bad-1",
            "connector_type": "aws_s3",
            "name": "Broken",
            "config": {"secret_key": encryption.encrypt_secret("quarantined", "owner")},
            "user_id": "owner",
            "created_at": "not-a-date",
        },
    ]
    path.write_text(json.dumps(document))

    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    manager = ConnectionManager(str(path))
    await manager.load_connections()  # in-memory state from before the rotation
    await rotate(url)
    await manager.create_connection(
        connector_type="aws_s3", name="Later", config={"bucket_names": ["b"]}, user_id="owner"
    )

    report = await status(url)
    assert report.stores["connections.json"].secondary == 0
    assert report.safe_to_remove_secondary
    use_keys(monkeypatch, NEW_KEY)
    saved = {
        c.get("connection_id"): c
        for c in json.loads(path.read_text())["connections"]
        if isinstance(c, dict)
    }
    assert (
        encryption.decrypt_secret(saved["opaque-1"]["config"]["plugin_secret"], "owner") == "opaque"
    )
    assert (
        encryption.decrypt_secret(saved["bad-1"]["config"]["secret_key"], "owner") == "quarantined"
    )
    assert saved["bad-1"]["created_at"] == "not-a-date"
    # The rotated envelopes are cached, so later saves skip the key derivation.
    nested = saved["opaque-1"]["config"]["auth"]["tokens"][0]
    assert encryption.decrypt_secret(nested, "owner") == "nested"
    in_memory = manager.connections["opaque-1"].config
    assert in_memory["plugin_secret"]["kid"] == encryption.key_id(NEW_KEY)
    assert in_memory["auth"]["tokens"][0]["kid"] == encryption.key_id(NEW_KEY)


@pytest.mark.asyncio
async def test_status_command_failure_never_echoes_stored_values(deployment):
    _, data, config, url = deployment
    (config / "config.yaml").write_text(
        "providers:\n  openai: {api_key: sk-plaintext-leak\n  bad: [\n"
    )
    result = run_status_cli(
        {
            "DATABASE_URL": url,
            "OPENRAG_DATA_PATH": str(data),
            "OPENRAG_CONFIG_PATH": str(config),
            "OPENRAG_ENCRYPTION_KEY": NEW_KEY,
        }
    )
    assert result.returncode == 2
    assert "status failed:" in result.stderr
    assert "sk-plaintext-leak" not in result.stdout + result.stderr


def test_status_fails_on_an_unmigrated_database(tmp_path):
    """A wrong DATABASE_URL must not report every secret as rotated."""
    result = run_status_cli(
        {
            "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}",
            "OPENRAG_DATA_PATH": str(tmp_path),
            "OPENRAG_CONFIG_PATH": str(tmp_path),
            "OPENRAG_ENCRYPTION_KEY": NEW_KEY,
        },
        "--require-primary",
    )
    assert result.returncode == 2
    assert "required table users is missing" in result.stderr


def test_status_reports_a_missing_key_as_a_configuration_error(tmp_path):
    env = {"OPENRAG_ENFORCE_PREREQUISITES": "true", "OPENRAG_ENCRYPTION_KEY": ""}
    result = run_status_cli(env)
    assert result.returncode == 2
    assert "Traceback" not in result.stderr


@pytest.mark.asyncio
async def test_section_written_back_from_a_stale_read_stays_on_the_new_key(deployment, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from db.repositories.workspace_config_repo import WorkspaceConfigRepo

    _, _, _, url = deployment
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    engine = create_async_engine(url)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            # A request reads the section, the rotation moves the row, the request writes back.
            stale = await WorkspaceConfigRepo(session).get_section("providers")
            await key_rotation.rotate_until_converged(engine, pause=0)
            await WorkspaceConfigRepo(session).upsert("providers", stale)
            await session.commit()
    finally:
        await engine.dispose()

    report = await status(url)
    assert report.stores["workspace_config"].secondary == 0
    use_keys(monkeypatch, NEW_KEY)
    workspace = json.loads(stored(deployment[0], "SELECT value FROM workspace_config"))
    assert encryption.decrypt_secret(workspace["openai"]["api_key"]) == "sk-workspace"
