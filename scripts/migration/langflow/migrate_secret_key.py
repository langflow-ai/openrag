"""Migrate encrypted data from old secret key to new secret key.

This script handles the full key rotation lifecycle:
1. Reads the current secret key from config directory
2. Generates a new secret key (or uses one provided)
3. Re-encrypts all sensitive data in the database (atomic transaction)
4. Backs up the old key
5. Saves the new key

Migrated database fields:
- user.store_api_key: Langflow Store API keys
- variable.value: All encrypted variable values
- folder.auth_settings: MCP oauth_client_secret and api_key fields
- sso_config.client_secret_encrypted: SSO/OIDC client secrets
- apikey.api_key: stored API key values
- deployment_provider_account.api_key: deployment provider credentials
- connection_secret.encrypted_payload: connection credentials (when the table exists)
- trigger.signing_secret_encrypted: webhook trigger signing secrets (when the table exists)
- mcp_server.config: secret values in the env and headers maps, and the
  --headers values in args

Values that already decrypt under the new key are left as they are, so a rerun
with the same old and new keys finishes a rotation that skipped some fields.

Run it with Langflow stopped and no background jobs queued or running: queued
jobs' request overrides are encrypted under the key and are not rotated.

--repair also restores the x-api-key of MCP servers whose value is empty. A
rotation that skipped mcp_server left those values under the old key, Langflow
decrypted them to "", and a client that wrote the config back (OpenRAG's MCP
server patch does) stored the empty string. Langflow creates each project's MCP
server together with an API key named "MCP Project <project> - default" or
"MCP Project <project> - <username>", which still holds the value. The repair
takes that key when exactly one active key of the server's owner matches by name
and by api_key_hash, and writes it into every empty x-api-key slot. Anything else
is listed for a manual fix.

--repair-and-reset does --repair and also handles values that neither key decrypts,
for instances that ran on yet another key for a while. It copies the SQLite
database first, then clears such x-api-key values (refilled as above) and
X-Langflow-Global-Var-* MCP headers (OpenRAG's MCP patch rewrites them), and
deletes such API keys named openrag-auto-generated or "MCP Project <starter
project> - ..." (OpenRAG and Langflow create new ones). A starter project MCP
server left without a key is deleted; Langflow recreates it on start. Any other
undecryptable value is listed and fails the run, which then changes nothing.

Usage:
    uv run python scripts/migrate_secret_key.py --help
    uv run python scripts/migrate_secret_key.py --dry-run
    uv run python scripts/migrate_secret_key.py --database-url postgresql://...
"""

import argparse
import base64
import binascii
import hashlib
import json
import os
import platform
import random
import re
import secrets
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from platformdirs import user_cache_dir
from sqlalchemy import create_engine, inspect, make_url, text

MINIMUM_KEY_LENGTH = 32
# Columns that hold a single Fernet token: (table, primary key, column, description).
FERNET_TOKEN_COLUMNS = [
    # Authentication uses apikey.api_key_hash, but the stored value is lost if not rotated.
    ("apikey", "id", "api_key", "stored API key values"),
    ("deployment_provider_account", "id", "api_key", "deployment provider API keys"),
    ("connection_secret", "connection_id", "encrypted_payload", "connection credentials"),
    ("trigger", "id", "signing_secret_encrypted", "trigger signing secrets"),
]
SENSITIVE_AUTH_FIELDS = ["oauth_client_secret", "api_key"]
# Must match langflow.services.auth.mcp_encryption.MCP_SECRET_CONFIG_MAPS
MCP_SECRET_CONFIG_MAPS = ("env", "headers")
FERNET_VERSION_BYTE = 0x80
FERNET_MIN_TOKEN_BYTES = 73  # version + timestamp + IV + one AES block + HMAC
MCP_API_KEY_HEADER = "x-api-key"
# Matches the project URLs Langflow writes into a project's MCP server config.
MCP_PROJECT_URL = re.compile(r"/api/v1/mcp/project/([0-9a-fA-F-]{32,36})/")
# Langflow's DEFAULT_FOLDER_NAME: Langflow recreates this project's MCP server and key on start.
STARTER_PROJECT_NAME = os.environ.get("DEFAULT_FOLDER_NAME", "Starter Project")
# Name of the key the OpenRAG backend creates for itself when LANGFLOW_KEY is unset.
OPENRAG_API_KEY_NAME = "openrag-auto-generated"
# OpenRAG's MCP server patch rewrites these headers; their values are variable names.
GLOBAL_VAR_HEADER_PREFIX = "x-langflow-global-var-"
# Must match langflow.services.variable.constants.CREDENTIAL_TYPE
CREDENTIAL_TYPE = "Credential"
SSO_ENVELOPE_HEADER = "lf-sso:v1:hkdf-sha256-v1:aes-256-gcm"
SSO_AAD = SSO_ENVELOPE_HEADER.encode()
SSO_HKDF_SALT = b"langflow/sso/client-secret/hkdf-salt/v1"
SSO_HKDF_INFO = b"langflow/sso/client-secret/encryption"
SSO_NONCE_BYTES = 12
SSO_TAG_BYTES = 16
SSO_ENVELOPE_PARTS = 6
SSO_HEADER_PARTS = 4
SSO_BASE64URL_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


def get_default_config_dir() -> Path:
    """Get the default Langflow config directory using platformdirs."""
    return Path(user_cache_dir("langflow", "langflow"))


def get_config_dir() -> Path:
    """Get the Langflow config directory from environment or default."""
    config_dir = os.environ.get("LANGFLOW_CONFIG_DIR")
    if config_dir:
        return Path(config_dir)
    return get_default_config_dir()


def set_secure_permissions(file_path: Path) -> None:
    """Set restrictive permissions on a file (600 on Unix)."""
    if platform.system() in {"Linux", "Darwin"}:
        file_path.chmod(0o600)
    elif platform.system() == "Windows":
        try:
            import win32api
            import win32con
            import win32security

            # The user SID must come from the process token: resolving by name
            # (LookupAccountName + GetUserName) returns the machine-domain SID
            # when the computer name equals the username, locking the user out.
            token = win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
            user, _attributes = win32security.GetTokenInformation(token, win32security.TokenUser)
            sd = win32security.GetFileSecurity(
                str(file_path), win32security.DACL_SECURITY_INFORMATION
            )
            dacl = win32security.ACL()
            dacl.AddAccessAllowedAce(
                win32security.ACL_REVISION,
                win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                user,
            )
            sd.SetSecurityDescriptorDacl(1, dacl, 0)
            win32security.SetFileSecurity(
                str(file_path), win32security.DACL_SECURITY_INFORMATION, sd
            )
        except ImportError:
            print("Warning: Could not set secure permissions on Windows (pywin32 not installed)")


def read_secret_key_from_file(config_dir: Path) -> str | None:
    """Read the secret key from the config directory."""
    secret_file = config_dir / "secret_key"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip()
    return None


def write_secret_key_to_file(config_dir: Path, key: str, filename: str = "secret_key") -> None:
    """Write a secret key to file with secure permissions."""
    config_dir.mkdir(parents=True, exist_ok=True)
    secret_file = config_dir / filename
    secret_file.write_text(key, encoding="utf-8")
    set_secure_permissions(secret_file)


def ensure_valid_key(s: str) -> bytes:
    """Convert a secret key string to the Fernet key Langflow encrypts with.

    For keys shorter than MINIMUM_KEY_LENGTH (32), the key is the SHA-256 digest
    of the secret, as Langflow has done since 1.10.1. For longer keys, pads with
    '=' only when the length is not a multiple of 4.

    NOTE: This mirrors langflow.services.auth.utils.ensure_fernet_key so the
    script runs without a Langflow installation. Keep in sync if encryption logic changes.
    """
    if len(s) < MINIMUM_KEY_LENGTH:
        return base64.urlsafe_b64encode(hashlib.sha256(s.encode()).digest())
    return (s + "=" * (-len(s) % 4)).encode()


def legacy_short_key(s: str) -> bytes:
    """The pre-1.10.1 key for a short secret, used only to read values written back then.

    Mirrors langflow.services.auth.utils._ensure_legacy_fernet_key.
    """
    legacy_random = random.Random(s)  # noqa: S311 - reproduces a historical derivation, never encrypts
    return base64.urlsafe_b64encode(bytes(legacy_random.getrandbits(8) for _ in range(32)))


def decrypt_with_key(encrypted: str, key: str) -> str:
    """Decrypt data with the given key, reading pre-1.10.1 values of short keys too."""
    fernet = Fernet(ensure_valid_key(key))
    if len(key) < MINIMUM_KEY_LENGTH:
        fernet = MultiFernet([fernet, Fernet(legacy_short_key(key))])
    return fernet.decrypt(encrypted.encode()).decode()


def encrypt_with_key(plaintext: str, key: str) -> str:
    """Encrypt data with the given key."""
    fernet = Fernet(ensure_valid_key(key))
    return fernet.encrypt(plaintext.encode()).decode()


def migrate_value(encrypted: str, old_key: str, new_key: str) -> str | None:
    """Decrypt with old key and re-encrypt with new key.

    Returns:
        The re-encrypted value, the value unchanged if it already decrypts under
        the new key, or None if neither key decrypts it (wrong key or corrupted data).
    """
    try:
        plaintext = decrypt_with_key(encrypted, old_key)
        return encrypt_with_key(plaintext, new_key)
    # ValueError: the old key cannot build a Fernet, so no value can be under it.
    except (InvalidToken, ValueError):
        pass
    try:
        decrypt_with_key(encrypted, new_key)
    except InvalidToken:
        return None
    return encrypted


def _derive_sso_key(master_key: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=SSO_HKDF_SALT,
        info=SSO_HKDF_INFO,
    ).derive(master_key.encode())


def _decode_sso_envelope(envelope: str) -> tuple[bytes, bytes]:
    parts = envelope.split(":")
    if (
        len(parts) != SSO_ENVELOPE_PARTS
        or ":".join(parts[:SSO_HEADER_PARTS]) != SSO_ENVELOPE_HEADER
    ):
        msg = "Unsupported SSO client-secret envelope"
        raise ValueError(msg)
    decoded_payloads: list[bytes] = []
    for value in parts[4:]:
        if not value or any(character not in SSO_BASE64URL_ALPHABET for character in value):
            msg = "Invalid base64url data in SSO client-secret envelope"
            raise ValueError(msg)
        try:
            decoded_payloads.append(
                base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            )
        except (binascii.Error, ValueError) as exc:
            msg = "Invalid base64url data in SSO client-secret envelope"
            raise ValueError(msg) from exc
    nonce, ciphertext = decoded_payloads
    if len(nonce) != SSO_NONCE_BYTES or len(ciphertext) < SSO_TAG_BYTES:
        msg = "Invalid SSO client-secret envelope payload"
        raise ValueError(msg)
    return nonce, ciphertext


def decrypt_sso_secret_with_key(envelope: str, key: str) -> str:
    """Decrypt an SSO client-secret envelope with an explicit master key."""
    nonce, ciphertext = _decode_sso_envelope(envelope)
    plaintext = AESGCM(_derive_sso_key(key)).decrypt(nonce, ciphertext, SSO_AAD)
    return plaintext.decode()


def encrypt_sso_secret_with_key(plaintext: str, key: str) -> str:
    """Encrypt an SSO client secret using the application's current envelope format."""
    nonce = os.urandom(SSO_NONCE_BYTES)
    ciphertext = AESGCM(_derive_sso_key(key)).encrypt(nonce, plaintext.encode(), SSO_AAD)
    encoded_nonce = base64.urlsafe_b64encode(nonce).rstrip(b"=").decode()
    encoded_ciphertext = base64.urlsafe_b64encode(ciphertext).rstrip(b"=").decode()
    return f"{SSO_ENVELOPE_HEADER}:{encoded_nonce}:{encoded_ciphertext}"


def migrate_sso_secret(envelope: str, old_key: str, new_key: str) -> str | None:
    """Rewrap an SSO client-secret envelope under a replacement master key.

    Returns the envelope unchanged if it already decrypts under the new key.
    """
    try:
        plaintext = decrypt_sso_secret_with_key(envelope, old_key)
        return encrypt_sso_secret_with_key(plaintext, new_key)
    except (InvalidTag, UnicodeDecodeError, ValueError):
        pass
    try:
        decrypt_sso_secret_with_key(envelope, new_key)
    except (InvalidTag, UnicodeDecodeError, ValueError):
        return None
    return envelope


def migrate_auth_settings(
    auth_settings: dict, old_key: str, new_key: str
) -> tuple[dict, list[str]]:
    """Re-encrypt sensitive fields in auth_settings dict.

    Returns:
        Tuple of (migrated_settings, failed_fields) where failed_fields contains
        names of fields that could not be decrypted with the old key.
    """
    result = auth_settings.copy()
    failed_fields = []
    for field in SENSITIVE_AUTH_FIELDS:
        if result.get(field):
            new_value = migrate_value(result[field], old_key, new_key)
            if new_value:
                result[field] = new_value
            else:
                failed_fields.append(field)
    return result, failed_fields


def looks_like_fernet_token(value: object) -> bool:
    """Tell a Fernet token from a plaintext value without knowing the key.

    mcp_server.config and apikey.api_key can hold plaintext values written before
    encryption shipped, and those must be left alone rather than counted as failures.
    """
    if not isinstance(value, str):
        return False
    try:
        raw = base64.urlsafe_b64decode(value.encode() + b"=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return False
    return len(raw) >= FERNET_MIN_TOKEN_BYTES and raw[0] == FERNET_VERSION_BYTE


def mcp_header_arg_positions(args: object) -> list[int]:
    """Indices of the values in repeated mcp-proxy ``--headers NAME VALUE`` arguments.

    Mirrors langflow.services.auth.mcp_encryption._header_arg_positions.
    """
    if not isinstance(args, list):
        return []
    positions = []
    index = 0
    while index + 2 < len(args):
        if args[index] == "--headers":
            positions.append(index + 2)
            index += 3
        else:
            index += 1
    return positions


def migrate_mcp_config(config: dict, old_key: str, new_key: str) -> tuple[dict, list[str]]:
    """Re-encrypt the secret values inside an mcp_server.config entry.

    Returns:
        Tuple of (migrated_config, failed_fields) where failed_fields names
        values that look encrypted but decrypt under neither key.
    """
    result = json.loads(json.dumps(config))
    failed_fields = []
    for map_name in MCP_SECRET_CONFIG_MAPS:
        values = result.get(map_name)
        if not isinstance(values, dict):
            continue
        for name, value in values.items():
            if not looks_like_fernet_token(value):
                continue
            new_value = migrate_value(value, old_key, new_key)
            if new_value:
                values[name] = new_value
            else:
                failed_fields.append(f"{map_name}.{name}")
    args = result.get("args")
    for position in mcp_header_arg_positions(args):
        if not looks_like_fernet_token(args[position]):
            continue
        new_value = migrate_value(args[position], old_key, new_key)
        if new_value:
            args[position] = new_value
        else:
            failed_fields.append(f"args[{position}]")
    return result, failed_fields


def mcp_config_tokens(config: dict) -> list[str]:
    """Every Fernet token stored in an mcp_server.config entry."""
    tokens = [
        value
        for map_name in MCP_SECRET_CONFIG_MAPS
        if isinstance(config.get(map_name), dict)
        for value in config[map_name].values()
    ]
    args = config.get("args")
    tokens += [args[position] for position in mcp_header_arg_positions(args)]
    return [token for token in tokens if looks_like_fernet_token(token)]


def mcp_api_key_slots(config: dict) -> list[tuple[str, str | int]]:
    """Where an mcp_server.config entry keeps x-api-key: ("headers", name) or ("args", index)."""
    slots: list[tuple[str, str | int]] = []
    headers = config.get("headers")
    if isinstance(headers, dict):
        slots += [
            ("headers", name)
            for name in headers
            if isinstance(name, str) and name.casefold() == MCP_API_KEY_HEADER
        ]
    args = config.get("args")
    for position in mcp_header_arg_positions(args):
        name = args[position - 1]
        if isinstance(name, str) and name.casefold() == MCP_API_KEY_HEADER:
            slots.append(("args", position))
    return slots


def mcp_project_id(config: dict) -> UUID | None:
    """The Langflow project a server points at, read from its URL or proxy arguments."""
    for value in [config.get("url"), *(config.get("args") or [])]:
        if isinstance(value, str) and (match := MCP_PROJECT_URL.search(value)):
            try:
                return UUID(match.group(1))
            except ValueError:
                return None
    return None


def as_uuid(value: object) -> UUID | None:
    """Normalise ids: SQLite stores UUIDs as 32 hex characters, Postgres returns UUID objects."""
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        return None


def as_utc(value: object) -> datetime | None:
    """Read a timestamp column; SQLite returns naive ISO strings that Langflow wrote in UTC."""
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def mcp_server_api_keys(
    api_keys: list, owner: UUID, names: set[str], old_key: str, new_key: str
) -> list[tuple[datetime, str]]:
    """Active, unexpired keys of the owner with one of the names, as (created_at, plaintext).

    A key counts only if its stored value decrypts and, when Langflow stored a hash,
    the hash matches the plaintext.
    """
    now = datetime.now(UTC)
    found = []
    for user_id, name, stored, stored_hash, is_active, expires_at, created_at in api_keys:
        if as_uuid(user_id) != owner or name not in names or not is_active or not stored:
            continue
        expiry = as_utc(expires_at)
        if expiry is not None and expiry <= now:
            continue
        plaintext = stored
        if looks_like_fernet_token(stored):
            plaintext = None
            for key in (new_key, old_key):
                try:
                    plaintext = decrypt_with_key(stored, key)
                    break
                except InvalidToken:
                    continue
            if plaintext is None:
                continue
        if stored_hash and hashlib.sha256(plaintext.encode()).hexdigest() != stored_hash:
            continue
        found.append((as_utc(created_at) or datetime.min.replace(tzinfo=UTC), plaintext))
    return found


def repair_mcp_api_keys(
    conn,
    old_key: str,
    new_key: str,
    *,
    dry_run: bool,
    use_newest: bool,
    recreate_starter: bool = False,
) -> tuple[int, list[str]]:
    """Restore empty x-api-key values in mcp_server.config from the matching API key.

    With recreate_starter, a starter project server that no key can fill is deleted
    instead, so Langflow recreates it with a new key on its next start.

    Returns:
        Tuple of (repaired_server_count, manual_fixes) where manual_fixes describes
        each server that has an empty x-api-key the repair could not fill.
    """
    if not inspect(conn).has_table("mcp_server"):
        return 0, []
    folders = conn.execute(text("SELECT id, name, user_id FROM folder")).fetchall()
    usernames = {
        as_uuid(user_id): username
        for user_id, username in conn.execute(text('SELECT id, username FROM "user"'))
    }
    api_keys = conn.execute(
        text(
            "SELECT user_id, name, api_key, api_key_hash, is_active, expires_at, created_at FROM apikey"
        )
    ).fetchall()
    servers = conn.execute(
        text("SELECT id, user_id, name, config FROM mcp_server WHERE config IS NOT NULL")
    ).fetchall()

    repaired, manual = 0, []
    for server_id, server_user_id, server_name, raw_config in servers:
        try:
            config = raw_config if isinstance(raw_config, dict) else json.loads(raw_config)
        except json.JSONDecodeError:
            continue
        if not isinstance(config, dict):
            continue
        empty_slots = [
            (place, where)
            for place, where in mcp_api_key_slots(config)
            if config[place][where] == ""
        ]
        if not empty_slots:
            continue

        owner = as_uuid(server_user_id)
        project_id = mcp_project_id(config)
        folder_name = next(
            (
                name
                for folder_id, name, user_id in folders
                if as_uuid(folder_id) == project_id and as_uuid(user_id) == owner
            ),
            None,
        )
        if folder_name is None:
            manual.append(f"'{server_name}': no project of its owner matches the server URL")
            continue
        names = {
            f"MCP Project {folder_name} - default",
            f"MCP Project {folder_name} - {usernames.get(owner)}",
        }
        candidates = mcp_server_api_keys(api_keys, owner, names, old_key, new_key)
        if not candidates:
            if recreate_starter and folder_name == STARTER_PROJECT_NAME:
                if not dry_run:
                    conn.execute(text("DELETE FROM mcp_server WHERE id = :id"), {"id": server_id})
                print(
                    f"   {'Would delete' if dry_run else 'Deleted'} '{server_name}': "
                    "Langflow recreates it with a new key on its next start"
                )
                repaired += 1
                continue
            manual.append(f"'{server_name}': no active API key named {' or '.join(sorted(names))}")
            continue
        if len(candidates) > 1 and not use_newest:
            manual.append(
                f"'{server_name}': {len(candidates)} API keys match; rerun with --repair-use-newest to use the newest"
            )
            continue
        plaintext = max(candidates)[1]
        for place, where in empty_slots:
            config[place][where] = encrypt_with_key(plaintext, new_key)
        if not dry_run:
            conn.execute(
                text("UPDATE mcp_server SET config = :val WHERE id = :id"),
                {"val": json.dumps(config), "id": server_id},
            )
        slots = ", ".join(f"{place}[{where}]" for place, where in empty_slots)
        print(f"   {'Would repair' if dry_run else 'Repaired'} '{server_name}': {slots}")
        repaired += 1
    return repaired, manual


def decrypted_with_any(value: str, *keys: str) -> str | None:
    """The plaintext of a Fernet token under the first key that opens it, else None."""
    for key in keys:
        try:
            return decrypt_with_key(value, key)
        except InvalidToken:
            continue
    return None


def forget_undecryptable(conn, old_key: str, new_key: str) -> tuple[list[str], list[str]]:
    """Clear or delete values neither key decrypts, where something recreates them.

    - x-api-key in an MCP server config: cleared; --repair or Langflow refills it.
    - X-Langflow-Global-Var-* MCP headers: cleared; OpenRAG's MCP patch rewrites them.
    - apikey rows: restored when an MCP x-api-key holds the same key (matched by
      api_key_hash); otherwise deleted if named openrag-auto-generated (OpenRAG
      creates a new one) or "MCP Project <starter project> - ..." (Langflow does).
    Anything else is returned as a manual fix and still fails the migration.

    Writes inside the caller's transaction, also on a dry run, which rolls it back.

    Returns:
        Tuple of (actions, manual_fixes).
    """
    actions, manual = [], []
    known_keys: dict[str, str] = {}  # sha256 of an x-api-key -> its plaintext
    if inspect(conn).has_table("mcp_server"):
        servers = conn.execute(
            text("SELECT id, name, config FROM mcp_server WHERE config IS NOT NULL")
        ).fetchall()
        for server_id, server_name, raw_config in servers:
            try:
                config = raw_config if isinstance(raw_config, dict) else json.loads(raw_config)
            except json.JSONDecodeError:
                continue
            if not isinstance(config, dict):
                continue
            cleared = []
            for place, where in mcp_api_key_slots(config):
                value = config[place][where]
                if not looks_like_fernet_token(value):
                    continue
                plaintext = decrypted_with_any(value, new_key, old_key)
                if plaintext is not None:
                    known_keys[hashlib.sha256(plaintext.encode()).hexdigest()] = plaintext
                else:
                    config[place][where] = ""
                    cleared.append(f"{place}[{where}]")
            headers = config.get("headers")
            if isinstance(headers, dict):
                for name, value in headers.items():
                    if (
                        isinstance(name, str)
                        and name.casefold().startswith(GLOBAL_VAR_HEADER_PREFIX)
                        and looks_like_fernet_token(value)
                        and decrypted_with_any(value, new_key, old_key) is None
                    ):
                        headers[name] = ""
                        cleared.append(f"headers[{name}]")
            if cleared:
                conn.execute(
                    text("UPDATE mcp_server SET config = :val WHERE id = :id"),
                    {"val": json.dumps(config), "id": server_id},
                )
                actions.append(f"clear on MCP server '{server_name}': {', '.join(cleared)}")

    starter_key_prefix = f"MCP Project {STARTER_PROJECT_NAME} - "
    rows = conn.execute(text("SELECT id, name, api_key, api_key_hash FROM apikey")).fetchall()
    for key_id, name, stored, stored_hash in rows:
        if (
            not looks_like_fernet_token(stored)
            or decrypted_with_any(stored, new_key, old_key) is not None
        ):
            continue
        if stored_hash and stored_hash in known_keys:
            conn.execute(
                text("UPDATE apikey SET api_key = :val WHERE id = :id"),
                {"val": encrypt_with_key(known_keys[stored_hash], new_key), "id": key_id},
            )
            actions.append(f"restore API key {key_id} '{name}' from an MCP server config")
        elif name == OPENRAG_API_KEY_NAME or (name or "").startswith(starter_key_prefix):
            conn.execute(text("DELETE FROM apikey WHERE id = :id"), {"id": key_id})
            actions.append(f"delete API key {key_id} '{name}'")
        else:
            manual.append(
                f"API key {key_id} '{name}': no key decrypts it; give its users a new key in Langflow, then delete it"
            )
    return actions, manual


def backup_sqlite_database(database_url: str) -> Path:
    """Copy a SQLite database with the backup API, which includes the WAL."""
    source = Path(make_url(database_url).database)
    target = source.with_name(
        f"{source.name}.before-repair-and-reset.{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    )
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    set_secure_permissions(target)
    return target


def verify_migration(conn, new_key: str) -> tuple[int, int]:
    """Verify migrated data can be decrypted with the new key.

    Samples records from each table and attempts decryption.

    Returns:
        Tuple of (verified_count, failed_count).
    """
    verified, failed = 0, 0

    # Verify user.store_api_key (sample up to 3). Empty strings mean "unset" and are not encrypted.
    users = conn.execute(
        text(
            """SELECT id, store_api_key FROM "user" WHERE store_api_key IS NOT NULL AND store_api_key != '' LIMIT 3"""
        )
    ).fetchall()
    for _, encrypted_key in users:
        try:
            decrypt_with_key(encrypted_key, new_key)
            verified += 1
        except InvalidToken:
            failed += 1

    # Verify variable.value (sample up to 3)
    variables = conn.execute(
        text("SELECT id, value FROM variable WHERE type = :type AND value IS NOT NULL LIMIT 3"),
        {"type": CREDENTIAL_TYPE},
    ).fetchall()
    for _, encrypted_value in variables:
        try:
            decrypt_with_key(encrypted_value, new_key)
            verified += 1
        except InvalidToken:
            failed += 1

    # Verify folder.auth_settings (sample up to 3)
    folders = conn.execute(
        text("SELECT id, auth_settings FROM folder WHERE auth_settings IS NOT NULL LIMIT 3")
    ).fetchall()
    for _, auth_settings in folders:
        if not auth_settings:
            continue
        try:
            settings_dict = (
                auth_settings if isinstance(auth_settings, dict) else json.loads(auth_settings)
            )
            # A JSON null (stored as the text 'null') means "no auth settings"; nothing to verify.
            if settings_dict is None:
                continue
            if not isinstance(settings_dict, dict):
                failed += 1
                continue
            for field in SENSITIVE_AUTH_FIELDS:
                if settings_dict.get(field):
                    decrypt_with_key(settings_dict[field], new_key)
                    verified += 1
        except (InvalidToken, json.JSONDecodeError):
            failed += 1

    for table, key, column, _ in FERNET_TOKEN_COLUMNS:
        if not inspect(conn).has_table(table):
            continue
        rows = conn.execute(
            text(f"SELECT {key}, {column} FROM {table} WHERE {column} IS NOT NULL LIMIT 3")  # noqa: S608
        ).fetchall()
        for _, encrypted_value in rows:
            if not looks_like_fernet_token(encrypted_value):
                continue
            try:
                decrypt_with_key(encrypted_value, new_key)
                verified += 1
            except InvalidToken:
                failed += 1

    if inspect(conn).has_table("mcp_server"):
        servers = conn.execute(
            text("SELECT id, config FROM mcp_server WHERE config IS NOT NULL LIMIT 3")
        ).fetchall()
        for _, raw_config in servers:
            try:
                config = raw_config if isinstance(raw_config, dict) else json.loads(raw_config)
                if not isinstance(config, dict):
                    continue
                for token in mcp_config_tokens(config):
                    decrypt_with_key(token, new_key)
                    verified += 1
            except (InvalidToken, json.JSONDecodeError):
                failed += 1

    if inspect(conn).has_table("sso_config"):
        configs = conn.execute(
            text(
                "SELECT id, client_secret_encrypted FROM sso_config WHERE client_secret_encrypted IS NOT NULL LIMIT 3"
            )
        ).fetchall()
        for _, encrypted_secret in configs:
            try:
                decrypt_sso_secret_with_key(encrypted_secret, new_key)
                verified += 1
            except (InvalidTag, UnicodeDecodeError, ValueError):
                failed += 1

    return verified, failed


def get_default_database_url(config_dir: Path) -> str | None:
    """Get database URL from default SQLite location."""
    default_db = config_dir / "langflow.db"
    if default_db.exists():
        return f"sqlite:///{default_db}"
    return None


def ensure_no_pending_encrypted_work(conn) -> None:
    """Refuse rotation while jobs or OAuth callbacks may still need the old key."""
    if inspect(conn).has_table("job"):
        active_job = conn.execute(
            text("SELECT 1 FROM job WHERE status IN ('queued', 'in_progress', 'suspended') LIMIT 1")
        ).first()
        if active_job:
            print(
                "Error: Queued, running, or suspended jobs must finish before rotating the secret key."
            )
            sys.exit(1)

    if inspect(conn).has_table("connection_oauth"):
        pending_oauth = conn.execute(
            text(
                "SELECT 1 FROM connection_oauth WHERE encrypted_verifier IS NOT NULL AND expires_at > :now LIMIT 1"
            ),
            {"now": datetime.now(UTC)},
        ).first()
        if pending_oauth:
            print(
                "Error: Pending OAuth connection flows must finish before rotating the secret key."
            )
            sys.exit(1)


DATABASE_URL_DISPLAY_LENGTH = 50


def migrate(
    config_dir: Path,
    database_url: str,
    old_key: str | None = None,
    new_key: str | None = None,
    *,
    dry_run: bool = False,
    repair: bool = False,
    repair_use_newest: bool = False,
    repair_and_reset: bool = False,
):
    """Run the secret key migration.

    Args:
        config_dir: Path to Langflow config directory containing secret_key file.
        database_url: SQLAlchemy database connection URL.
        old_key: Current secret key. If None, reads from config_dir/secret_key.
        new_key: New secret key. If None, generates a secure random key.
        dry_run: If True, simulates migration without making changes.
        repair: If True, restores empty MCP server x-api-key values (see module docstring).
        repair_use_newest: With repair, use the newest key when several match.
        repair_and_reset: Also clear or delete values neither key decrypts where Langflow
            or OpenRAG recreates them (see forget_undecryptable). SQLite only; the
            database is copied first.

    The migration runs as an atomic transaction - either all database changes
    succeed or none are applied. Key files are only modified after successful
    database migration.
    """
    # Determine old key
    if not old_key:
        old_key = read_secret_key_from_file(config_dir)
    if not old_key:
        print("Error: Could not find current secret key.")
        print(f"  Checked: {config_dir}/secret_key")
        print("  Use --old-key to provide it explicitly")
        sys.exit(1)

    # Determine new key
    if not new_key:
        new_key = secrets.token_urlsafe(32)
        print(f"Generated new secret key: {new_key}")
    else:
        print(f"Using provided new key: {new_key}")
    print("  (Save this key - you'll need it if the migration fails after database commit)")

    try:
        Fernet(ensure_valid_key(new_key))
    except ValueError:
        print(
            "Error: The new secret key is not usable: 32+ characters must be url-safe base64 of 32 bytes"
        )
        sys.exit(1)

    if old_key == new_key:
        print("Error: Old and new secret keys are the same")
        sys.exit(1)

    print("\nConfiguration:")
    print(f"  Config dir: {config_dir}")
    db_display = (
        f"{database_url[:DATABASE_URL_DISPLAY_LENGTH]}..."
        if len(database_url) > DATABASE_URL_DISPLAY_LENGTH
        else database_url
    )
    print(f"  Database: {db_display}")
    print(f"  Dry run: {dry_run}")

    if dry_run:
        print("\n[DRY RUN] No changes will be made.\n")

    if repair_and_reset and not make_url(database_url).drivername.startswith("sqlite"):
        print(
            "Error: --repair-and-reset deletes rows and copies the database first; it supports SQLite only."
        )
        sys.exit(1)
    if repair_and_reset and not dry_run:
        print(f"  Database copy: {backup_sqlite_database(database_url)}")

    engine = create_engine(database_url)
    total_migrated = 0
    total_failed = 0

    # Use begin() for atomic transaction - all changes commit together or rollback on failure
    with engine.begin() as conn:
        ensure_no_pending_encrypted_work(conn)

        forgotten, forget_fixes = [], []
        if repair_and_reset:
            print("\n0. Clearing values neither key decrypts (--repair-and-reset)...")
            forgotten, forget_fixes = forget_undecryptable(conn, old_key, new_key)
            for action in forgotten:
                print(f"   {'Planned' if dry_run else 'Done'}: {action}")
            for fix in forget_fixes:
                print(f"   Needs a manual fix: {fix}")
            print(f"   Actions: {len(forgotten)}, Needs a manual fix: {len(forget_fixes)}")

        # Migrate user.store_api_key (empty strings mean "unset" and are not encrypted)
        print("\n1. Migrating user.store_api_key...")
        users = conn.execute(
            text(
                """SELECT id, store_api_key FROM "user" WHERE store_api_key IS NOT NULL AND store_api_key != ''"""
            )
        ).fetchall()

        migrated, failed = 0, 0
        for user_id, encrypted_key in users:
            new_encrypted = migrate_value(encrypted_key, old_key, new_key)
            if new_encrypted:
                if not dry_run and new_encrypted != encrypted_key:
                    conn.execute(
                        text('UPDATE "user" SET store_api_key = :val WHERE id = :id'),
                        {"val": new_encrypted, "id": user_id},
                    )
                migrated += 1
            else:
                failed += 1
                print(f"   Warning: Could not decrypt for user {user_id}")

        print(f"   {'Would migrate' if dry_run else 'Migrated'}: {migrated}, Failed: {failed}")
        total_migrated += migrated
        total_failed += failed

        # Migrate variable.value (only Credential type variables are encrypted)
        print("\n2. Migrating credential variable values...")
        variables = conn.execute(
            text("SELECT id, name, value FROM variable WHERE type = :type"),
            {"type": CREDENTIAL_TYPE},
        ).fetchall()

        migrated, failed, skipped = 0, 0, 0
        for var_id, var_name, encrypted_value in variables:
            if not encrypted_value:
                skipped += 1
                continue
            new_encrypted = migrate_value(encrypted_value, old_key, new_key)
            if new_encrypted:
                if not dry_run and new_encrypted != encrypted_value:
                    conn.execute(
                        text("UPDATE variable SET value = :val WHERE id = :id"),
                        {"val": new_encrypted, "id": var_id},
                    )
                migrated += 1
            else:
                failed += 1
                print(f"   Warning: Could not decrypt variable '{var_name}' ({var_id})")

        print(
            f"   {'Would migrate' if dry_run else 'Migrated'}: {migrated}, Failed: {failed}, Skipped: {skipped}"
        )
        total_migrated += migrated
        total_failed += failed

        # Migrate folder.auth_settings
        print("\n3. Migrating folder.auth_settings (MCP)...")
        folders = conn.execute(
            text("SELECT id, name, auth_settings FROM folder WHERE auth_settings IS NOT NULL")
        ).fetchall()

        migrated, failed = 0, 0
        for folder_id, folder_name, auth_settings in folders:
            if not auth_settings:
                continue
            try:
                settings_dict = (
                    auth_settings if isinstance(auth_settings, dict) else json.loads(auth_settings)
                )
                # A JSON null (stored as the text 'null') passes the SQL NOT NULL filter but means "no auth settings".
                if settings_dict is None:
                    continue
                if not isinstance(settings_dict, dict):
                    msg = f"auth_settings must be a JSON object, got {type(settings_dict).__name__}"
                    raise TypeError(msg)

                new_settings, failed_fields = migrate_auth_settings(settings_dict, old_key, new_key)
                if failed_fields:
                    failed += 1
                    print(
                        f"   Warning: Could not migrate folder '{folder_name}' fields: {', '.join(failed_fields)}"
                    )
                    continue
                if not dry_run and new_settings != settings_dict:
                    conn.execute(
                        text("UPDATE folder SET auth_settings = :val WHERE id = :id"),
                        {"val": json.dumps(new_settings), "id": folder_id},
                    )
                migrated += 1
            except (json.JSONDecodeError, InvalidToken, TypeError, KeyError) as e:
                failed += 1
                print(f"   Warning: Could not migrate folder '{folder_name}': {e}")

        print(f"   {'Would migrate' if dry_run else 'Migrated'}: {migrated}, Failed: {failed}")
        total_migrated += migrated
        total_failed += failed

        # Migrate sso_config.client_secret_encrypted when the optional SSO schema exists.
        print("\n4. Migrating SSO client secrets...")
        migrated, failed = 0, 0
        if inspect(conn).has_table("sso_config"):
            configs = conn.execute(
                text(
                    "SELECT id, client_secret_encrypted FROM sso_config WHERE client_secret_encrypted IS NOT NULL"
                )
            ).fetchall()
            for config_id, encrypted_secret in configs:
                new_encrypted = migrate_sso_secret(encrypted_secret, old_key, new_key)
                if new_encrypted:
                    if not dry_run and new_encrypted != encrypted_secret:
                        conn.execute(
                            text(
                                "UPDATE sso_config SET client_secret_encrypted = :secret WHERE id = :id"
                            ),
                            {"secret": new_encrypted, "id": config_id},
                        )
                    migrated += 1
                else:
                    failed += 1
                    print(f"   Warning: Could not decrypt SSO config {config_id}")
        print(f"   {'Would migrate' if dry_run else 'Migrated'}: {migrated}, Failed: {failed}")
        total_migrated += migrated
        total_failed += failed

        step = 5
        for table, key, column, description in FERNET_TOKEN_COLUMNS:
            print(f"\n{step}. Migrating {description}...")
            step += 1
            migrated, failed = 0, 0
            if inspect(conn).has_table(table):
                rows = conn.execute(
                    text(f"SELECT {key}, {column} FROM {table} WHERE {column} IS NOT NULL")  # noqa: S608
                ).fetchall()
                for row_id, encrypted_value in rows:
                    # apikey rows written before encryption shipped hold the plaintext key.
                    if not looks_like_fernet_token(encrypted_value):
                        continue
                    new_encrypted = migrate_value(encrypted_value, old_key, new_key)
                    if new_encrypted:
                        if not dry_run and new_encrypted != encrypted_value:
                            conn.execute(
                                text(f"UPDATE {table} SET {column} = :val WHERE {key} = :id"),  # noqa: S608
                                {"val": new_encrypted, "id": row_id},
                            )
                        migrated += 1
                    else:
                        failed += 1
                        print(f"   Warning: Could not decrypt {table}.{column} for {row_id}")
            print(f"   {'Would migrate' if dry_run else 'Migrated'}: {migrated}, Failed: {failed}")
            total_migrated += migrated
            total_failed += failed

        print(f"\n{step}. Migrating MCP server config secrets...")
        step += 1
        migrated, failed = 0, 0
        if inspect(conn).has_table("mcp_server"):
            servers = conn.execute(
                text("SELECT id, name, config FROM mcp_server WHERE config IS NOT NULL")
            ).fetchall()
            for server_id, server_name, raw_config in servers:
                try:
                    config = raw_config if isinstance(raw_config, dict) else json.loads(raw_config)
                    if not isinstance(config, dict):
                        msg = f"config must be a JSON object, got {type(config).__name__}"
                        raise TypeError(msg)
                    new_config, failed_fields = migrate_mcp_config(config, old_key, new_key)
                except (json.JSONDecodeError, TypeError) as e:
                    failed += 1
                    print(f"   Warning: Could not parse MCP server '{server_name}' config: {e}")
                    continue
                if failed_fields:
                    failed += 1
                    print(
                        f"   Warning: Could not migrate MCP server '{server_name}' fields: {', '.join(failed_fields)}"
                    )
                    continue
                if mcp_config_tokens(config):
                    if not dry_run and new_config != config:
                        conn.execute(
                            text("UPDATE mcp_server SET config = :val WHERE id = :id"),
                            {"val": json.dumps(new_config), "id": server_id},
                        )
                    migrated += 1
        print(f"   {'Would migrate' if dry_run else 'Migrated'}: {migrated}, Failed: {failed}")
        total_migrated += migrated
        total_failed += failed

        if total_failed > 0 and not dry_run:
            print(f"\nERROR: {total_failed} values could not be migrated.")
            print("Rolling back all database changes; the secret key was not changed.")
            conn.rollback()
            sys.exit(1)

        repaired, manual_fixes = 0, []
        if repair:
            print(f"\n{step}. Repairing empty MCP server API keys...")
            step += 1
            repaired, manual_fixes = repair_mcp_api_keys(
                conn,
                old_key,
                new_key,
                dry_run=dry_run,
                use_newest=repair_use_newest,
                recreate_starter=repair_and_reset,
            )
            for fix in manual_fixes:
                print(f"   Needs a manual fix: {fix}")
            print(
                f"   {'Would repair' if dry_run else 'Repaired'}: {repaired}, Needs a manual fix: {len(manual_fixes)}"
            )

        # Verify migrated data can be decrypted with new key.
        # Skipped on dry run: nothing was written, so the DB still holds old-key ciphertext.
        if total_migrated + repaired + len(forgotten) > 0 and not dry_run:
            print(f"\n{step}. Verifying migration...")
            verified, verify_failed = verify_migration(conn, new_key)
            if verify_failed > 0:
                print(f"   ERROR: {verify_failed} records failed verification!")
                print("   Rolling back transaction...")
                conn.rollback()
                sys.exit(1)
            if verified > 0:
                print(f"   Verified {verified} sample records can be decrypted with new key")
            else:
                print("   No records to verify (all tables empty)")

        # Rollback if dry run (transaction will auto-commit on exit otherwise)
        if dry_run:
            conn.rollback()

    # Save new key only after successful database migration
    if not dry_run:
        backup_file = (
            config_dir / f"secret_key.backup.{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
        )
        write_secret_key_to_file(config_dir, old_key, backup_file.name)
        print(f"\nBacked up old key to: {backup_file}")
        write_secret_key_to_file(config_dir, new_key)
        print(f"Saved new secret key to: {config_dir / 'secret_key'}")
    else:
        print("\n[DRY RUN] Would backup old key")
        print(f"[DRY RUN] Would save new key to: {config_dir / 'secret_key'}")

    # Summary
    print("\n" + "=" * 50)
    if dry_run:
        print("DRY RUN COMPLETE")
        print(f"\nWould migrate {total_migrated} items, {total_failed} failures")
        print("\nRun without --dry-run to apply changes.")
    else:
        print("MIGRATION COMPLETE")
        print(f"\nMigrated {total_migrated} items, {total_failed} failures")
        print(f"\nBackup key location: {config_dir}/secret_key.backup.*")
        print("\nNext steps:")
        print("1. Start Langflow and verify everything works")
        print("2. Users must log in again (JWT sessions invalidated)")
        print("3. Once verified, you may delete the backup key file")

    if manual_fixes:
        print(f"\nACTION NEEDED: {len(manual_fixes)} MCP server(s) still have an empty x-api-key:")
        for fix in manual_fixes:
            print(f"  - {fix}")
        print("Give each one a working API key in Langflow. For a project's own server, delete the")
        print(
            "server and restart Langflow, which recreates it with a new key; then revoke the old key."
        )

    if forgotten and not dry_run:
        print(
            "\nStart Langflow, then the OpenRAG backend. Langflow recreates deleted starter project keys"
        )
        print(
            "and servers; OpenRAG creates its own key and rewrites the cleared Global-Var headers."
        )

    if total_failed > 0:
        print(f"\nWarning: {total_failed} items could not be migrated.")
        print("These may have been encrypted with a different key or are corrupted.")
        sys.exit(1 if not dry_run else 0)


def main():
    default_config = get_config_dir()

    parser = argparse.ArgumentParser(
        description="Migrate Langflow encrypted data to a new secret key",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Preview what will be migrated
  %(prog)s --dry-run

  # Run migration with defaults
  %(prog)s

  # Custom database and config
  %(prog)s --database-url postgresql://user:pass@host/db --config-dir /etc/langflow  # pragma: allowlist secret

  # Provide keys explicitly
  %(prog)s --old-key "current-key" --new-key "replacement-key"
        """,
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying anything",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=default_config,
        metavar="PATH",
        help=f"Langflow config directory (default: {default_config})",
    )
    parser.add_argument(
        "--database-url",
        type=str,
        default=None,
        metavar="URL",
        help="Database connection URL (default: sqlite in config dir)",
    )
    parser.add_argument(
        "--old-key",
        type=str,
        default=None,
        metavar="KEY",
        help="Current secret key (default: read from config dir)",
    )
    parser.add_argument(
        "--new-key",
        type=str,
        default=None,
        metavar="KEY",
        help="New secret key (default: auto-generated)",
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="Restore empty MCP server x-api-key values from the matching Langflow API key",
    )
    parser.add_argument(
        "--repair-use-newest",
        action="store_true",
        help="With --repair, use the newest key when several API keys match a server",
    )
    parser.add_argument(
        "--repair-and-reset",
        action="store_true",
        help=(
            "--repair, plus clear or delete values neither key decrypts where Langflow or OpenRAG "
            "recreates them (SQLite only; copies the database first)"
        ),
    )

    args = parser.parse_args()

    # Resolve database URL
    database_url = args.database_url or get_default_database_url(args.config_dir)
    if not database_url:
        print("Error: Could not determine database URL.")
        print(f"  No database found at {args.config_dir}/langflow.db")
        print("  Use --database-url to specify the database location")
        sys.exit(1)

    migrate(
        config_dir=args.config_dir,
        database_url=database_url,
        old_key=args.old_key,
        new_key=args.new_key,
        dry_run=args.dry_run,
        repair=args.repair or args.repair_use_newest or args.repair_and_reset,
        repair_use_newest=args.repair_use_newest,
        repair_and_reset=args.repair_and_reset,
    )


if __name__ == "__main__":
    main()
