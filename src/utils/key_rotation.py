"""Re-encrypt stored secrets from OPENRAG_ENCRYPTION_KEY2 to OPENRAG_ENCRYPTION_KEY.

The backend starts :func:`rotate_until_converged` in the background when the
decrypt-only key is set. ``python -m utils.key_rotation status`` reports, per
store, which key each stored value needs; operators run it with
``--require-primary`` before removing OPENRAG_ENCRYPTION_KEY2.

The store inventory below is the source of truth for every place the backend
keeps ciphertext. The standalone offline tool
(scripts/legacy/offline-key-rotation/rotate_encryption_key.py) cannot import
OpenRAG code, so it keeps its own copy; tests/unit/test_key_rotation.py
asserts the two agree.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import stat
import sys
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import yaml
from sqlalchemy import JSON, MetaData, Table, Text, cast, inspect, select
from sqlalchemy.ext.asyncio import AsyncEngine

from config.paths import get_config_file_path, get_data_path
from utils.encryption import (
    ENCRYPTION_ALGORITHM,
    KeySlot,
    _decrypt_any,
    _encrypt_with_key,
    get_master_secret,
    get_secondary_secret,
    key_id,
)
from utils.logging_config import get_logger

logger = get_logger(__name__)

# table -> (primary key, AES-GCM tenant, encrypted columns)
DB_FIELDS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "users": ("id", "user_pii", ("email", "display_name")),
    "user_preferences": (
        "user_id",
        "user_pref",
        ("agent_system_prompt_override", "provider_overrides", "preferences_json"),
    ),
    "workspace_config": ("section", "openrag", ("value",)),
    # Optional OpenSearch snapshot-import schema; its credentials use the default tenant.
    "snapshot_sources": ("id", "openrag", ("access_key_enc", "secret_key_enc")),
}
OPTIONAL_TABLES = frozenset({"snapshot_sources"})
TOKEN_CACHE_NAME = re.compile(
    r"(?:google_drive|onedrive|sharepoint)_(?:token(?:_.+)?|.+_[0-9a-f]{8})\.json"
)
LEGACY_FILES = ("conversations.json", "session_ownership.json")
CONNECTIONS_FILE = "connections.json"

TOKEN_CACHES = "oauth token caches"
LEGACY_STATE = "legacy state files"
MAX_PASSES = 5

_KEY_SLOT_HINT = "OPENRAG_ENCRYPTION_KEY2"


class RotationError(RuntimeError):
    """An operator-safe error: its message never contains stored values."""


@dataclass
class StoreCounts:
    """Per-store tally. ``secondary`` and ``undecryptable`` block removing KEY2."""

    primary: int = 0
    secondary: int = 0
    legacy_raw_key: int = 0
    undecryptable: int = 0
    rewritten: int = 0
    conflicts: int = 0

    def as_dict(self) -> dict[str, int]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


class RotationReport:
    def __init__(self) -> None:
        self.stores: dict[str, StoreCounts] = defaultdict(StoreCounts)

    def total(self, name: str) -> int:
        return sum(getattr(counts, name) for counts in self.stores.values())

    @property
    def safe_to_remove_secondary(self) -> bool:
        return self.total("secondary") == 0 and self.total("undecryptable") == 0


def _is_envelope(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and value.get("algorithm") == ENCRYPTION_ALGORITHM
        and "ciphertext" in value
    )


class _Pass:
    """One walk over stored values; rewrites only when ``rewrite`` is set."""

    def __init__(self, report: RotationReport, *, rewrite: bool) -> None:
        self.report = report
        self.rewrite = rewrite
        self.primary = get_master_secret()
        if not self.primary:
            raise RotationError("OPENRAG_ENCRYPTION_KEY is not set")
        self.primary_kid = key_id(self.primary)

    def envelope(
        self,
        value: dict[str, Any],
        tenant: str | None,
        store: str,
        transform: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        """Count one envelope and, when rewriting, return it re-encrypted with the primary.

        ``transform`` rewrites the plaintext of a whole-file envelope whose
        contents hold further envelopes (legacy encrypted connections.json).
        """
        counts = self.report.stores[store]
        # The background job trusts the kid so already-rotated values cost no
        # key derivation. The status command authenticates every value.
        if (
            self.rewrite
            and transform is None
            and value.get("kid") == self.primary_kid
            and "salt" in value
        ):
            counts.primary += 1
            return value
        try:
            plaintext, slot = _decrypt_any(value, tenant)
        except ValueError:
            counts.undecryptable += 1
            return value
        inner = transform(plaintext) if transform is not None else plaintext
        if slot is KeySlot.SECONDARY:
            counts.secondary += 1
        elif "salt" not in value:
            counts.legacy_raw_key += 1
        else:
            counts.primary += 1
            if inner is plaintext:
                return value
        if not self.rewrite:
            return value
        aad_tenant = tenant if tenant is not None else value.get("tenant_id") or "openrag"
        # Keep any extra envelope metadata; replace the cryptographic fields and kid.
        return {**value, **_encrypt_with_key(inner, self.primary, aad_tenant)}

    def tree(self, value: Any, tenant: str | None, store: str) -> Any:
        if _is_envelope(value):
            return self.envelope(value, tenant, store)
        if isinstance(value, dict):
            changes = {}
            for key, item in value.items():
                updated = self.tree(item, tenant, store)
                if updated is not item:
                    changes[key] = updated
            return {**value, **changes} if changes else value
        if isinstance(value, list):
            updated_list = [self.tree(item, tenant, store) for item in value]
            if any(new is not old for new, old in zip(updated_list, value, strict=True)):
                return updated_list
        return value


# --------------------------------------------------------------------------- DB


def _decode_column(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw  # legacy plaintext


async def _rotate_table(
    engine: AsyncEngine, run: _Pass, name: str, batch_size: int, pause: float
) -> None:
    pk_name, tenant, columns = DB_FIELDS[name]

    def reflect(sync_conn):
        if not inspect(sync_conn).has_table(name):
            return None
        return Table(name, MetaData(), autoload_with=sync_conn, resolve_fks=False)

    async with engine.connect() as conn:
        table = await conn.run_sync(reflect)
    if table is None:
        if name in OPTIONAL_TABLES:
            return
        # A wrong DATABASE_URL or an unmigrated database must not pass as "rotated".
        raise RotationError(f"required table {name} is missing")

    pk = table.c[pk_name]
    raw_columns = [cast(table.c[column], Text).label(column) for column in columns]
    last = None
    while True:
        query = select(pk, *raw_columns).order_by(pk).limit(batch_size)
        if last is not None:
            query = query.where(pk > last)
        async with engine.connect() as conn:
            rows = (await conn.execute(query)).mappings().all()
        if not rows:
            return
        last = rows[-1][pk_name]
        # Key derivation is CPU-bound; keep it off the event loop.
        updates = await asyncio.to_thread(_plan_rows, run, table, rows, pk_name, tenant, columns)
        if updates:
            async with engine.begin() as conn:
                for identity, originals, values in updates:
                    guard = [pk == identity] + [
                        cast(table.c[column], Text) == raw for column, raw in originals.items()
                    ]
                    result = await conn.execute(table.update().where(*guard).values(values))
                    counts = run.report.stores[name]
                    if result.rowcount:
                        counts.rewritten += len(values)
                    else:
                        counts.conflicts += 1  # a concurrent write won; next pass re-reads
        if pause:
            await asyncio.sleep(pause)


def _plan_rows(run: _Pass, table: Table, rows, pk_name: str, tenant: str, columns):
    updates = []
    for row in rows:
        originals: dict[str, str] = {}
        values: dict[str, Any] = {}
        for column in columns:
            raw = row[column]
            if not raw:
                continue
            stored = _decode_column(raw)
            if isinstance(table.c[column].type, JSON):
                updated = run.tree(stored, tenant, table.name)
                serialized = updated
            elif _is_envelope(stored):
                updated = run.envelope(stored, tenant, table.name)
                serialized = json.dumps(updated, separators=(",", ":"))
            else:
                continue
            if updated is not stored:
                originals[column] = raw
                values[column] = serialized
        if values:
            updates.append((row[pk_name], originals, values))
    return updates


# ------------------------------------------------------------------------ files


def _file_tenant() -> str | None:
    return os.getenv("OPENRAG_TENANT_ID") or None


def _replace_if_unchanged(path: Path, original: str, text: str) -> bool:
    """Atomically replace ``path`` unless it changed since it was read.

    Runs without awaiting, so no other coroutine of this single-process backend
    can write the file between the check and the rename.
    """
    if path.read_text(encoding="utf-8") != original:
        return False
    info = path.stat()
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(text.encode("utf-8"))
            output.flush()
            fd = output.fileno()
            if (os.fstat(fd).st_uid, os.fstat(fd).st_gid) != (info.st_uid, info.st_gid):
                os.fchown(fd, info.st_uid, info.st_gid)
            os.fchmod(fd, stat.S_IMODE(info.st_mode))
            os.fsync(fd)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    temp.replace(path)
    return True


def _connection_list(document: Any) -> list[Any]:
    records = document.get("connections") if isinstance(document, dict) else document
    return records if isinstance(records, list) else []


def _rotate_connections(run: _Pass, document: Any) -> Any:
    changed = False
    records = []
    for record in _connection_list(document):
        settings = record.get("config") if isinstance(record, dict) else None
        if isinstance(settings, dict):
            # Same AAD tenant ConnectionManager.save_connections uses.
            owner = record.get("user_id") or "openrag"
            updated = run.tree(settings, owner, CONNECTIONS_FILE)
            if updated is not settings:
                record = {**record, "config": updated}
                changed = True
        records.append(record)
    if not changed:
        return document
    if isinstance(document, dict):
        return {**document, "connections": records}
    return records


def _token_file_references(document: Any) -> list[Path]:
    paths = []
    for record in _connection_list(document):
        settings = record.get("config") if isinstance(record, dict) else None
        stored = settings.get("token_file") if isinstance(settings, dict) else None
        if isinstance(stored, str) and stored:
            paths.append(Path(stored))
    return paths


def _plan_files(run: _Pass) -> list[tuple[str, Path, str, str]]:
    """Return (store, path, original text, rewritten text) for files that changed."""
    data = Path(get_data_path())
    plan = []
    token_paths: dict[Path, Path] = {}

    connections = data / CONNECTIONS_FILE
    if connections.is_file():
        original = connections.read_text(encoding="utf-8")
        document = json.loads(original) if original.strip() else None
        if _is_envelope(document):
            references: list[Path] = []

            def rotate_inner(plaintext: str) -> str:
                inner = json.loads(plaintext)
                references.extend(_token_file_references(inner))
                updated_inner = _rotate_connections(run, inner)
                return plaintext if updated_inner is inner else json.dumps(updated_inner)

            updated = run.envelope(document, _file_tenant(), CONNECTIONS_FILE, rotate_inner)
            for path in references:
                token_paths.setdefault(path.resolve(), path)
        else:
            updated = _rotate_connections(run, document)
            for path in _token_file_references(document):
                token_paths.setdefault(path.resolve(), path)
        if updated is not document:
            plan.append(
                (CONNECTIONS_FILE, connections, original, json.dumps(updated, indent=2) + "\n")
            )

    config = Path(get_config_file_path())
    if config.is_file():
        original = config.read_text(encoding="utf-8")
        document = yaml.safe_load(original)
        if isinstance(document, dict) and "providers" in document:
            updated = run.tree(document["providers"], "openrag", "config.yaml")
            if updated is not document["providers"]:
                text = yaml.safe_dump({**document, "providers": updated}, sort_keys=False)
                plan.append(("config.yaml", config, original, text))

    if data.is_dir():
        for path in data.iterdir():
            if TOKEN_CACHE_NAME.fullmatch(path.name):
                token_paths.setdefault(path.resolve(), path)
    files = [(TOKEN_CACHES, path) for path in token_paths.values()]
    files += [(LEGACY_STATE, data / name) for name in LEGACY_FILES]
    for store, path in files:
        if not path.is_file():
            continue
        original = path.read_text(encoding="utf-8")
        try:
            document = json.loads(original)
        except ValueError:
            continue  # plaintext MSAL cache or other legacy text
        if not _is_envelope(document):
            continue
        updated = run.envelope(document, _file_tenant(), store)
        if updated is not document:
            plan.append((store, path, original, json.dumps(updated, indent=2)))
    return plan


async def _rotate_files(run: _Pass) -> None:
    plan = await asyncio.to_thread(_plan_files, run)
    if not run.rewrite:
        return
    for store, path, original, text in plan:
        counts = run.report.stores[store]
        try:
            replaced = _replace_if_unchanged(path, original, text)
        except OSError as error:
            logger.warning(
                "Key rotation: cannot rewrite file", store=store, error=type(error).__name__
            )
            replaced = False
        if replaced:
            counts.rewritten += 1
        else:
            counts.conflicts += 1


# ------------------------------------------------------------------------- run


async def run_pass(
    engine: AsyncEngine, *, rewrite: bool, batch_size: int = 200, pause: float = 0.0
) -> RotationReport:
    """Walk every store once. ``rewrite=False`` is read-only."""
    report = RotationReport()
    run = _Pass(report, rewrite=rewrite)
    for name in DB_FIELDS:
        await _rotate_table(engine, run, name, batch_size, pause)
    await _rotate_files(run)
    return report


def _log_pass(number: int, report: RotationReport) -> None:
    for store, counts in sorted(report.stores.items()):
        logger.info("Key rotation pass", pass_number=number, store=store, **counts.as_dict())


async def rotate_until_converged(
    engine: AsyncEngine, *, batch_size: int = 200, pause: float = 0.05
) -> RotationReport:
    """Re-encrypt to the primary key until nothing needs the secondary key."""
    secondary = get_secondary_secret()
    if secondary is None:
        raise RotationError(f"{_KEY_SLOT_HINT} is not set")
    logger.info(
        "Key rotation started",
        primary_kid=key_id(get_master_secret() or ""),
        secondary_kid=key_id(secondary),
    )
    report = RotationReport()
    for number in range(1, MAX_PASSES + 1):
        report = await run_pass(engine, rewrite=True, batch_size=batch_size, pause=pause)
        _log_pass(number, report)
        pending = report.total("secondary") + report.total("legacy_raw_key")
        if pending == 0:
            if report.total("undecryptable"):
                logger.warning(
                    "Key rotation stalled: stored values decrypt with neither key",
                    undecryptable=report.total("undecryptable"),
                )
            else:
                logger.info(
                    "Key rotation complete: every stored secret decrypts with "
                    "OPENRAG_ENCRYPTION_KEY; OPENRAG_ENCRYPTION_KEY2 can be removed"
                )
            return report
    logger.warning(
        "Key rotation stalled: values still need OPENRAG_ENCRYPTION_KEY2",
        passes=MAX_PASSES,
        remaining=report.total("secondary") + report.total("legacy_raw_key"),
        conflicts=report.total("conflicts"),
    )
    return report


async def run_in_background(engine: AsyncEngine) -> None:
    """Lifespan entry point: never raises into the event loop."""
    try:
        await rotate_until_converged(engine)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001
        logger.error("Key rotation failed", error=type(error).__name__)


# ------------------------------------------------------------------------- CLI


def _format(report: RotationReport) -> Iterator[str]:
    names = [f.name for f in fields(StoreCounts) if f.name not in ("rewritten", "conflicts")]
    yield "store".ljust(22) + "".join(name.rjust(16) for name in names)
    for store, counts in sorted(report.stores.items()):
        yield store.ljust(22) + "".join(str(getattr(counts, n)).rjust(16) for n in names)


async def _status(require_primary: bool, as_json: bool) -> int:
    from db.engine import dispose_engine, init_engine

    engine = init_engine()
    try:
        report = await run_pass(engine, rewrite=False)
    finally:
        await dispose_engine()
    if as_json:
        print(json.dumps({store: c.as_dict() for store, c in sorted(report.stores.items())}))
    else:
        print("\n".join(_format(report)))
    safe = report.safe_to_remove_secondary
    print(
        "OK: every stored secret decrypts with OPENRAG_ENCRYPTION_KEY"
        if safe
        else "NOT READY: some stored secrets need OPENRAG_ENCRYPTION_KEY2 or decrypt with neither key",
        file=sys.stderr,
    )
    return 1 if require_primary and not safe else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m utils.key_rotation", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="read-only per-store report; never prints values")
    status.add_argument(
        "--require-primary",
        action="store_true",
        help="exit 1 unless every value decrypts with OPENRAG_ENCRYPTION_KEY",
    )
    status.add_argument("--json", action="store_true", help="machine-readable counts")
    args = parser.parse_args(argv)
    try:
        if not get_master_secret():
            print("OPENRAG_ENCRYPTION_KEY is not set", file=sys.stderr)
            return 2
        return asyncio.run(_status(args.require_primary, args.json))
    except Exception as error:  # noqa: BLE001
        # YAML, JSON and SQL errors can quote stored values; report the type only.
        print(f"status failed: {type(error).__name__}: {_safe_reason(error)}", file=sys.stderr)
        return 2


def _safe_reason(error: Exception) -> str:
    """Messages written by this module or by key loading are safe to show."""
    if isinstance(error, RotationError) or str(error).startswith("CRITICAL: OPENRAG_"):
        return str(error)
    return "details withheld"


if __name__ == "__main__":
    import bootstrap  # noqa: F401 — loads /app/.env and logging, like the backend

    raise SystemExit(main())
