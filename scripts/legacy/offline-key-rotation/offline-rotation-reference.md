# Offline `OPENRAG_ENCRYPTION_KEY` rotation reference (legacy)

> **Legacy offline procedure.** For routine rotation, use the online two-key runbook, [`scripts/runbooks/openrag-two-key-rotation.md`](../../runbooks/openrag-two-key-rotation.md). Use this reference only in the cases that runbook lists under **When to use the offline procedure instead**. For a Kubernetes SQLite deployment, the step-by-step version is [full-restore-runbook.md](full-restore-runbook.md).

Rotate `OPENRAG_ENCRYPTION_KEY` offline. Changing the environment variable alone does not re-encrypt persisted data. The rotation command only operates on an isolated restored copy; it does not start OpenRAG, change deployment secrets, or perform the cutover.

The command rotates encrypted user and preference fields, workspace settings (including model and connector OAuth credentials), legacy provider settings in `config.yaml`, connector credentials in `connections.json`, and OAuth token caches. It handles legacy raw-key envelopes and snapshot-source credentials if the snapshot-source table is present. It leaves legacy plaintext values, row timestamps, lookup hashes, stored paths, and tenant bindings unchanged. Modified YAML and JSON files can be reformatted.

> **Caution:** The Kubernetes Operator rejects in-place changes to the encryption key, including switching the existing `OpenRAG` resource to a Secret with a different value. For Operator-managed deployments, plan a separate instance with new immutable key material and the verified restored data. Do not patch or remove protected Secrets to bypass reconciliation. Langflow's Fernet key (`LANGFLOW_SECRET_KEY`) and its data are a separate migration; keep that key unchanged during this procedure.

## Rehearse backup and restore

1. Identify the OpenRAG SQL database, `OPENRAG_DATA_PATH`, `OPENRAG_CONFIG_PATH`, and all custom OAuth cache locations. Record `OPENRAG_TENANT_ID` and the path prefix saved in connector token references. Back up any other deployment state needed for recovery, including OpenSearch and Langflow, separately from this key migration.
2. Keep a consistent backup of the database, data and config files, and the matching old key. Store the key separately under access control. For SQLite use the SQLite backup API (for example, the `sqlite3` shell's `.backup`) or a checkpointed, closed database file; do not copy a live database file by itself. The restored SQLite file must have no `-wal`, `-shm`, or `-journal` sidecars. For PostgreSQL take a logical dump (`pg_dump`) or consistent database snapshot and restore it to a dedicated instance reachable only via loopback from the rotation runner. Do not use a production connection or tunnel from this runner.
3. Restore into private directories with independent files, not symlinks, hardlinks, or production mounts. Rehearse the commands below and the reverse cutover using this copy. Confirm the version and schema match the deployment, and account for ciphertext counts and missing OAuth caches against the backup inventory. Do not start an application against the copy until rotation and verification are complete.

## Stop writes and restore a final copy

Block traffic and stop backend and background writers, including ingestion and connector sync jobs. Keep writes blocked for the rest of the procedure. Take a fresh, consistent backup after the write freeze; preserve it and the old key for rollback. Restore a new isolated copy from that backup. Do not promote the rehearsal copy: it can be stale.

If `openrag.db` and `connections.json` are the only files that need rotation, the [explicit-file workflow](README.md) takes their individual paths. It writes `.backup` and `.migrated` copies beside the input files. Only its separate, interactive cutover replaces the originals. Rehearse on an isolated restore. Do not cut over files on an existing Operator-managed instance whose key cannot be changed.

Do **not** use that explicit-file workflow when the data directory contains OAuth caches, `config.yaml`, or legacy state files. In particular, a deployment with Google Drive, OneDrive, or SharePoint OAuth configured needs the direct Python CLI below, even if the only database is SQLite and there is only one connector. The wrapper deliberately exits with `OAuth caches or legacy state files found; use the full restore migration` before it changes anything. Do not delete the cache files to bypass that check.

Prepare the migration tools on the migration host using Python 3.13. From the copied `scripts/legacy/offline-key-rotation/` folder:

```bash
python3.13 -m venv .venv &&
  .venv/bin/python -m pip install -r requirements.txt
```

## Run the Python CLI directly for other layouts

For PostgreSQL, a non-default SQLite path, or custom OAuth cache mappings, use the Python CLI instead of the Bash wrapper. Put the exact old key and the replacement key (Base64 for 32 bytes) in separate protected one-line files. Never put key values in command arguments, shell history, or logs.

From the copied `scripts/legacy/offline-key-rotation/` folder, use the same Python environment setup shown above. Run the following in Bash. The `--source-data-dir` path is only used to map stored references; the command does not read from it. Use `data` if the original deployment used the default relative data directory.

```bash
set -euo pipefail

# Change these paths to your own isolated restore and protected key files.
old_key_file=/secure/rotation/keys/old
new_key_file=/secure/rotation/keys/new
restore_data_dir=/secure/rotation/restore/data
restore_config_dir=/secure/rotation/restore/config
source_data_dir=/original/openrag/data
tenant_id=openrag

# Add every nonstandard cache or externally stored token reference here, then
# pass the same array to check, apply-to-copy, and verify. Leave it empty when
# all referenced caches are in the restored data directory.
cache_args=(
  # --token-cache "relative/unreferenced-cache.json"
  # --map-token-cache "/stored/outside/data/cache.json" "staged/cache.json"
)

.venv/bin/python rotate_encryption_key.py check \
  --data-dir "$restore_data_dir" \
  --config-dir "$restore_config_dir" \
  --sqlite "$restore_data_dir/openrag.db" \
  --source-data-dir "$source_data_dir" \
  --tenant-id "$tenant_id" \
  --old-key-file "$old_key_file" \
  --new-key-file "$new_key_file" \
  "${cache_args[@]}"
```

Review the preflight counts against the backup inventory before applying. Stop if a count is unexpected, an expected cache is missing, or no ciphertext was found when you expected encrypted data.

For apply, supply the absolute original data and config directory paths separately from the stored token-path prefix. Neither restore directory may overlap either original directory. These paths are used for comparison, not for reading source data. For PostgreSQL, the directory checks do not identify the database server; use only the isolated restore URL.

```bash
.venv/bin/python rotate_encryption_key.py apply-to-copy \
  --data-dir "$restore_data_dir" \
  --config-dir "$restore_config_dir" \
  --sqlite "$restore_data_dir/openrag.db" \
  --source-data-dir "$source_data_dir" \
  --tenant-id "$tenant_id" \
  --original-data-dir /original/openrag/data \
  --original-config-dir /original/openrag/config \
  --old-key-file "$old_key_file" \
  --new-key-file "$new_key_file" \
  "${cache_args[@]}"

env -u OPENRAG_ENCRYPTION_KEY .venv/bin/python rotate_encryption_key.py verify \
  --data-dir "$restore_data_dir" \
  --config-dir "$restore_config_dir" \
  --sqlite "$restore_data_dir/openrag.db" \
  --source-data-dir "$source_data_dir" \
  --tenant-id "$tenant_id" \
  --new-key-file "$new_key_file" \
  "${cache_args[@]}"
```

For PostgreSQL, replace the `--sqlite` line in each command with `--postgres-url-file /secure/rotation/restore-postgres-url`. Put a one-line `postgresql://USER:PASSWORD@127.0.0.1:PORT/DATABASE` URL for the isolated restore in that protected file. Specify the loopback address, port, user, and database explicitly, percent-encode reserved characters in credentials, and omit query options.

The tool follows every `config.token_file` reference in `connections.json`, so multiple Google Drive, OneDrive, and SharePoint connections—including connections owned by different users—are covered when their files are present in the restored data tree. It also discovers standard cache names in the top level of that directory. For other unreferenced caches, nested caches, or caches with nonstandard names, add `--token-cache PATH` to `cache_args`; `PATH` is relative to the restored data directory. For references that were stored outside the original data tree, stage each cache under the restored data directory and add `--map-token-cache STORED_PATH COPY_PATH` to `cache_args`, with the exact stored reference and the copy-relative path. Pass the identical `cache_args` to all three commands. The connection records keep their stored token paths, so preserve those paths when deploying the rotated files. Include every cache in the backup inventory before proceeding.

Rotation preserves the owner, group, and mode of rewritten files on the working copy. If it cannot preserve ownership, it aborts before replacing files or updating rows. Before promotion, confirm the backend runtime identity can read the restored files: the backup or restore itself may have changed ownership.

`check` and `verify` are read-only. `check` authenticates stored ciphertext with the old key; `verify` authenticates it using only the new key. Compare the per-store counts from all three commands, investigate any unexpected missing caches, and stop on any error. If no ciphertext is found, the command cannot confirm the key: reconcile that result with your inventory. A decryption or tenant failure stops rotation before data changes. An I/O failure or interruption during apply can leave a mixed copy because SQL and file replacements cannot commit together. Discard that copy and start again from the untouched backup; do not retry on the same copy.

## Cut over, smoke test, and roll back

1. With the backend and writers stopped, switch the SQL database and the data and config directories (including custom OAuth caches) to the verified copies. Store the replacement key in IBM Cloud Secrets Manager and keep the old key recoverable for rollback. Set `OPENRAG_ENCRYPTION_KEY` in the backend's startup environment to that same replacement value. Update the protected `.env` for a file-managed deployment, or configure the deployment to load the replacement value if it is secret-managed. Before patching an existing Kubernetes Secret, take a protected backup, run the shell with `set -euo pipefail`, and verify that exactly one `OPENRAG_ENCRYPTION_KEY` entry is replaced; restart the workload in the intended namespace only after the Secret update succeeds. For Operator-managed deployments, configure the replacement key on the new instance, not the existing one. Keep `OPENRAG_TENANT_ID` unchanged. Never start the old data with the new key or the rotated data with the old key.
2. Start the backend with general traffic and background jobs still blocked. Confirm it is healthy and that logs contain no decryption errors. With controlled traffic, sign in and check an existing profile and preferences, use a model configured with a stored provider key, and exercise an existing connector and its OAuth token refresh (where applicable). Smoke tests can write to the new copy. Reopen writes only after they pass.
3. If validation fails, stop the new instance and restore the original database, files and **matching old key** as a unit, then smoke test the original before reopening traffic. If you roll back after reopening writes, writes accepted by the new deployment after cutover can be lost; take a backup of the rotated state with its matching key and plan reconciliation before restoring the old state. Keep the old backup/key pair until the rollback window closes under your retention policy.
