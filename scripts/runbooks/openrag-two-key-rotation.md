# Runbook: rotate `OPENRAG_ENCRYPTION_KEY` online with two keys

Replaces the OpenRAG backend encryption key while the backend keeps serving. No scale-to-zero, no helper pod, no copy-and-promote: each phase is one ordinary backend restart, and the backend re-encrypts stored secrets itself.

This runbook covers the OpenRAG backend key only. The Langflow Fernet key (`LANGFLOW_SECRET_KEY`) is unrelated; rotate it with [the Langflow runbook](../migration/langflow/langflow-key-rotation-secure.md).

**Where it applies.** Two-key rotation needs both variables set in the backend's environment. That works for Docker Compose, `.env`-managed deployments, and Kubernetes manifests where you control the backend environment. The OpenRAG Helm chart doesn't render `OPENRAG_ENCRYPTION_KEY2`, and the OpenRAG Operator rejects any change to the encryption key. For those deployments, use the [offline procedure](../legacy/offline-key-rotation/full-restore-runbook.md). Without `OPENRAG_ENCRYPTION_KEY2`, the backend behaves exactly as a single-key deployment: no extra decrypt attempts and no background job.

## How it works

### Two key slots

| Variable | Role |
| --- | --- |
| `OPENRAG_ENCRYPTION_KEY` | **Primary.** Encrypts every new or updated secret. Tried first on every read. |
| `OPENRAG_ENCRYPTION_KEY2` | **Previous key, decrypt-only.** Used only to read values the primary cannot. Never encrypts. Set it only while rotating. |

The **new** key always goes in `OPENRAG_ENCRYPTION_KEY`, and the **current** production key moves to `OPENRAG_ENCRYPTION_KEY2`. Putting the new key in `OPENRAG_ENCRYPTION_KEY2` does nothing: that slot never encrypts.

### Key id (`kid`)

Every value the backend encrypts records a `kid`: the first 16 hex characters of HMAC-SHA256(key, `openrag-kid-v1`). It identifies the key without revealing it, so the backend knows which key to try first. The backend logs both kids at startup, so you can confirm which key is in which slot without printing either key.

Values written before this release have no `kid`. They are tried with the primary first, then the previous key, so an existing single-key deployment needs no change when it upgrades. Older images ignore the field, so rolling back the image still reads values written under its key.

### The background re-encryption job

When the backend starts with `OPENRAG_ENCRYPTION_KEY2` set, it starts a background job after the database migrations. Startup does not wait for it.

1. It walks every place the backend stores ciphertext:

   | Store | Contents |
   | --- | --- |
   | `users` | email, display name |
   | `user_preferences` | system prompt override, provider overrides, preferences |
   | `workspace_config` | provider and connector OAuth credentials (nested values) |
   | `snapshot_sources` | snapshot import credentials (only if the table exists) |
   | `connections.json` | connector credentials, including per-user plugin credentials |
   | `config.yaml` | legacy provider keys under `providers` |
   | OAuth token caches | Google Drive, OneDrive, and SharePoint caches in the data directory, plus every `token_file` referenced in `connections.json` |
   | Legacy state files | `conversations.json`, `session_ownership.json` |

2. Values that already carry the primary `kid` are skipped without decryption. Every other value is decrypted, with the primary key first, then the previous key, and re-encrypted with the primary key. Legacy values in the pre-PBKDF2 raw-key format are upgraded too.
3. Database rows are processed in batches of 200 with a short pause between batches. Each update applies only if the stored value is still exactly what the job read, so a concurrent write from a user request always wins and the job picks the row up again on the next pass. Files are replaced atomically, keeping their owner, group, and mode, and only if their content has not changed since the job read them. Key derivation runs off the request event loop.
4. The job repeats passes until one finds nothing left on the previous key, up to five passes. It never deletes a value, never changes plaintext values, and never stops the backend.

It logs these lines. Each one starts with `Key rotation`:

| Log line | Meaning |
| --- | --- |
| `Key rotation started` | Job running. Shows `primary_kid` and `secondary_kid`. |
| `Key rotation pass` | One per store per pass, with counts: `primary`, `secondary`, `legacy_raw_key`, `undecryptable`, `rewritten`, `conflicts`. |
| `Key rotation complete: ... OPENRAG_ENCRYPTION_KEY2 can be removed` | Every stored secret decrypts with the primary key. |
| `Key rotation stalled: stored values decrypt with neither key` | Some values are readable by neither key. They are kept unchanged. Investigate before removing `OPENRAG_ENCRYPTION_KEY2`. |
| `Key rotation stalled: values still need OPENRAG_ENCRYPTION_KEY2` | Five passes did not converge, usually because of constant concurrent writes. Restart the backend to run the job again. |
| `Key rotation failed` | Unexpected error, reported by type only. The backend keeps serving. Restart to retry. |

Restarting the backend in the middle of a pass is safe: the next start resumes from what is left.

### The status check

`utils.key_rotation status` reads every store and reports, per store, how many values decrypt with the primary key (`primary`), need the previous key (`secondary`), use the legacy raw-key format (`legacy_raw_key`), or decrypt with neither (`undecryptable`). With `--require-primary` it exits `1` unless `secondary` and `undecryptable` are both `0`. It is read-only, runs with the backend's own environment, and never prints a value. It authenticates every value with a full key derivation, so on a large tenant it can take minutes.

Logs can roll over; this check is the authoritative gate before you remove `OPENRAG_ENCRYPTION_KEY2`.

```mermaid
stateDiagram-v2
    direction LR
    P0: Phase 0, KEY = old
    P1: Phase 1, KEY = new, KEY2 = old
    P2: Phase 2, job converged, status OK
    P3: Phase 3, KEY = new
    P0 --> P1: restart
    P1 --> P2: background job
    P2 --> P3: remove KEY2, restart
    P1 --> P0: rollback, swap keys
    P2 --> P0: rollback, swap keys
```

## Before you start

- **Version.** Run a backend image that includes two-key support.
- **Single backend process.** OpenRAG already requires `UVICORN_WORKERS=1`. Restart the backend by replacing it, so no old and new process run at once: Docker Compose replaces the single container, and Kubernetes Deployments should use the `Recreate` strategy. If yours uses `RollingUpdate`, follow [Rolling deployments](#rolling-deployments).
- **Backups.** Take your normal data backup first. Backups taken before Phase 1 stay encrypted with the old key. Keep the old key in your secrets manager until those backups expire.
- **Key hygiene.** Never put a key in a command argument, shell history, ticket, or log. Use your secrets manager, hidden prompts, or files with mode 600.
- **Langflow.** Leave `LANGFLOW_SECRET_KEY` unchanged. No OpenRAG-encrypted value is stored in Langflow.

Generate the new key in a private terminal and store it in your secrets manager before you start:

```bash
openssl rand -base64 32
```

## Phase 0: upgrade with the current key

Deploy the two-key release with `OPENRAG_ENCRYPTION_KEY` unchanged and `OPENRAG_ENCRYPTION_KEY2` unset. Nothing changes for users. Existing values still decrypt on the first try, and new writes start carrying the current key's `kid`.

Let it run through your normal soak period. Rotate only after the new image is the one you would roll back to: if you roll back the image after Phase 1, the older image can only use one key.

**Check:** the status command exits `0`. See [Run the status command](#run-the-status-command).

## Phase 1: add the new key

In one configuration change, set:

- `OPENRAG_ENCRYPTION_KEY` = the **new** key
- `OPENRAG_ENCRYPTION_KEY2` = the **current** production key

Then restart the backend once. Use the steps for your deployment in [Set the keys](#set-the-keys).

**Check:**

```bash
# Docker Compose
docker compose logs openrag-backend | grep -E 'Two-key mode|Key rotation'
# Kubernetes
kubectl -n $NS logs deploy/$DEP -c backend | grep -E 'Two-key mode|Key rotation'
```

- `Two-key mode` shows two different kids, and `Key rotation started` follows it.
- There are no `Failed to decrypt` errors. Sign in, open a chat that uses a stored provider key, and sync a connector.

**Rollback:** swap the keys, so `OPENRAG_ENCRYPTION_KEY` holds the old key and `OPENRAG_ENCRYPTION_KEY2` holds the new one, then restart. The job moves everything back to the old key. Do not just remove the new key: values written since Phase 1 are encrypted with it.

## Phase 2: wait for the job, then run the status check

Wait for `Key rotation complete`, then run the status check with `--require-primary`. It must exit `0`:

```text
store                          primary       secondary  legacy_raw_key   undecryptable
config.yaml                          1               0               0               0
connections.json                     4               0               0               0
oauth token caches                   2               0               0               0
user_preferences                    12               0               0               0
users                               40               0               0               0
workspace_config                     3               0               0               0
```

If `undecryptable` is not `0`, those values decrypt with neither key. They were most likely broken before the rotation, for example written under some third key. Find their store from the report and fix or delete them on purpose before you continue. Removing `OPENRAG_ENCRYPTION_KEY2` does not make them any worse, but it does make values still on `secondary` unreadable.

**Rollback:** same as Phase 1.

## Phase 3: remove the previous key

Unset `OPENRAG_ENCRYPTION_KEY2` and restart.

**Check:** run the status check with `--require-primary`. It must exit `0`, and logs must contain no `Failed to decrypt` errors. Repeat the smoke test.

**Rollback:** set `OPENRAG_ENCRYPTION_KEY2` back to the old key and restart. Nothing is lost, because every value is now on the new key.

Keep the old key in your secrets manager until backups taken before Phase 1 expire, then destroy it. Record the rotation date, operator, and both kids in your change record.

## Set the keys

### Docker Compose or a `.env` file

Edit the backend `.env` next to `docker-compose.yml`. `docker-compose.yml` passes both variables to the `openrag-backend` service.

```bash
# Phase 1
OPENRAG_ENCRYPTION_KEY=<new key>
OPENRAG_ENCRYPTION_KEY2=<old key>
```

```bash
docker compose up -d openrag-backend
```

For Phase 3, delete the `OPENRAG_ENCRYPTION_KEY2` line, then run the same command again. The OpenRAG TUI keeps `.env` lines it does not manage, so saving settings in the TUI does not remove `OPENRAG_ENCRYPTION_KEY2`.

### Kubernetes manifests you manage

Put both keys in the Secret that feeds the backend's environment or its `.env`, then restart the backend. For Phase 3, remove `OPENRAG_ENCRYPTION_KEY2` and restart again. Never put a key in a command argument; load it from a file or your secrets manager.

### Rolling deployments

If your backend Deployment uses `RollingUpdate`, an old pod (`KEY=old` only) can briefly run beside a new pod that already writes with the new key. Split Phase 1 into two restarts so that every pod can read both keys at every moment:

1. **1a:** `OPENRAG_ENCRYPTION_KEY=<old>`, `OPENRAG_ENCRYPTION_KEY2=<new>`. Writes stay on the old key. Pods learn the new key.
2. **1b:** `OPENRAG_ENCRYPTION_KEY=<new>`, `OPENRAG_ENCRYPTION_KEY2=<old>`. Pods still on 1a can read the new pods' writes.

Then continue with Phase 2.

## Run the status command

The command runs in the backend's working directory (`/app`), so relative data and config paths resolve the same way they do for the backend.

```bash
# Docker Compose
docker compose exec -e PYTHONPATH=/app/src openrag-backend \
  /app/.venv/bin/python -m utils.key_rotation status --require-primary
echo "exit=$?"

# Kubernetes
kubectl -n $NS exec deploy/$DEP -c backend -- \
  env PYTHONPATH=/app/src /app/.venv/bin/python -m utils.key_rotation status --require-primary
echo "exit=$?"
```

| Exit code | Meaning |
| --- | --- |
| `0` | Every stored secret decrypts with `OPENRAG_ENCRYPTION_KEY`. |
| `1` | Some values need `OPENRAG_ENCRYPTION_KEY2` or decrypt with neither key. `NOT READY` is printed to stderr. |
| `2` | The check could not finish: `OPENRAG_ENCRYPTION_KEY` is not set, a required table is missing (wrong `DATABASE_URL` or an unmigrated database), or another error occurred. Only the error type or a message written by the check is printed, never stored content. |

Add `--json` for machine-readable counts.

## Emergency rotation (suspected key compromise)

Follow the same phases with no soak period. Run Phase 3 as soon as the status check passes, then revoke the old key everywhere it was stored. The old key stays loaded in the backend process until Phase 3 completes. If the old key must never be loaded into the running backend again, use the offline procedure instead.

## Misconfigurations the backend catches

| Configuration | Result |
| --- | --- |
| `OPENRAG_ENCRYPTION_KEY2` set, `OPENRAG_ENCRYPTION_KEY` unset | The backend refuses to start. The previous key alone cannot encrypt anything. |
| `OPENRAG_ENCRYPTION_KEY2` equals `OPENRAG_ENCRYPTION_KEY` | Warning. `OPENRAG_ENCRYPTION_KEY2` is ignored and no job starts. |
| A value encrypted under neither key | Counted as `undecryptable` and kept unchanged. The backend keeps serving, and the request that reads that value fails as it does today. |

## When to use the offline procedure instead

Use [the offline procedure](../legacy/offline-key-rotation/full-restore-runbook.md) (reference: [offline-rotation-reference.md](../legacy/offline-key-rotation/offline-rotation-reference.md)) only when:

- the backend cannot start, so no background job can run
- token caches live outside the data directory and are not referenced by `connections.json`, so the backend cannot find them
- the old key must never be loaded into the running backend
- the deployment uses the OpenRAG Helm chart or Operator
