# OpenRAG Python SDK

Official Python SDK for the [OpenRAG](https://openr.ag) API.

## Installation

```bash
pip install openrag-sdk
```

## Quick Start

```python
import asyncio
from openrag_sdk import OpenRAGClient

async def main():
    # Client auto-discovers OPENRAG_API_KEY and OPENRAG_URL from environment
    async with OpenRAGClient() as client:
        # Simple chat
        response = await client.chat.create(message="What is RAG?")
        print(response.response)
        print(f"Chat ID: {response.chat_id}")

asyncio.run(main())
```

## Configuration

The SDK can be configured via environment variables or constructor arguments:

| Environment Variable | Constructor Argument | Description |
|---------------------|---------------------|-------------|
| `OPENRAG_API_KEY` | `api_key` | API key, sent as `X-API-Key`. Pass `api_key` or `extra_headers`: with neither, the constructor raises `AuthenticationError`, even if a gateway would add credentials. Requests get `401` if no credentials that OpenRAG accepts reach it |
| `OPENRAG_URL` | `base_url` | Base URL for the OpenRAG frontend (default: `http://localhost:3000`) |
| — | `extra_headers` | Headers sent on every request, for example when a gateway needs its own auth headers |
| — | `timeout` | Request timeout in seconds (default `30`; use at least `60` for chat). Ignored when you pass `http_client` |
| — | `http_client` | Your own `httpx.AsyncClient`, for a private CA bundle or proxies. Its own timeout applies, so set it to at least `60` seconds, for example `httpx.AsyncClient(timeout=120)` |

The SDK sends your API key as `X-API-Key`. Do not use a JWT or the web UI's session token as your OpenRAG credential; they are not supported. Headers that a gateway needs for its own authentication can go in `extra_headers`.

The SDK wraps the `/v1` REST API. See [OpenRAG API](https://github.com/langflow-ai/openrag/blob/main/sdks/API.md) for the supported routes, authentication and status codes.

```python
# Using environment variables
client = OpenRAGClient()

# Using explicit arguments
client = OpenRAGClient(
    api_key="orag_...",
    base_url="https://api.example.com",
    timeout=120,
)
```

Behind a gateway that needs its own headers, or a private CA:

```python
import httpx
from openrag_sdk import OpenRAGClient

async with httpx.AsyncClient(verify="/path/to/ca.pem", timeout=120) as http_client:
    async with OpenRAGClient(
        base_url="https://openrag.example.com",
        api_key="orag_...",  # or set OPENRAG_API_KEY; omit only if the gateway supplies OpenRAG credentials
        extra_headers={"<Header-Name>": "<value>"},
        http_client=http_client,
    ) as client:
        ...
```

The SDK does not close an `http_client` you pass in, so manage it with its own `async with` block.

## Chat

### Non-streaming

```python
response = await client.chat.create(message="What is RAG?")
print(response.response)
print(f"Chat ID: {response.chat_id}")

# Continue conversation
followup = await client.chat.create(
    message="Tell me more",
    chat_id=response.chat_id
)
```

### Streaming with `create(stream=True)`

Returns an async iterator directly:

```python
chat_id = None
async for event in await client.chat.create(message="Explain RAG", stream=True):
    if event.type == "content":
        print(event.delta, end="", flush=True)
    elif event.type == "sources":
        for source in event.sources:
            page_info = f" (page {source.page})" if source.page else ""
            print(f"\nSource: {source.filename}{page_info}")
    elif event.type == "done":
        chat_id = event.chat_id
```

### Streaming with `stream()` Context Manager

Provides additional helpers for convenience:

```python
# Full event iteration
async with client.chat.stream(message="Explain RAG") as stream:
    async for event in stream:
        if event.type == "content":
            print(event.delta, end="", flush=True)

    # Access aggregated data after iteration
    print(f"\nChat ID: {stream.chat_id}")
    print(f"Full text: {stream.text}")
    print(f"Sources: {stream.sources}")

# Just text deltas
async with client.chat.stream(message="Explain RAG") as stream:
    async for text in stream.text_stream:
        print(text, end="", flush=True)

# Get final text directly
async with client.chat.stream(message="Explain RAG") as stream:
    text = await stream.final_text()
    print(text)
```

### Conversation History

```python
# List all conversations
conversations = await client.chat.list()
for conv in conversations.conversations:
    print(f"{conv.chat_id}: {conv.title}")

# Get specific conversation with messages
conversation = await client.chat.get(chat_id)
for msg in conversation.messages:
    print(f"{msg.role}: {msg.content}")

# Delete conversation
await client.chat.delete(chat_id)
```

## Search

```python
# Basic search
results = await client.search.query("document processing")
for result in results.results:
    print(f"{result.filename} (score: {result.score})")
    print(f"  {result.text[:100]}...")

# Search with filters
from openrag_sdk import SearchFilters

results = await client.search.query(
    "API documentation",
    filters=SearchFilters(
        data_sources=["api-docs.pdf"],
        document_types=["application/pdf"]
    ),
    limit=5,
    score_threshold=0.5
)

# Run only one half of hybrid search, to see which half finds a document
vector_only = await client.search.query("rotate an API key", search_mode="vector")
keyword_only = await client.search.query("rotate an API key", search_mode="keyword")
```

## Documents

```python
# Ingest a file (waits for completion by default)
result = await client.documents.ingest(file_path="./report.pdf")
print(f"Status: {result.status}")
print(f"Successful files: {result.successful_files}")

# Ingest without waiting (returns immediately with task_id)
result = await client.documents.ingest(file_path="./report.pdf", wait=False)
print(f"Task ID: {result.task_id}")

# Poll for completion manually
final_status = await client.documents.wait_for_task(result.task_id)
print(f"Status: {final_status.status}")
print(f"Successful files: {final_status.successful_files}")

# Ingest from file object
with open("./report.pdf", "rb") as f:
    result = await client.documents.ingest(file=f, filename="report.pdf")

# Add the document to saved knowledge filters once ingestion completes.
# Search and chat with that filter_id then return only the filter's members.
# Requires OPENRAG_FILTER_COLLECTIONS_ENABLED=true on the server.
result = await client.documents.ingest(
    file_path="./report.pdf",
    filter_ids=["<filter-id>"],
)

# Delete a document
result = await client.documents.delete("report.pdf")
print(f"Success: {result.success}")
```

## Listing Files

`client.documents.list_files()` inventories everything in the knowledge base and
returns the metadata needed to drive knowledge filters and search.

```python
import json

# List the first page of files
page = await client.documents.list_files(page_size=50)
for f in page.files:
    print(f"{f.filename}  ({f.mimetype}, {f.chunk_count} chunks)")

# Cursor-paginate through all files
after_key = None
while True:
    page = await client.documents.list_files(page_size=100, after_key=after_key)
    for f in page.files:
        print(f.filename)
    if page.after_key is None:
        break
    after_key = json.dumps(page.after_key)

# Filter and sort
page = await client.documents.list_files(
    connector_type="sharepoint",
    sort_by="indexed_time",
    sort_order="desc",
)

# List → create knowledge filter workflow
page = await client.documents.list_files(connector_type="sharepoint")
filenames = [f.filename for f in page.files]
result = await client.knowledge_filters.create({
    "name": "SharePoint docs",
    "queryData": {"filters": {"data_sources": filenames}},
})
filter_id = result.id

# Use the filter in search and chat
results = await client.search.query("quarterly report", filter_id=filter_id)
response = await client.chat.create(message="Summarise Q3", filter_id=filter_id)
```

For a one-shot listing without managing a cursor, `client.documents.get_all_files()`
returns all files in a single call — no parameters needed.

> **Note:** `get_all_files()` returns at most **500 files**. If your knowledge
> base contains more than 500 files, use `list_files()` with cursor pagination
> (`after_key`) to page through the full set.

```python
# Get all files in a single call (no cursor to track)
page = await client.documents.get_all_files()
for f in page.files:
    print(f.filename)
```

## Settings

```python
# Get settings
settings = await client.settings.get()
print(f"LLM Provider: {settings.agent.llm_provider}")
print(f"LLM Model: {settings.agent.llm_model}")
print(f"Embedding Model: {settings.knowledge.embedding_model}")

# Update settings
await client.settings.update({
    "chunk_size": 1000,
    "chunk_overlap": 200,
})
```

## Knowledge Filters

Knowledge filters are reusable, named filter configurations that can be applied to chat and search operations.

```python
# Create a knowledge filter
result = await client.knowledge_filters.create({
    "name": "Technical Docs",
    "description": "Filter for technical documentation",
    "queryData": {
        "query": "technical",
        "filters": {
            "document_types": ["application/pdf"],
        },
        "limit": 10,
        "scoreThreshold": 0.5,
    },
})
filter_id = result.id

# Search for filters
filters = await client.knowledge_filters.search("Technical")
for f in filters:
    print(f"{f.name}: {f.description}")

# Get a specific filter
filter_obj = await client.knowledge_filters.get(filter_id)

# Update a filter
await client.knowledge_filters.update(filter_id, {
    "description": "Updated description",
})

# Delete a filter
await client.knowledge_filters.delete(filter_id)

# Use filter in chat
response = await client.chat.create(
    message="Explain the API",
    filter_id=filter_id,
)

# Use filter in search
results = await client.search.query("API endpoints", filter_id=filter_id)
```

## Connectors

Sync any connector type from a script or scheduler. `list()` shows what each type can sync
(`capabilities.sync_scopes`) and your connections; their config and secrets are never returned.

```python
connectors = await client.connectors.list()

# Re-sync what is already indexed from this connector
result = await client.connectors.sync("sharepoint_onprem")

# Or sync chosen files from one connection, labelled with knowledge filters
result = await client.connectors.sync(
    "sharepoint_onprem",
    connection_id=connection_id,
    selected_files=["file-id-1", "file-id-2"],
    filter_ids=[filter_id],
)

# A sync can start several tasks; wait() waits for all of them
statuses = await client.connectors.wait(result)  # [] when status == "no_files"
```

Plugin connectors such as SharePoint on-prem (`capabilities.connection_api`) can also be connected
without the UI. The fields are in `config_fields`; the config is signed in before it is saved.

```python
config = {
    "root_url": "https://intranet.example",
    "username": "svc",
    "password": "...",
    "domain": "DOMAIN",
    "site_paths": "sites/finance",
}
await client.connectors.test_connection("sharepoint_onprem", config=config)
conn = await client.connectors.create_connection(
    "sharepoint_onprem", config=config, name="Intranet"
)

# Rotate the password; fields left out keep their stored value
await client.connectors.update_connection(
    "sharepoint_onprem",
    conn.connection_id,
    config={"username": "svc", "password": "new"},
)
```

## Method Reference

Every method is `async` except `chat.stream()`, which returns a `ChatStream` that you use with `async with` (do not `await` it). Parameters after `*` are keyword-only.

| Area | Method | Route |
|---|---|---|
| Chat | `client.chat.create(message, *, chat_id=None, filters=None, limit=10, score_threshold=0, filter_id=None, stream=False)` → `ChatResponse` (`response`, `chat_id`, `sources`). With `stream=True` it returns an async iterator of events (`ContentEvent`, `SourcesEvent`, `DoneEvent`) instead | `POST /v1/chat` |
| Chat | `client.chat.stream(message, *, chat_id=, filters=, limit=, score_threshold=, filter_id=)` → `ChatStream` (`text_stream`, `final_text()`, `chat_id`, `sources`) | `POST /v1/chat` |
| Chat | `client.chat.list()`, `client.chat.get(chat_id)`, `client.chat.delete(chat_id)` | `GET /v1/chat`, `GET`/`DELETE /v1/chat/{chat_id}` |
| Search | `client.search.query(query, *, filters=None, limit=10, score_threshold=0, filter_id=None, search_mode="hybrid")` → `SearchResponse` (`results[].filename`, `.text`, `.score`, `.page`) | `POST /v1/search` |
| Documents | `client.documents.ingest(file_path, *, filter_ids=None, wait=True, poll_interval=1.0, timeout=300)` or `ingest(file=<binary file>, filename=...)` → `IngestTaskStatus` (or `IngestResponse` with `task_id` when `wait=False`). A file with the same name as an indexed one replaces it; the SDK has no option to keep the old copy. `filter_ids` adds the document to those knowledge filters when the task completes (needs `OPENRAG_FILTER_COLLECTIONS_ENABLED=true`); an unknown filter raises `NotFoundError`, and a filter with other conditions raises `ValidationError` | `POST /v1/documents/ingest` |
| Documents | `client.documents.get_task_status(task_id)`, `client.documents.wait_for_task(task_id, poll_interval=1.0, timeout=300)` | `GET /v1/tasks/{task_id}` |
| Documents | `client.documents.delete(filename)` or `delete(filter_id=...)` (exactly one) → `DeleteDocumentResponse` | `DELETE /v1/documents` |
| Documents | `client.documents.get_all_files()` → `GetAllFilesResponse` (up to 500 files) | `GET /v1/files/get_all` |
| Documents | `client.documents.list_files(*, page_size=25, after_key=None, ...)` → `ListFilesResponse` | `GET /v2/files` |
| Knowledge filters | `client.knowledge_filters.create({"name": ..., "description": ..., "queryData": {...}})` → `CreateKnowledgeFilterResponse` (`id`) | `POST /v1/knowledge-filters` |
| Knowledge filters | `client.knowledge_filters.search(query="", limit=20)` | `POST /v1/knowledge-filters/search` |
| Knowledge filters | `client.knowledge_filters.get(filter_id)`, `.update(filter_id, options)`, `.delete(filter_id)` | `GET`/`PUT`/`DELETE /v1/knowledge-filters/{filter_id}` |
| Settings | `client.settings.get()`; `client.settings.update({...})` with `llm_model`, `llm_provider`, `system_prompt`, `embedding_model`, `embedding_provider`, `chunk_size`, `chunk_overlap`, `table_structure`, `ocr`, `picture_descriptions` | `GET`/`POST /v1/settings` |
| Models | `client.models.list(provider)` | `GET /v1/models/{provider}` |
| Connectors | `client.connectors.list()` → `ConnectorListResponse` (`connectors[].capabilities`, `.connections`) | `GET /v1/connectors` |
| Connectors | `client.connectors.sync(connector_type, *, connection_id=None, selected_files=None, bucket_filter=None, sync_all=False, max_files=None, replace_duplicates=False, filter_ids=None)` → `ConnectorSyncResponse` (`status`, `task_ids`, `filters_applied`, `filter_ids`, `filters_skipped`); `client.connectors.wait(result, *, poll_interval=1.0, timeout=600)` → list of `IngestTaskStatus` | `POST /v1/connectors/{type}/sync` |
| Connectors | `client.connectors.create_connection(connector_type, *, config, name=None)`, `.update_connection(connector_type, connection_id, *, config=None, name=None)`, `.test_connection(connector_type, *, config=None, connection_id=None)` | `POST`/`PATCH /v1/connectors/{type}/connections[/{id}]`, `POST .../connections/test` |

Detailed task status (`/v1/tasks/.../enhanced`), the model catalog and model providers are available through
the REST API and MCP, but not through the Python SDK yet.

`queryData.filters` takes `data_sources`, `document_types`, `owners` and `connector_types` lists.

## Error Handling

HTTP error responses raise typed exceptions, all extending `OpenRAGError`:

| Exception | HTTP status |
|---|---|
| `AuthenticationError` | 401, 403 |
| `NotFoundError` | 404 |
| `ValidationError` | 400, 422 |
| `RateLimitError` | 429 |
| `ServerError` | 5xx |
| `OpenRAGError` (base class) | Any other 4xx, for example 408, 409 or 413 |

Some methods do not raise:

- `client.knowledge_filters.get()` catches every error, including authentication and server errors, and returns `None`. A `None` result does not prove that the filter is missing.
- `client.chat.delete()` returns `False` when the conversation is not found.
- `client.documents.delete(filename)` returns `success=False` when the file is not found. With `filter_id`, HTTP error responses raise `OpenRAGError` or one of its subclasses (see the table above), while connection failures and HTTP timeouts raise `httpx` exceptions (see below). In both cases, files deleted before the failure stay deleted.
- `ingest()` and `wait_for_task()` return normally when the task fails. A task can also end as `"completed"` with some files failed, so check both `status` and `failed_files` (per-file detail is in `files`).

Other exceptions, outside `OpenRAGError`:

- `TimeoutError` (built-in) when `ingest(wait=True)` or `wait_for_task()` reaches its `timeout`. A `"cancelled"` task is not treated as finished, so polling it ends in `TimeoutError`.
- `ValueError` for invalid arguments, for example `ingest()` without a file, or `delete()` with both or neither of `filename` and `filter_id`.
- `httpx` exceptions (subclasses of `httpx.HTTPError`, such as `httpx.ConnectError` or `httpx.ReadTimeout`) for network failures and HTTP timeouts. The SDK does not wrap them in `OpenRAGError`.

```python
from openrag_sdk import (
    OpenRAGError,
    AuthenticationError,
    NotFoundError,
    ValidationError,
    RateLimitError,
    ServerError,
)

try:
    response = await client.chat.create(message="Hello")
except AuthenticationError as e:
    print(f"Invalid API key: {e.message}")
except NotFoundError as e:
    print(f"Resource not found: {e.message}")
except ValidationError as e:
    print(f"Invalid request: {e.message}")
except RateLimitError as e:
    print(f"Rate limited: {e.message}")
except ServerError as e:
    print(f"Server error: {e.message}")
except OpenRAGError as e:
    print(f"API error: {e.message} (status: {e.status_code})")
```

## License

MIT
