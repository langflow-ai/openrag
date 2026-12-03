# OpenRAG runbooks

Operational procedures for SREs running OpenRAG.

| Task | Runbook |
| --- | --- |
| Overview: rotate both encryption keys of a tenant | [key-rotation-guide.md](key-rotation-guide.md) |
| Rotate `OPENRAG_ENCRYPTION_KEY` online (default) | [openrag-two-key-rotation.md](openrag-two-key-rotation.md) ([full rotation, step by step](openrag-two-key-rotation.md#full-rotation-the-short-version)) |
| Rotate `OPENRAG_ENCRYPTION_KEY` offline (fallback) | [../legacy/offline-key-rotation/full-restore-runbook.md](../legacy/offline-key-rotation/full-restore-runbook.md) |
| Rotate the Langflow Fernet key (`LANGFLOW_SECRET_KEY`) | [../migration/langflow/langflow-key-rotation-secure.md](../migration/langflow/langflow-key-rotation-secure.md) |

`scripts/legacy/offline-key-rotation/` holds the offline tooling (`rotate_encryption_key.py`, `rotate-key.sh`, and its references). Use it only when the two-key runbook says to.

## Create a new `OPENRAG_ENCRYPTION_KEY` and its `kid`

The key is 32 random bytes, Base64-encoded, the same format as always. Write it to a private file instead of the screen, then print its `kid`, the non-secret id that the backend logs as `primary_kid` / `secondary_kid`. You never set the `kid` anywhere; the backend computes it.

```bash
umask 077
mkdir -p "$KEYS"                                   # a private folder, e.g. ~/openrag-keys
openssl rand -base64 32 | tr -d '\n' > "$KEYS/new.key"

# kid = first 16 hex characters of HMAC-SHA256(key, "openrag-kid-v1")
kid() { python3 -c 'import hashlib,hmac,sys; k=open(sys.argv[1]).read().strip().encode(); print(hmac.new(k, b"openrag-kid-v1", hashlib.sha256).hexdigest()[:16])' "$1"; }
kid "$KEYS/new.key"
```

Store the key in your secrets manager, then follow [the two-key runbook](openrag-two-key-rotation.md#full-rotation-the-short-version): the new key goes in `OPENRAG_ENCRYPTION_KEY`, the current key in `OPENRAG_ENCRYPTION_KEY2`, and every key change needs a restart. Delete the local key files once both keys are in your secrets manager.
