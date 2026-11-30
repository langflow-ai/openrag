# OpenRAG runbooks

Operational procedures for SREs running OpenRAG.

| Task | Runbook |
| --- | --- |
| Overview: rotate both encryption keys of a tenant | [key-rotation-guide.md](key-rotation-guide.md) |
| Rotate `OPENRAG_ENCRYPTION_KEY` online (default) | [openrag-two-key-rotation.md](openrag-two-key-rotation.md) |
| Rotate `OPENRAG_ENCRYPTION_KEY` offline (fallback) | [../legacy/offline-key-rotation/full-restore-runbook.md](../legacy/offline-key-rotation/full-restore-runbook.md) |
| Rotate the Langflow Fernet key (`LANGFLOW_SECRET_KEY`) | [../migration/langflow/langflow-key-rotation-secure.md](../migration/langflow/langflow-key-rotation-secure.md) |

`scripts/legacy/offline-key-rotation/` holds the offline tooling (`rotate_encryption_key.py`, `rotate-key.sh`, and its references). Use it only when the two-key runbook says to.
