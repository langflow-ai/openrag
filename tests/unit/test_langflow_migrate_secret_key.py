"""Operator-facing tests for --repair and --repair-and-reset in the Langflow secret key migration script."""

import hashlib
import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

SCRIPT = Path(__file__).parents[2] / "scripts" / "migration" / "langflow" / "migrate_secret_key.py"
OLD_KEY = Fernet.generate_key().decode()
NEW_KEY = Fernet.generate_key().decode()
# A key Langflow ran on for a while that the operator no longer has.
LOST_KEY = Fernet.generate_key().decode()
STARTER_KEY = "sk-starter-project-key"
OWNER = uuid.uuid4()
PROJECT = uuid.uuid4()


def encrypt(value: str, key: str) -> str:
    return Fernet(key.encode()).encrypt(value.encode()).decode()


def decrypt(value: str, key: str) -> str:
    return Fernet(key.encode()).decrypt(value.encode()).decode()


def add_api_key(
    db: Path,
    plaintext: str,
    *,
    name: str,
    user: uuid.UUID = OWNER,
    created_at: str,
    key: str = OLD_KEY,
) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO apikey VALUES (?, ?, ?, ?, ?, 1, NULL, ?)",
            (
                uuid.uuid4().hex,
                name,
                user.hex,
                encrypt(plaintext, key),
                hashlib.sha256(plaintext.encode()).hexdigest(),
                created_at,
            ),
        )


@pytest.fixture
def damaged_db(tmp_path):
    """A Langflow 1.12.10 database after a rotation that skipped apikey and mcp_server.

    Credential variables are on the new key; the starter API key is still on the old
    key; OpenRAG's MCP patch has written the server back with an empty x-api-key.
    """
    db = tmp_path / "langflow.db"
    project_url = f"http://localhost:7860/api/v1/mcp/project/{PROJECT}/streamable"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE "user" (id TEXT PRIMARY KEY, username TEXT, store_api_key TEXT);
            CREATE TABLE variable (id TEXT PRIMARY KEY, name TEXT, value TEXT, type TEXT);
            CREATE TABLE folder (id TEXT PRIMARY KEY, name TEXT, user_id TEXT, auth_settings TEXT);
            CREATE TABLE apikey (
                id TEXT PRIMARY KEY, name TEXT, user_id TEXT, api_key TEXT, api_key_hash TEXT,
                is_active BOOLEAN, expires_at DATETIME, created_at DATETIME
            );
            CREATE TABLE mcp_server (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, config JSON);
            """
        )
        conn.execute('INSERT INTO "user" VALUES (?, ?, NULL)', (OWNER.hex, "admin"))
        conn.execute(
            "INSERT INTO variable VALUES (?, 'MY_SECRET', ?, 'Credential')",
            (uuid.uuid4().hex, encrypt("credential", NEW_KEY)),
        )
        conn.execute(
            "INSERT INTO folder VALUES (?, 'Starter Project', ?, ?)",
            (PROJECT.hex, OWNER.hex, json.dumps({"auth_type": "apikey"})),
        )
        config = {
            "command": "uvx",
            "args": [
                "mcp-proxy",
                "--transport",
                "streamablehttp",
                "--headers",
                "x-api-key",
                "",
                project_url,
            ],
            "url": project_url,
            "headers": {
                "X-Langflow-Global-Var-OPENSEARCH_URL": encrypt("OPENSEARCH_URL", NEW_KEY),
                "x-api-key": "",
            },
        }
        conn.execute(
            "INSERT INTO mcp_server VALUES (?, ?, 'lf-starter_project', ?)",
            (uuid.uuid4().hex, OWNER.hex, json.dumps(config)),
        )
    add_api_key(
        db,
        STARTER_KEY,
        name="MCP Project Starter Project - default",
        created_at="2026-11-01 10:00:00",
    )
    return db


def run_script(db: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--config-dir",
            str(db.parent / "config"),
            "--database-url",
            f"sqlite:///{db}",
            "--old-key",
            OLD_KEY,
            "--new-key",
            NEW_KEY,
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def stored_api_key_slots(db: Path) -> tuple[str, str]:
    with sqlite3.connect(db) as conn:
        config = json.loads(conn.execute("SELECT config FROM mcp_server").fetchone()[0])
    return config["headers"]["x-api-key"], config["args"][config["args"].index("x-api-key") + 1]


def test_repair_restores_the_starter_key_in_every_empty_slot(damaged_db):
    result = run_script(damaged_db, "--repair")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Repaired: 1, Needs a manual fix: 0" in result.stdout
    header, argument = stored_api_key_slots(damaged_db)
    assert decrypt(header, NEW_KEY) == STARTER_KEY
    assert decrypt(argument, NEW_KEY) == STARTER_KEY


def test_dry_run_repair_reports_without_writing(damaged_db):
    result = run_script(damaged_db, "--repair", "--dry-run")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Would repair: 1, Needs a manual fix: 0" in result.stdout
    assert stored_api_key_slots(damaged_db) == ("", "")


def test_repair_refuses_several_matching_keys_unless_told_to_use_the_newest(damaged_db):
    add_api_key(
        damaged_db,
        "sk-regenerated-key",
        name="MCP Project Starter Project - admin",
        created_at="2026-12-01 10:00:00",
    )

    refused = run_script(damaged_db, "--repair")

    assert "ACTION NEEDED" in refused.stdout
    assert "2 API keys match" in refused.stdout
    assert stored_api_key_slots(damaged_db) == ("", "")

    chosen = run_script(damaged_db, "--repair-use-newest")

    assert chosen.returncode == 0, chosen.stdout + chosen.stderr
    assert {decrypt(value, NEW_KEY) for value in stored_api_key_slots(damaged_db)} == {
        "sk-regenerated-key"
    }


def test_repair_ignores_keys_of_other_users_and_keys_whose_hash_does_not_match(damaged_db):
    with sqlite3.connect(damaged_db) as conn:
        conn.execute(
            "UPDATE apikey SET api_key_hash = ?", (hashlib.sha256(b"something else").hexdigest(),)
        )
    add_api_key(
        damaged_db,
        "sk-someone-else",
        name="MCP Project Starter Project - default",
        user=uuid.uuid4(),
        created_at="2026-12-01 10:00:00",
    )

    result = run_script(damaged_db, "--repair")

    assert "no active API key named" in result.stdout
    assert stored_api_key_slots(damaged_db) == ("", "")


def test_repair_leaves_a_filled_slot_alone(damaged_db):
    kept = encrypt("sk-set-by-hand", NEW_KEY)
    with sqlite3.connect(damaged_db) as conn:
        config = json.loads(conn.execute("SELECT config FROM mcp_server").fetchone()[0])
        config["headers"]["x-api-key"] = kept
        conn.execute("UPDATE mcp_server SET config = ?", (json.dumps(config),))

    result = run_script(damaged_db, "--repair")

    assert result.returncode == 0, result.stdout + result.stderr
    header, argument = stored_api_key_slots(damaged_db)
    assert header == kept
    assert decrypt(argument, NEW_KEY) == STARTER_KEY


def mcp_config(db: Path) -> dict | None:
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT config FROM mcp_server").fetchone()
    return json.loads(row[0]) if row else None


def set_mcp_config(db: Path, config: dict) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE mcp_server SET config = ?", (json.dumps(config),))


def api_key_names(db: Path) -> list[str]:
    with sqlite3.connect(db) as conn:
        return sorted(name for (name,) in conn.execute("SELECT name FROM apikey"))


@pytest.fixture
def lost_key_db(damaged_db):
    """damaged_db after Langflow ran on LOST_KEY: OpenRAG's key and the MCP headers it wrote are on it."""
    add_api_key(
        damaged_db,
        "sk-openrag",
        name="openrag-auto-generated",
        created_at="2026-12-02 10:00:00",
        key=LOST_KEY,
    )
    config = mcp_config(damaged_db)
    config["headers"]["X-Langflow-Global-Var-OPENSEARCH_URL"] = encrypt("OPENSEARCH_URL", LOST_KEY)
    config["headers"]["x-api-key"] = encrypt(STARTER_KEY, LOST_KEY)
    set_mcp_config(damaged_db, config)
    return damaged_db


def test_repair_and_reset_refills_the_key_clears_global_var_headers_and_drops_openrags_key(
    lost_key_db,
):
    result = run_script(lost_key_db, "--repair-and-reset")

    assert result.returncode == 0, result.stdout + result.stderr
    config = mcp_config(lost_key_db)
    assert config["headers"]["X-Langflow-Global-Var-OPENSEARCH_URL"] == ""
    assert {decrypt(value, NEW_KEY) for value in stored_api_key_slots(lost_key_db)} == {STARTER_KEY}
    assert api_key_names(lost_key_db) == ["MCP Project Starter Project - default"]
    copies = list(lost_key_db.parent.glob("langflow.db.before-repair-and-reset.*"))
    assert len(copies) == 1
    assert "openrag-auto-generated" in api_key_names(copies[0])


def test_repair_and_reset_deletes_the_starter_server_when_its_key_is_lost_too(lost_key_db):
    with sqlite3.connect(lost_key_db) as conn:
        conn.execute(
            "UPDATE apikey SET api_key = ? WHERE name LIKE 'MCP Project%'",
            (encrypt("sk-other", LOST_KEY),),
        )

    result = run_script(lost_key_db, "--repair-and-reset")

    assert result.returncode == 0, result.stdout + result.stderr
    assert mcp_config(lost_key_db) is None
    assert api_key_names(lost_key_db) == []


def test_repair_and_reset_restores_an_api_key_row_that_an_mcp_server_still_holds(lost_key_db):
    with sqlite3.connect(lost_key_db) as conn:
        conn.execute(
            "UPDATE apikey SET api_key = ? WHERE name LIKE 'MCP Project%'",
            (encrypt(STARTER_KEY, LOST_KEY),),
        )
    config = mcp_config(lost_key_db)
    config["headers"]["x-api-key"] = encrypt(STARTER_KEY, OLD_KEY)
    set_mcp_config(lost_key_db, config)

    result = run_script(lost_key_db, "--repair-and-reset")

    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(lost_key_db) as conn:
        (stored,) = conn.execute(
            "SELECT api_key FROM apikey WHERE name LIKE 'MCP Project%'"
        ).fetchone()
    assert decrypt(stored, NEW_KEY) == STARTER_KEY


def test_repair_and_reset_leaves_everything_when_a_key_of_unknown_use_is_lost(lost_key_db):
    add_api_key(
        lost_key_db, "sk-ci", name="ci-pipeline", created_at="2026-12-03 10:00:00", key=LOST_KEY
    )
    before = (api_key_names(lost_key_db), mcp_config(lost_key_db))

    result = run_script(lost_key_db, "--repair-and-reset")

    assert result.returncode == 1
    assert "'ci-pipeline': no key decrypts it" in result.stdout
    assert (api_key_names(lost_key_db), mcp_config(lost_key_db)) == before


def test_repair_and_reset_dry_run_reports_without_writing_or_copying(lost_key_db):
    before = (api_key_names(lost_key_db), mcp_config(lost_key_db))

    result = run_script(lost_key_db, "--repair-and-reset", "--dry-run")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Planned: delete API key" in result.stdout
    assert ", 0 failures" in result.stdout
    assert (api_key_names(lost_key_db), mcp_config(lost_key_db)) == before
    assert not list(lost_key_db.parent.glob("langflow.db.before-repair-and-reset.*"))
