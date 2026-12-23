# OpenRAG API

The supported OpenRAG API is the **`/v1` REST API** at `<OPENRAG_URL>/api/v1/...`, plus the two
`/v2/files` routes listed below. Every route in this page is relative to `<OPENRAG_URL>/api`, so
`GET /v2/files` means `<OPENRAG_URL>/api/v2/files`.
The [Python SDK](python/README.md), the [TypeScript SDK](typescript/README.md) and the [MCP server](mcp/README.md)
call these same routes with the same credentials.

Other paths under `/api` are internal to the OpenRAG web UI. They are not versioned and may change
or be removed without notice. Do not build integrations on them, even if a request happens to succeed.

The OpenAI-compatible routes `GET /v1/models`, `POST /v1/chat/completions` and `POST /v1/embeddings` are used
internally by OpenRAG's Langflow flows. They are not part of this reference and are not supported for direct integration.

## Authentication

Send your OpenRAG API key (`orag_...`) in the `X-API-Key` header on every request.
The SDKs and MCP use the same key.

Do not use a JWT or the web UI's session token. They are not supported credentials for the API, the SDKs or MCP.

Some deployments put OpenRAG behind a gateway that needs different headers. Follow your deployment's documentation;
in the Python SDK, pass those headers with `extra_headers`.

## Routes

| Area | Method and route | What it does | Python SDK |
|---|---|---|---|
| Chat | `POST /v1/chat` | Send a message and get a RAG answer with sources. Set `stream: true` for server-sent events; pass `chat_id` to continue a conversation | `chat.create()`, `chat.stream()` |
| Chat | `GET /v1/chat` | List conversations | `chat.list()` |
| Chat | `GET /v1/chat/{chat_id}` | Get one conversation with its messages | `chat.get()` |
| Chat | `DELETE /v1/chat/{chat_id}` | Delete a conversation | `chat.delete()` |
| Search | `POST /v1/search` | Search the knowledge base (`query`, `limit`, `score_threshold`, `filters`, `filter_id`, `search_mode`) | `search.query()` |
| Documents | `POST /v1/documents/ingest` | Upload a file (multipart `file`). Returns `202` and a `task_id`. If a file with the same name is already indexed, it is replaced by default, and the old copy is not restored if ingestion fails; send `replace_duplicates=false` to keep it. Repeat `filter_ids` to add the document to those knowledge filters when the task completes; this needs `OPENRAG_FILTER_COLLECTIONS_ENABLED=true` (otherwise `400`), an unknown filter returns `404`, a filter you can't edit returns `403`, and a filter with other conditions returns `400` with `scoped_by` | `documents.ingest()` |
| Documents | `DELETE /v1/documents` | Delete by `filename`, or by `filter_id`. Send exactly one of the two. With `filter_id`, the server deletes every filename in the filter's `data_sources` and ignores its `owners`, `document_types` and date bounds (`created_after`, `created_before`). A filter without concrete `data_sources`, or whose `data_sources` list contains `"*"` (even alongside filenames), returns `400` and deletes nothing. Deletion by filter is not atomic: if it fails part-way, files already deleted stay deleted, so check the response before retrying | `documents.delete()` |
| Documents | `GET /v1/files/get_all` | List ingested files (up to 500) | `documents.get_all_files()` |
| Documents | `GET /v2/files` | List ingested files with cursor pagination (`page_size`, `after_key`), filtering and sorting | `documents.list_files()` |
| Documents | `GET /v2/files/search` | Search ingested files by file name | not in SDK |
| Tasks | `GET /v1/tasks/{task_id}` | Ingestion task status | `documents.get_task_status()`, `documents.wait_for_task()` |
| Tasks | `GET /v1/tasks/{task_id}/enhanced` | Task status with per-file detail and errors | not in SDK |
| Tasks | `GET /v1/tasks/enhanced` | All your tasks with per-file detail. Files that ingested normally are left out of each task's `files`; use `/v1/tasks/{task_id}/enhanced` for the full list | not in SDK |
| Connectors | `GET /v1/connectors` | Connector types available to you, what each can sync (`capabilities.sync_scopes`), and your connections. Connection config and secrets are never returned | `connectors.list()` |
| Connectors | `POST /v1/connectors/{type}/sync` | Start a sync. Send at most one scope: `selected_files`, `bucket_filter` or `sync_all`; with none, the files already indexed from this connector are re-synced. Also takes `connection_id`, `max_files`, `replace_duplicates` and `filter_ids` (checked as on ingest). Returns `202` with `task_ids`, or `200` with `status: "no_files"`. With `filter_ids`, already-indexed documents you own join the filters right away; ones you don't own are counted in `filters_skipped`. A scope the type doesn't support, or an unknown field, is `400` | `connectors.sync()`, `connectors.wait()` |
| Connectors | `POST /v1/connectors/{type}/connections` | Create your connection for a type with `capabilities.connection_api` (plugin connectors such as SharePoint on-prem). Body: `name`, `config` (the type's `config_fields`, secrets included). Signs in before saving. Returns `201` with `connection_id`; `409` if you already have one | `connectors.create_connection()` |
| Connectors | `PATCH /v1/connectors/{type}/connections/{id}` | Update a connection. Omitted secret fields keep their stored value, except that changing the server URL needs the credentials again (`422` otherwise) | `connectors.update_connection()` |
| Connectors | `POST /v1/connectors/{type}/connections/test` | Validate the config and sign in without saving. With a `connection_id`, stored values fill omitted fields; a different server URL needs the credentials again (`422` otherwise). Returns `{"status": "ok"}`, or `400` with the reason | `connectors.test_connection()` |
| Knowledge filters | `POST /v1/knowledge-filters` | Create a filter | `knowledge_filters.create()` |
| Knowledge filters | `POST /v1/knowledge-filters/search` | Search or list filters | `knowledge_filters.search()` |
| Knowledge filters | `GET` / `PUT` / `DELETE /v1/knowledge-filters/{filter_id}` | Get, update or delete a filter | `knowledge_filters.get()`, `.update()`, `.delete()` |
| Settings | `GET` / `POST /v1/settings` | Read or update LLM, embedding, chunking and prompt settings | `settings.get()`, `settings.update()` |
| Models | `GET /v1/models/{provider}` | Models for a provider (`400` until that provider is configured) | `models.list()` |
| Models | `GET /v1/model-catalog`, `GET /v1/model-providers` | Model catalog and configured providers | not in SDK |
| Status | `GET /v1/status`, `GET /v1/status/{component}/logs` | Service health and component logs (may be disabled in some deployments) | not in SDK |

## Status codes

| Code | Meaning |
|---|---|
| `200` / `201` | Success (`201` when a knowledge filter is created) |
| `202` | Ingestion task started; poll `/v1/tasks/{task_id}` |
| `400` | Invalid request, or the model provider is not configured |
| `401` | Missing or invalid credentials |
| `403` | Signed in, but your role does not allow this action |
| `404` | Chat, task, filter or document not found |

## Try it with curl

```bash
export OPENRAG_URL="http://localhost:3000"
export OPENRAG_API_KEY="orag_..."
AUTH=(-H "X-API-Key: $OPENRAG_API_KEY")

# Search
curl -sS -X POST "$OPENRAG_URL/api/v1/search" "${AUTH[@]}" \
  -H "Content-Type: application/json" \
  -d '{"query": "What is our refund policy?", "limit": 5}'

# Chat (add "chat_id" to continue a conversation, "stream": true for server-sent events)
curl -sS -X POST "$OPENRAG_URL/api/v1/chat" "${AUTH[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message": "Summarize our refund policy"}'

# Ingest, then poll until status is "completed", "failed" or "cancelled".
# A "completed" task can still have failed files: check "failed_files" and the per-file "files".
curl -sS -X POST "$OPENRAG_URL/api/v1/documents/ingest" "${AUTH[@]}" -F "file=@./policy.pdf"
curl -sS "$OPENRAG_URL/api/v1/tasks/<task_id>" "${AUTH[@]}"

# Delete a document
curl -sS -X DELETE "$OPENRAG_URL/api/v1/documents" "${AUTH[@]}" \
  -H "Content-Type: application/json" -d '{"filename": "policy.pdf"}'
```

Chat answers usually take 15–30 seconds. Set your client timeout to at least 60 seconds.
