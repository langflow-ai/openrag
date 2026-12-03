import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
from enum import Enum
from typing import Any

import aiofiles
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from utils.logging_config import get_logger

logger = get_logger(__name__)

# KDF Constants
ENCRYPTION_ALGORITHM = "AES-256-GCM"
KDF_ALGORITHM = hashes.SHA256()
KDF_ITERATIONS = 100000

PRIMARY_KEY_ENV = "OPENRAG_ENCRYPTION_KEY"
SECONDARY_KEY_ENV = "OPENRAG_ENCRYPTION_KEY2"
# Domain separator for key ids. Changing it orphans every stored kid.
_KID_CONTEXT = b"openrag-kid-v1"

_cached_master_secret: str | None = None
_cached_secondary_secret: str | None = None


class KeySlot(Enum):
    """Which configured key authenticated a stored value."""

    PRIMARY = "primary"
    SECONDARY = "secondary"


def key_id(secret: str) -> str:
    """Non-reversible identifier of a key, stored as ``kid`` in new envelopes."""
    return hmac.new(secret.encode("utf-8"), _KID_CONTEXT, hashlib.sha256).hexdigest()[:16]


def get_master_secret() -> str | None:
    """Retrieve the primary key: the only key used to encrypt."""
    global _cached_master_secret
    if _cached_master_secret is not None:
        return _cached_master_secret

    secret_str = os.environ.get(PRIMARY_KEY_ENV)

    if not secret_str:
        if os.environ.get("OPENRAG_ENFORCE_PREREQUISITES", "false").lower() in ("true", "1", "yes"):
            raise RuntimeError(
                "CRITICAL: OPENRAG_ENFORCE_PREREQUISITES is enabled but no master encryption key "
                "could be retrieved from OPENRAG_ENCRYPTION_KEY. "
                "Application will not start in unencrypted mode."
            )
        return None

    _cached_master_secret = secret_str
    return secret_str


def get_secondary_secret() -> str | None:
    """Retrieve the decrypt-only key used while rotating away from it.

    Returns None when unset, when no primary key is configured, or when it
    equals the primary key (startup rejects or warns about those cases).
    """
    global _cached_secondary_secret
    if _cached_secondary_secret is not None:
        return _cached_secondary_secret

    secret_str = os.environ.get(SECONDARY_KEY_ENV)
    if not secret_str:
        return None
    primary = get_master_secret()
    if primary is None or secret_str == primary:
        return None

    _cached_secondary_secret = secret_str
    return secret_str


def enforce_startup_prerequisites():
    """
    Validates the encryption keys. This should be called early during application startup.

    Exits when ENFORCE_PREREQUISITES is set without a primary key, or when the
    decrypt-only secondary key is set without a primary key.
    """
    try:
        primary = get_master_secret()
    except RuntimeError as e:
        logger.critical(str(e))
        sys.exit(1)

    secondary = os.environ.get(SECONDARY_KEY_ENV)
    if not secondary:
        return
    if primary is None:
        logger.critical(
            "CRITICAL: OPENRAG_ENCRYPTION_KEY2 is set but OPENRAG_ENCRYPTION_KEY is not. "
            "OPENRAG_ENCRYPTION_KEY2 only decrypts; set the new key in OPENRAG_ENCRYPTION_KEY."
        )
        sys.exit(1)
    if secondary == primary:
        logger.warning(
            "OPENRAG_ENCRYPTION_KEY2 equals OPENRAG_ENCRYPTION_KEY and is ignored; "
            "remove it, or set it to the previous key to rotate."
        )
        return
    logger.info(
        "Two-key mode: OPENRAG_ENCRYPTION_KEY2 is decrypt-only",
        primary_kid=key_id(primary),
        secondary_kid=key_id(secondary),
    )


def encrypt_secret(plaintext: str, tenant_id: str = "openrag") -> dict[str, Any] | str:
    """
    Encrypt a plaintext secret using AES-256-GCM and PBKDF2HMAC.
    Returns a JSON-serializable dictionary with the ciphertext and metadata.
    If master secret is not set, returns the plaintext string for backward compatibility.
    """
    if not isinstance(plaintext, str) or not plaintext:
        return plaintext

    master_secret = get_master_secret()
    if not master_secret:
        return plaintext

    try:
        return _encrypt_with_key(plaintext, master_secret, tenant_id)
    except Exception as e:
        logger.error(f"Failed to encrypt secret: {e}")
        # If encryption fails, fallback to plaintext so we don't lose data
        return plaintext


def _derive_key(master_secret: str, salt: bytes) -> bytes:
    return PBKDF2HMAC(
        algorithm=KDF_ALGORITHM, length=32, salt=salt, iterations=KDF_ITERATIONS
    ).derive(master_secret.encode("utf-8"))


def _encrypt_with_key(plaintext: str, master_secret: str, tenant_id: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    aad = f"tenant_id:{tenant_id}".encode()
    ciphertext = AESGCM(_derive_key(master_secret, salt)).encrypt(nonce, plaintext.encode(), aad)
    return {
        "version": "1.0",
        "algorithm": ENCRYPTION_ALGORITHM,
        "kdf": "PBKDF2HMAC-SHA256",
        "tenant_id": tenant_id,
        "kid": key_id(master_secret),
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


def _decrypt_with_key(
    payload: dict[str, Any], master_secret: str, expected_tenant_id: str | None
) -> str:
    payload_tenant_id = payload.get("tenant_id")
    if expected_tenant_id is not None and payload_tenant_id not in (None, expected_tenant_id):
        raise ValueError("Tenant ID in payload does not match expected tenant ID.")
    tenant_id = (
        expected_tenant_id if expected_tenant_id is not None else payload_tenant_id or "openrag"
    )
    aad = f"tenant_id:{tenant_id}".encode()
    # Before PBKDF2 was introduced, the master secret was used as a raw Base64 key.
    key = (
        _derive_key(master_secret, base64.b64decode(payload["salt"]))
        if "salt" in payload
        else base64.b64decode(master_secret)
    )
    plaintext = AESGCM(key).decrypt(
        base64.b64decode(payload["nonce"]), base64.b64decode(payload["ciphertext"]), aad
    )
    return plaintext.decode()


def _candidate_keys(payload: dict[str, Any]) -> list[tuple[KeySlot, str]]:
    """Configured keys in try order: the key named by ``kid`` first, then the rest.

    A ``kid`` that names no configured key (or a stale one left by an older
    rewrite) only reorders; every configured key is still tried.
    """
    primary = get_master_secret()
    if not primary:
        return []
    keys = [(KeySlot.PRIMARY, primary)]
    if secondary := get_secondary_secret():
        keys.append((KeySlot.SECONDARY, secondary))
    kid = payload.get("kid")
    if kid and len(keys) > 1 and key_id(keys[1][1]) == kid:
        keys.reverse()
    return keys


def _decrypt_any(payload: dict[str, Any], expected_tenant_id: str | None) -> tuple[str, KeySlot]:
    """Decrypt with the configured keys without logging; raises ValueError."""
    if payload.get("algorithm") != ENCRYPTION_ALGORITHM or "ciphertext" not in payload:
        raise ValueError(
            "Invalid encrypted secret payload: expected AES-256-GCM envelope with 'algorithm' "
            "set to 'AES-256-GCM' and a 'ciphertext' field."
        )

    keys = _candidate_keys(payload)
    if not keys:
        raise ValueError(
            "Master secret not found in environment, but encrypted secret detected in config."
        )

    error: Exception | None = None
    for slot, secret in keys:
        try:
            return _decrypt_with_key(payload, secret, expected_tenant_id), slot
        except Exception as e:
            error = e
    raise ValueError(f"Failed to decrypt secret: {error}") from error


def decrypt_secret_with_slot(
    payload: dict[str, Any], expected_tenant_id: str | None = None
) -> tuple[str, KeySlot]:
    """Decrypt an AES-256-GCM envelope and report which configured key authenticated it."""
    try:
        return _decrypt_any(payload, expected_tenant_id)
    except ValueError as e:
        logger.error(str(e))
        raise


def decrypt_secret(payload: dict[str, Any] | str, expected_tenant_id: str | None = None) -> str:
    """
    Decrypt a secret payload using AES-256-GCM.
    Tries the key named by the envelope's ``kid`` first, then the other configured key.
    Supports backward compatibility with non-KDF base64 raw keys.
    If expected_tenant_id is provided, it is used as the authoritative tenant identifier
    for constructing the AES-GCM AAD, and the payload's tenant_id (if present) must match it.
    """
    if not isinstance(payload, dict):
        return payload
    return decrypt_secret_with_slot(payload, expected_tenant_id)[0]


def needs_reencryption(payload: dict[str, Any], slot: KeySlot) -> bool:
    """True when a decrypted envelope should be rewritten with the primary key."""
    return slot is KeySlot.SECONDARY or "salt" not in payload


def reencrypt_to_primary(payload: Any, tenant_id: str | None) -> Any:
    """Return an envelope re-encrypted with the primary key if it still needs another key.

    For callers that write stored envelopes back without decrypting them (opaque
    or quarantined records), so a save never reintroduces previous-key ciphertext
    after the background rotation moved it. Anything else, including values no
    configured key can read, is returned unchanged.
    """
    primary = get_master_secret()
    if (
        not primary
        or not isinstance(payload, dict)
        or payload.get("algorithm") != ENCRYPTION_ALGORITHM
        or (payload.get("kid") == key_id(primary) and "salt" in payload)
        # Single-key mode: untagged values are on the primary; skip the key derivation.
        or (get_secondary_secret() is None and "salt" in payload)
    ):
        return payload
    try:
        plaintext, slot = _decrypt_any(payload, tenant_id)
    except ValueError:
        return payload
    if not needs_reencryption(payload, slot):
        return payload
    tenant = tenant_id if tenant_id is not None else payload.get("tenant_id") or "openrag"
    return {**payload, **_encrypt_with_key(plaintext, primary, tenant)}


def reencrypt_tree_to_primary(value: Any, tenant_id: str | None) -> Any:
    """Apply :func:`reencrypt_to_primary` to every envelope nested in dicts and lists.

    Returns ``value`` itself when nothing changed, so callers can compare by identity.
    """
    if isinstance(value, dict):
        if value.get("algorithm") == ENCRYPTION_ALGORITHM:
            return reencrypt_to_primary(value, tenant_id)
        changes = {}
        for key, item in value.items():
            updated = reencrypt_tree_to_primary(item, tenant_id)
            if updated is not item:
                changes[key] = updated
        return {**value, **changes} if changes else value
    if isinstance(value, list):
        updated_list = [reencrypt_tree_to_primary(item, tenant_id) for item in value]
        if any(new is not old for new, old in zip(updated_list, value, strict=True)):
            return updated_list
    return value


async def read_encrypted_file(file_path: str) -> tuple[str | None, bool]:
    """
    Reads an encrypted or plaintext JSON/string file.
    Returns a tuple: (file_content_as_string, needs_upgrade_boolean)
    """
    if not os.path.exists(file_path):
        return None, False

    try:
        async with aiofiles.open(file_path) as f:
            raw_data = await f.read()

        if not raw_data.strip():
            return raw_data, False

        file_json = json.loads(raw_data)
        if isinstance(file_json, dict) and file_json.get("algorithm") == ENCRYPTION_ALGORITHM:
            expected_tenant_id = os.getenv("OPENRAG_TENANT_ID")
            decrypted_str, slot = decrypt_secret_with_slot(
                file_json, expected_tenant_id=expected_tenant_id
            )
            return decrypted_str, needs_reencryption(file_json, slot)
        else:
            # It's plaintext
            needs_upgrade = get_master_secret() is not None
            return raw_data, needs_upgrade
    except json.JSONDecodeError:
        # Not a JSON dict, could be MSAL plaintext string or something else
        needs_upgrade = get_master_secret() is not None
        return raw_data, needs_upgrade
    except Exception as e:
        logger.error(f"Failed to read encrypted file {file_path}: {e}")
        return None, False


async def write_encrypted_file(file_path: str, data: str):
    """
    Encrypts string data (if key is present) and writes to file.
    """
    tenant_id = os.getenv("OPENRAG_TENANT_ID") or "openrag"
    encrypted = encrypt_secret(data, tenant_id=tenant_id)
    payload_to_write = json.dumps(encrypted, indent=2) if isinstance(encrypted, dict) else data

    # Write a private temp file, then rename on the event loop thread. The rename
    # is atomic, so readers and the key rotation job never see a truncated file.
    parent = os.path.dirname(os.path.abspath(file_path))
    os.makedirs(parent, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(prefix=f".{os.path.basename(file_path)}.", dir=parent)
    os.close(fd)
    try:
        async with aiofiles.open(temporary_path, "w") as f:
            await f.write(payload_to_write)
        os.replace(temporary_path, file_path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
