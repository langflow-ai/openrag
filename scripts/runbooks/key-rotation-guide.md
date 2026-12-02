# Key rotation guide (OpenRAG tenant on Kubernetes)

This guide is the starting point for an SRE rotating the two independent encryption keys of one OpenRAG tenant. It is an overview only: run the detailed commands from the linked runbooks.

| Key | Protects | Stored in | Runbook |
| --- | --- | --- | --- |
| Langflow Fernet key (`LANGFLOW_SECRET_KEY`) | Langflow `Credential` global variables (`langflow.db`) | K8s secret `openrag-lf-env`, IBM Secrets Manager `<tenant-namespace>-langflow-fernet-key` | [scripts/migration/langflow/langflow-key-rotation-secure.md](../migration/langflow/langflow-key-rotation-secure.md) |
| OpenRAG backend key (`OPENRAG_ENCRYPTION_KEY`, plus `OPENRAG_ENCRYPTION_KEY2` while rotating) | Backend database fields, `connections.json`, OAuth token caches, `config.yaml` provider keys | `.env` entry of the backend key secret, or the Operator's key Secret | [scripts/runbooks/openrag-two-key-rotation.md](openrag-two-key-rotation.md) (online, when you control the backend environment)<br>[scripts/legacy/offline-key-rotation/full-restore-runbook.md](../legacy/offline-key-rotation/full-restore-runbook.md) (offline: OpenRAG Helm chart or Operator) |

The two keys are unrelated. Rotate them one at a time, each in its own change window, and smoke test after each.

## Before you start

- Confirm `kubectl` access to the tenant namespace.
- Take a snapshot of the data volumes (backend PVC and Langflow data) and a copy of the current keys. Keep them until the rollback window closes.
- Never put a key in a command argument, shell history, ticket, or log. Use hidden prompts, pipes, files with mode 600, or stdin.

## A. Rotate the Langflow Fernet key

Follow [scripts/migration/langflow/langflow-key-rotation-secure.md](../migration/langflow/langflow-key-rotation-secure.md) in order. It never prints the keys. It passes them through files with mode 600, pipes, and fingerprints:

1. Back up the old key in IBM Secrets Manager (step 1).
2. Extract the old key on the Langflow pod into a private file, and compare fingerprints with the Secrets Manager copy (step 2).
3. Generate the new Fernet key on the pod and store it in your secrets manager (step 3).
4. Copy `langflow/migrate_secret_key.py` onto the Langflow pod (step 4).
5. Run it with `--dry-run` (step 5), then for real (step 6). This re-encrypts the credentials in `langflow.db`.
6. Patch `LANGFLOW_SECRET_KEY` in the `openrag-lf-env` secret and check the fingerprints (step 7).
7. Delete the key files on the pod (step 8), then restart the Langflow deployment (step 9).
8. Verify: open a flow that uses a `Credential` variable and run it. Confirm IBM Secrets Manager holds the new key (step 10).

**Rollback:** see the Rollback section of [scripts/migration/langflow/langflow-key-rotation-secure.md](../migration/langflow/langflow-key-rotation-secure.md). Restore the Langflow data volume snapshot, put the old key back in `openrag-lf-env`, and restart.

## B. Rotate the OpenRAG backend encryption key

Pick the procedure by how the backend is deployed:

- **OpenRAG Helm chart or Operator:** use the [offline full-restore runbook](../legacy/offline-key-rotation/full-restore-runbook.md). The chart doesn't render `OPENRAG_ENCRYPTION_KEY2`, and the Operator rejects any change to the encryption key, so online rotation isn't available there.
- **Backend environment you control** (your own manifests or `.env`): follow [scripts/runbooks/openrag-two-key-rotation.md](openrag-two-key-rotation.md). The backend keeps serving throughout:

1. **Prepare and upgrade (steps 1–2).** Back up, create the new key with `openssl rand -base64 32`, then deploy the two-key release with the current key unchanged, and soak.
2. **Add the new key (step 3, restart).** Set `OPENRAG_ENCRYPTION_KEY` to the new key and `OPENRAG_ENCRYPTION_KEY2` to the current key, then restart. The backend reads both keys and writes with the new one.
3. **Wait (step 4, automatic).** The backend re-encrypts every stored secret in the background and logs `Key rotation complete`. Run `utils.key_rotation status --require-primary`; it must exit `0`.
4. **Remove the old key (step 5, restart).** Remove `OPENRAG_ENCRYPTION_KEY2`, restart, and smoke test: no decrypt errors, a chat that uses a stored provider key, and a connector sync.
5. **Confirm (step 6).** The status check with only the old key exits `1`. Record both `kid`s.

Every key change needs a restart; the backend reads the keys only at startup.

**Rollback (steps 3–4):** swap the two keys and restart. The background job moves everything back to the old key.

The offline runbook needs about 15 minutes of backend downtime and covers SQLite deployments only.

## After both rotations

- Confirm both new keys are in the secrets manager and match what the pods use. The backend logs the `kid` of each OpenRAG key at startup.
- Keep the old OpenRAG key until backups taken before the rotation expire.
- Record the rotation date, operator, and the keys' secrets-manager versions in your change record. Schedule the next rotation.
