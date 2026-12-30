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
| Documents | `POST /v1/documents/ingest` | Upload a file (multipart `file`). Returns `202` and a `task_id`. If a file with the same name is already indexed, it is replaced by default, and the old copy is not restored if ingestion fails; send `replace_duplicates=false` to keep it | `documents.ingest()` |
| Documents | `DELETE /v1/documents` | Delete by `filename`, or by `filter_id`. Send exactly one of the two. With `filter_id`, the server deletes every filename in the filter's `data_sources` and ignores its `owners`, `document_types` and date bounds (`created_after`, `created_before`). A filter without concrete `data_sources`, or whose `data_sources` list contains `"*"` (even alongside filenames), returns `400` and deletes nothing. Deletion by filter is not atomic: if it fails part-way, files already deleted stay deleted, so check the response before retrying | `documents.delete()` |
| Documents | `GET /v1/files/get_all` | List ingested files (up to 500) | `documents.get_all_files()` |
| Documents | `GET /v2/files` | List ingested files with cursor pagination (`page_size`, `after_key`), filtering and sorting | `documents.list_files()` |
| Documents | `GET /v2/files/search` | Search ingested files by file name | not in SDK |
| Documents | `POST /v1/files/find` | Find files whose name matches a glob (`pattern`, `limit`, `cursor`, `filters`, `filter_id`) | not in SDK |
| Documents | `POST /v1/files/grep` | Find every line that contains exact text or matches a regular expression. See [Find, grep and read](#find-grep-and-read) | not in SDK |
| Documents | `POST /v1/files/read` | Read a range of lines from one file (`filename` and/or `document_id`, `start_line`, `end_line`) | not in SDK |
| Tasks | `GET /v1/tasks/{task_id}` | Ingestion task status | `documents.get_task_status()`, `documents.wait_for_task()` |
| Tasks | `GET /v1/tasks/{task_id}/enhanced` | Task status with per-file detail and errors | not in SDK |
| Tasks | `GET /v1/tasks/enhanced` | All your tasks with per-file detail. Files that ingested normally are left out of each task's `files`; use `/v1/tasks/{task_id}/enhanced` for the full list | not in SDK |
| Knowledge filters | `POST /v1/knowledge-filters` | Create a filter | `knowledge_filters.create()` |
| Knowledge filters | `POST /v1/knowledge-filters/search` | Search or list filters | `knowledge_filters.search()` |
| Knowledge filters | `GET` / `PUT` / `DELETE /v1/knowledge-filters/{filter_id}` | Get, update or delete a filter | `knowledge_filters.get()`, `.update()`, `.delete()` |
| Settings | `GET` / `POST /v1/settings` | Read or update LLM, embedding, chunking and prompt settings | `settings.get()`, `settings.update()` |
| Models | `GET /v1/models/{provider}` | Models for a provider (`400` until that provider is configured) | `models.list()` |
| Models | `GET /v1/model-catalog`, `GET /v1/model-providers` | Model catalog and configured providers | not in SDK |
| Status | `GET /v1/status`, `GET /v1/status/{component}/logs` | Service health and component logs (may be disabled in some deployments) | not in SDK |

## Find, grep and read

These read-only routes complement search when exact wording and its surroundings matter. They return only
documents the caller can already search.

```text
POST /v1/files/find   {"pattern": "regulations/**/*retention*"}
POST /v1/files/grep   {"pattern": "retention period", "path": "regulations/", "context": 2}
POST /v1/files/read   {"filename": "regulations/records.md", "start_line": 120, "end_line": 190}
```

- **They read the indexed text, not the original file.** OpenRAG does not keep uploaded originals. A file's text is
  rebuilt from its chunks, so layout can differ from the original, and a phrase that was split between two chunks
  can be missed. Line numbers agree between `grep` and `read` until the file is ingested again. Responses say so
  with `"content_source": "indexed_text"`.
- **Globs match the file name.** `*` and `?` stay within one folder, `**` crosses folders, a trailing `/` means
  everything below that folder, and a pattern without `/` matches in any folder. Case is ignored.
- **`grep` matches one line at a time** and is case-sensitive unless `ignore_case` is `true`. Set `regex` to `true`
  for a regular expression. Lines over 500 characters are shortened around the match.
- **Every request is bounded.** `grep` scans up to `max_files` files (default 50, at most 200) and returns up to
  `max_matches` matches (default 100, at most 500). If `next_cursor` is not null, the result is incomplete: send the
  same request with it as `cursor` to continue. Files too large to scan are listed in `skipped_files`.
- **`read` returns at most 1,000 lines.** Continue from `next_start_line` when it is not null.

## Status codes

| Code | Meaning |
|---|---|
| `200` / `201` | Success (`201` when a knowledge filter is created) |
| `202` | Ingestion task started; poll `/v1/tasks/{task_id}` |
| `400` | Invalid request, or the model provider is not configured |
| `401` | Missing or invalid credentials |
| `403` | Signed in, but your role does not allow this action |
| `404` | Chat, task, filter or document not found |
| `409` | `/v1/files/read` only: several files match. The response lists them in `candidates` |
| `413` | `/v1/files/read` only: the file is too large to read by line |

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
