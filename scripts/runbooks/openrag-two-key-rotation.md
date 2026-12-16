# Runbook: rotate `OPENRAG_ENCRYPTION_KEY` online with two keys

This runbook replaces the OpenRAG backend encryption key while the backend keeps serving. You set the new key next to the old one, restart, and the backend re-encrypts every stored secret by itself. A full rotation takes **two restarts** and no downtime beyond those restarts.

**Scope.** This covers the OpenRAG backend key only. The Langflow Fernet key (`LANGFLOW_SECRET_KEY`) is unrelated; rotate it with [the Langflow runbook](../migration/langflow/langflow-key-rotation-secure.md).

**Where it works.** Docker Compose, `.env`-managed deployments, and Kubernetes manifests where you control the backend's environment. The OpenRAG Helm chart doesn't render `OPENRAG_ENCRYPTION_KEY2`, and the OpenRAG Operator rejects any change to the encryption key; for those, use the [offline procedure](../legacy/offline-key-rotation/full-restore-runbook.md).

## The two rules

1. **The new key goes in `OPENRAG_ENCRYPTION_KEY`. The old key goes in `OPENRAG_ENCRYPTION_KEY2`.**
   `OPENRAG_ENCRYPTION_KEY` encrypts everything and is tried first. `OPENRAG_ENCRYPTION_KEY2` only decrypts, so the backend can still read data written with the old key. A new key placed in `OPENRAG_ENCRYPTION_KEY2` is never used.
2. **Restart after every key change.**
   The backend reads both variables only when it starts. Changing either one without a restart does nothing. Each restart must stop the old backend before the new one starts: Docker Compose replaces the container, and Kubernetes Deployments must use the `Recreate` strategy (not `RollingUpdate`).

## Full rotation: the short version

| Step | `OPENRAG_ENCRYPTION_KEY` | `OPENRAG_ENCRYPTION_KEY2` | You do | Done when |
| --- | --- | --- | --- | --- |
| 1. Prepare | old | unset | Back up; create the new key; note both `kid`s | New key stored in your secrets manager |
| 2. Upgrade | old | unset | Deploy a release with two-key support, keys unchanged | Backend healthy; status exits `0` |
| 3. Add the new key | **new** | **old** | Change both variables, **restart** | Log shows `Two-key mode` with the new key's `kid` as `primary_kid` |
| 4. Wait for re-encryption | new | old | Nothing: it runs automatically | Log shows `Key rotation complete`; status exits `0` |
| 5. Remove the old key | new | **unset** | Remove `OPENRAG_ENCRYPTION_KEY2`, **restart** | No decrypt errors; status exits `0` |
| 6. Confirm and clean up | new | unset | Check that the old key alone reads nothing; record the rotation | Status with only the old key exits `1` |

"Status" is the read-only check described in [Run the status check](#run-the-status-check). It's the gate before step 5.

## Step by step

The commands use Docker Compose. For Kubernetes, see [Kubernetes equivalents](#kubernetes-equivalents).

### 1. Prepare

- Take your normal data backup. Backups taken now stay encrypted with the old key, so keep the old key until they expire.
- Create the new key and look up both `kid`s. A `kid` is a short, non-secret id derived from a key. The backend logs it, so you can tell which key is in which slot without printing a key.

```bash
umask 077
mkdir -p "$KEYS"                                   # a private folder, e.g. ~/openrag-keys
openssl rand -base64 32 | tr -d '\n' > "$KEYS/new.key"

# kid = first 16 hex characters of HMAC-SHA256(key, "openrag-kid-v1")
kid() { python3 -c 'import hashlib,hmac,sys; k=open(sys.argv[1]).read().strip().encode(); print(hmac.new(k, b"openrag-kid-v1", hashlib.sha256).hexdigest()[:16])' "$1"; }
kid "$KEYS/new.key"                                # new key's kid
# Copy the current key from your secrets manager into "$KEYS/old.key" the same way, then:
kid "$KEYS/old.key"                                # old key's kid
```

- Store `new.key` in your secrets manager.

Always create keys with `openssl rand -base64 32` (or the OpenRAG TUI). Never use a hand-picked or short key: the `kid` is a fast HMAC, so a guessable key could be brute-forced from a `kid`. A random 32-byte key can't be.

### 2. Upgrade with the current key

Deploy a backend release that includes two-key support. Keep `OPENRAG_ENCRYPTION_KEY` as it is and leave `OPENRAG_ENCRYPTION_KEY2` unset. Nothing changes for users. Data written before this release has no `kid` and still decrypts.

Let it run through your normal soak period. If you roll the image back after step 3, the older image can use only one key.

**Check:** run the status check. It must exit `0`.

### 3. Add the new key (restart)

Edit the backend `.env` next to `docker-compose.yml`. Paste the values from your secrets manager; never type keys on the command line.

```bash
OPENRAG_ENCRYPTION_KEY=<new key>
OPENRAG_ENCRYPTION_KEY2=<old key>
```

Restart and check the slots:

```bash
docker compose up -d openrag-backend
docker compose logs openrag-backend | grep -A2 'Two-key mode'
```

**Check:**
- `primary_kid` is the new key's `kid` and `secondary_kid` is the old key's `kid`. If they're the other way around, you swapped the keys: fix `.env` and restart.
- There are no `Failed to decrypt` errors. Sign in, open a chat that uses a stored provider key, and sync a connector.

### 4. Wait for re-encryption (automatic, no restart)

The restart in step 3 starts a background job. The backend keeps serving while it re-encrypts every stored secret with the new key. The job runs once, then stops. It doesn't keep checking afterwards, and it doesn't need to: every new write already uses the new key.

```bash
docker compose logs -f openrag-backend | grep -m1 -E 'Key rotation (complete|stalled|failed)'
```

- `Key rotation complete`: continue with the status check below.
- `Key rotation stalled` or `Key rotation failed`: restart the backend with the same two keys to run the job again. If it stalls again, read the `undecryptable` count in the status check.

**Check (the gate before step 5):** run the status check. It must exit `0`:

```text
store                          primary       secondary  legacy_raw_key   undecryptable
config.yaml                          1               0               0               0
connections.json                     4               0               0               0
oauth token caches                   2               0               0               0
user_preferences                    12               0               0               0
users                               40               0               0               0
workspace_config                     3               0               0               0
```

`secondary` must be `0`: nothing still needs the old key. If `undecryptable` isn't `0`, those values decrypt with neither key. They were most likely broken before the rotation. Fix or delete them on purpose before you continue.

### 5. Remove the old key (restart)

Delete the `OPENRAG_ENCRYPTION_KEY2` line from `.env`, then restart:

```bash
docker compose up -d openrag-backend
```

**Check:** no `Failed to decrypt` errors in the logs, the status check exits `0`, and the smoke test from step 3 still passes.

### 6. Confirm and clean up

Prove that nothing depends on the old key: run the status check with the old key alone. It must exit `1`. The key travels on stdin, never in a command argument.

```bash
docker compose exec -T openrag-backend sh -c \
  'IFS= read -r OPENRAG_ENCRYPTION_KEY || true; export OPENRAG_ENCRYPTION_KEY OPENRAG_ENCRYPTION_KEY2=;
   PYTHONPATH=/app/src exec /app/.venv/bin/python -m utils.key_rotation status --require-primary' \
  < "$KEYS/old.key"; echo "exit=$? (expect 1)"
```

Then:
- Record the date, the operator, and both `kid`s in your change record.
- Delete the local key files once both keys are in your secrets manager.
- Keep the old key in your secrets manager until backups taken before step 3 expire, then destroy it.

The rotation is complete.

## Rollback

| When | Do this |
| --- | --- |
| After step 3 or during step 4 | Swap the keys (`OPENRAG_ENCRYPTION_KEY` = old, `OPENRAG_ENCRYPTION_KEY2` = new) and restart. The job moves everything back to the old key. Don't just remove the new key: values written since step 3 use it. |
| After step 5 | Set `OPENRAG_ENCRYPTION_KEY2` back to the old key and restart. Nothing is lost, because every value is on the new key. |

## Run the status check

A read-only check. It decrypts every stored value and counts which key each one needs. It never prints a value. On a large tenant it can take minutes.

```bash
docker compose exec -e PYTHONPATH=/app/src openrag-backend \
  /app/.venv/bin/python -m utils.key_rotation status --require-primary; echo "exit=$?"
```

| Exit code | Meaning |
| --- | --- |
| `0` | Every stored secret decrypts with `OPENRAG_ENCRYPTION_KEY`. |
| `1` | Some values need `OPENRAG_ENCRYPTION_KEY2` or decrypt with neither key. `NOT READY` is printed to stderr. |
| `2` | The check could not finish: `OPENRAG_ENCRYPTION_KEY` is not set, a required table is missing (wrong `DATABASE_URL` or an unmigrated database), or another error occurred. Only the error type or a message written by the check is printed. |

Add `--json` for machine-readable counts.

## Kubernetes equivalents

For Kubernetes manifests you manage. The backend Deployment must use `strategy: Recreate`.

| Step | Command |
| --- | --- |
| Change keys (steps 3 and 5) | Update the Secret that feeds the backend's environment or its `.env`, then `kubectl -n $NS rollout restart deploy/$DEP && kubectl -n $NS rollout status deploy/$DEP` |
| Check slots (step 3) | `kubectl -n $NS logs deploy/$DEP -c backend \| grep -A2 'Two-key mode'` |
| Wait for the job (step 4) | `kubectl -n $NS logs -f deploy/$DEP -c backend \| grep -m1 -E 'Key rotation (complete\|stalled\|failed)'` |
| Status check | `kubectl -n $NS exec deploy/$DEP -c backend -- env PYTHONPATH=/app/src /app/.venv/bin/python -m utils.key_rotation status --require-primary` |
| Old key alone (step 6) | `kubectl -n $NS exec -i deploy/$DEP -c backend -- sh -c '<same sh -c script as in step 6>' < "$KEYS/old.key"` |

## How it works

### Key id (`kid`)

Every value the backend encrypts records a `kid`: the first 16 hex characters of HMAC-SHA256(key, `openrag-kid-v1`). The backend tries the key named by the `kid` first. Values written before two-key support have no `kid`; they are tried with `OPENRAG_ENCRYPTION_KEY` first, then `OPENRAG_ENCRYPTION_KEY2`. Older images ignore the field.

### The background re-encryption job

It starts when the backend starts with `OPENRAG_ENCRYPTION_KEY2` set, after the database migrations. Startup doesn't wait for it.

1. It walks every place the backend stores encrypted values:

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

2. Values that already carry the new key's `kid` are skipped. Every other value is decrypted and re-encrypted with `OPENRAG_ENCRYPTION_KEY`. That includes values in the old pre-PBKDF2 raw-key format.
3. Database rows are processed in batches of 200. An update applies only if the row still holds exactly what the job read, so a concurrent user write always wins and the job retries that row on its next pass. Files are replaced atomically, keeping owner, group and mode, and only if unchanged since the job read them.
4. The job repeats passes until one finds nothing left on the old key, up to five passes. It never deletes a value, never changes plaintext values, and never stops the backend.

### Log lines

| Log line | Meaning |
| --- | --- |
| `Two-key mode: OPENRAG_ENCRYPTION_KEY2 is decrypt-only` | Startup with both keys. Shows `primary_kid` and `secondary_kid`. |
| `Key rotation started` | The job is running. |
| `Key rotation pass` | One per store per pass, with counts: `primary`, `secondary`, `legacy_raw_key`, `undecryptable`, `rewritten`, `conflicts`. |
| `Key rotation complete: ... OPENRAG_ENCRYPTION_KEY2 can be removed` | Every stored secret decrypts with the new key. |
| `Key rotation stalled: stored values decrypt with neither key` | Some values can't be read with either key; they are kept unchanged. |
| `Key rotation stalled: values still need OPENRAG_ENCRYPTION_KEY2` | Five passes didn't finish, usually because of constant concurrent writes. Restart to run again. |
| `Key rotation failed` | Unexpected error, reported by type only. The backend keeps serving. Restart to retry. |

### Misconfigurations the backend catches

| Configuration | Result |
| --- | --- |
| `OPENRAG_ENCRYPTION_KEY2` set, `OPENRAG_ENCRYPTION_KEY` unset | The backend refuses to start. |
| `OPENRAG_ENCRYPTION_KEY2` equals `OPENRAG_ENCRYPTION_KEY` | Warning. `OPENRAG_ENCRYPTION_KEY2` is ignored and no job starts. |
| A value encrypted with neither key | Counted as `undecryptable` and kept unchanged. The request that reads it fails, as it does today. |

The OpenRAG TUI keeps `.env` lines it doesn't manage, so saving settings in the TUI doesn't remove `OPENRAG_ENCRYPTION_KEY2`.

## Emergency rotation (suspected key compromise)

Follow the same steps without the soak period in step 2. Do step 5 as soon as the status check passes, then revoke the old key everywhere it was stored. The old key stays loaded in the backend until step 5. If the old key must never be loaded into the running backend again, use the offline procedure.

## When to use the offline procedure instead

Use [the offline procedure](../legacy/offline-key-rotation/full-restore-runbook.md) (reference: [offline-rotation-reference.md](../legacy/offline-key-rotation/offline-rotation-reference.md)) when:

- the deployment uses the OpenRAG Helm chart or Operator
- the backend can't start, so no background job can run
- token caches live outside the data directory and no connection references them
- the old key must never be loaded into the running backend
