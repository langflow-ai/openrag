# OpenRAG TypeScript SDK

Official TypeScript/JavaScript SDK for the [OpenRAG](https://openr.ag) API.

## Installation

```bash
npm install openrag-sdk
# or
yarn add openrag-sdk
# or
pnpm add openrag-sdk
```

## Quick Start

```typescript
import { OpenRAGClient } from "openrag-sdk";

// Client auto-discovers OPENRAG_API_KEY and OPENRAG_URL from environment
const client = new OpenRAGClient();

// Simple chat
const response = await client.chat.create({ message: "What is RAG?" });
console.log(response.response);
console.log(`Chat ID: ${response.chatId}`);
```

## Configuration

The SDK can be configured via environment variables or constructor arguments:

| Environment Variable | Constructor Option | Description |
|---------------------|-------------------|-------------|
| `OPENRAG_API_KEY` | `apiKey` | API key for authentication (required) |
| `OPENRAG_URL` | `baseUrl` | Base URL for the OpenRAG frontend (default: `http://localhost:3000`) |

```typescript
// Using environment variables
const client = new OpenRAGClient();

// Using explicit arguments
const client = new OpenRAGClient({
  apiKey: "orag_...",
  baseUrl: "https://api.example.com",
});
```

## Chat

### Non-streaming

```typescript
const response = await client.chat.create({ message: "What is RAG?" });
console.log(response.response);
console.log(`Chat ID: ${response.chatId}`);

// Continue conversation
const followup = await client.chat.create({
  message: "Tell me more",
  chatId: response.chatId,
});
```

### Streaming with `create({ stream: true })`

Returns an async iterator directly:

```typescript
let chatId: string | null = null;
for await (const event of await client.chat.create({
  message: "Explain RAG",
  stream: true,
})) {
  if (event.type === "content") {
    process.stdout.write(event.delta);
  } else if (event.type === "sources") {
    for (const source of event.sources) {
      const pageInfo = source.page ? ` (page ${source.page})` : "";
      console.log(`\nSource: ${source.filename}${pageInfo}`);
    }
  } else if (event.type === "done") {
    chatId = event.chatId;
  }
}
```

### Streaming with `stream()`

Provides additional helpers for convenience:

```typescript
// Full event iteration
const stream = await client.chat.stream({ message: "Explain RAG" });
try {
  for await (const event of stream) {
    if (event.type === "content") {
      process.stdout.write(event.delta);
    }
  }

  // Access aggregated data after iteration
  console.log(`\nChat ID: ${stream.chatId}`);
  console.log(`Full text: ${stream.text}`);
  console.log(`Sources: ${stream.sources}`);
} finally {
  stream.close();
}

// Just text deltas
const stream = await client.chat.stream({ message: "Explain RAG" });
try {
  for await (const text of stream.textStream) {
    process.stdout.write(text);
  }
} finally {
  stream.close();
}

// Get final text directly
const stream = await client.chat.stream({ message: "Explain RAG" });
try {
  const text = await stream.finalText();
  console.log(text);
} finally {
  stream.close();
}
```

### Conversation History

```typescript
// List all conversations
const conversations = await client.chat.list();
for (const conv of conversations.conversations) {
  console.log(`${conv.chatId}: ${conv.title}`);
}

// Get specific conversation with messages
const conversation = await client.chat.get(chatId);
for (const msg of conversation.messages) {
  console.log(`${msg.role}: ${msg.content}`);
}

// Delete conversation
await client.chat.delete(chatId);
```

## Search

```typescript
// Basic search
const results = await client.search.query("document processing");
for (const result of results.results) {
  console.log(`${result.filename} (score: ${result.score})`);
  console.log(`  ${result.text.slice(0, 100)}...`);
}

// Search with filters
const results = await client.search.query("API documentation", {
  filters: {
    data_sources: ["api-docs.pdf"],
    document_types: ["application/pdf"],
  },
  limit: 5,
  scoreThreshold: 0.5,
});

// Run only one half of hybrid search, to see which half finds a document
const vectorOnly = await client.search.query("rotate an API key", { searchMode: "vector" });
const keywordOnly = await client.search.query("rotate an API key", { searchMode: "keyword" });
```

## Documents

```typescript
// Ingest a file (waits for completion by default)
const result = await client.documents.ingest({
  filePath: "./report.pdf",
});
console.log(`Status: ${result.status}`);
console.log(`Successful files: ${result.successful_files}`);

// Ingest without waiting (returns immediately with task_id)
const result = await client.documents.ingest({
  filePath: "./report.pdf",
  wait: false,
});
console.log(`Task ID: ${result.task_id}`);

// Poll for completion manually
const finalStatus = await client.documents.waitForTask(result.task_id);
console.log(`Status: ${finalStatus.status}`);
console.log(`Successful files: ${finalStatus.successful_files}`);

// Ingest from File object (browser)
const file = new File([...], "report.pdf");
const result = await client.documents.ingest({
  file,
  filename: "report.pdf",
});

// Add the document to saved knowledge filters once ingestion completes.
// Search and chat with that filterId then return only the filter's members.
// Requires OPENRAG_FILTER_COLLECTIONS_ENABLED=true on the server.
const result = await client.documents.ingest({
  filePath: "./report.pdf",
  filterIds: ["<filter-id>"],
});

// Delete a document
const result = await client.documents.delete("report.pdf");
console.log(`Success: ${result.success}`);
```

## Listing Files

`client.documents.listFiles()` inventories everything in the knowledge base and
returns the metadata needed to drive knowledge filters and search.

```typescript
// List the first page of files
const firstPage = await client.documents.listFiles({ page_size: 50 });
for (const f of firstPage.files) {
  console.log(`${f.filename}  (${f.mimetype}, ${f.chunk_count} chunks)`);
}

// Cursor-paginate through all files
let afterKey: string | undefined;
do {
  const page = await client.documents.listFiles({ page_size: 100, after_key: afterKey });
  for (const f of page.files) console.log(f.filename);
  afterKey = page.after_key ? JSON.stringify(page.after_key) : undefined;
} while (afterKey);

// Filter and sort
const sortedPage = await client.documents.listFiles({
  connector_type: "sharepoint",
  sort_by: "indexed_time",
  sort_order: "desc",
});

// List → create knowledge filter workflow
const sharepointPage = await client.documents.listFiles({ connector_type: "sharepoint" });
const filenames = sharepointPage.files.map(f => f.filename);
const { id: filterId } = await client.knowledgeFilters.create({
  name: "SharePoint docs",
  queryData: { filters: { data_sources: filenames } },
});

// Use the filter in search and chat
const results = await client.search.query("quarterly report", { filterId });
const response = await client.chat.create({ message: "Summarise Q3", filterId });
```

For a one-shot listing without managing a cursor, `client.documents.getAllFiles()`
returns all files in a single call — no parameters needed.

> **Note:** `getAllFiles()` returns at most **500 files**. If your knowledge
> base contains more than 500 files, use `listFiles()` with cursor pagination
> (`after_key`) to page through the full set.

```typescript
// Get all files in a single call (no cursor to track)
const page = await client.documents.getAllFiles();
for (const f of page.files) console.log(f.filename);
```

## Settings

```typescript
// Get settings
const settings = await client.settings.get();
console.log(`LLM Provider: ${settings.agent.llm_provider}`);
console.log(`LLM Model: ${settings.agent.llm_model}`);
console.log(`Embedding Model: ${settings.knowledge.embedding_model}`);

// Update settings
await client.settings.update({
  chunk_size: 1000,
  chunk_overlap: 200,
});
```

## Knowledge Filters

Knowledge filters are reusable, named filter configurations that can be applied to chat and search operations.

```typescript
// Create a knowledge filter
const result = await client.knowledgeFilters.create({
  name: "Technical Docs",
  description: "Filter for technical documentation",
  queryData: {
    query: "technical",
    filters: {
      document_types: ["application/pdf"],
    },
    limit: 10,
    scoreThreshold: 0.5,
  },
});
const filterId = result.id;

// Search for filters
const filters = await client.knowledgeFilters.search("Technical");
for (const filter of filters) {
  console.log(`${filter.name}: ${filter.description}`);
}

// Get a specific filter
const filter = await client.knowledgeFilters.get(filterId);

// Update a filter
await client.knowledgeFilters.update(filterId, {
  description: "Updated description",
});

// Delete a filter
await client.knowledgeFilters.delete(filterId);

// Use filter in chat
const response = await client.chat.create({
  message: "Explain the API",
  filterId,
});

// Use filter in search
const results = await client.search.query("API endpoints", { filterId });
```

## Connectors

Sync any connector type from a script or scheduler. `list()` shows what each type can sync
(`capabilities.sync_scopes`) and your connections; their config and secrets are never returned.

```typescript
const { connectors } = await client.connectors.list();

// Re-sync what is already indexed from this connector
let result = await client.connectors.sync("sharepoint_onprem");

// Or sync chosen files from one connection, labelled with knowledge filters
result = await client.connectors.sync("sharepoint_onprem", {
  connectionId,
  selectedFiles: ["file-id-1", "file-id-2"],
  filterIds: [filterId],
});

// A sync can start several tasks; wait() waits for all of them
const statuses = await client.connectors.wait(result); // [] when status is "no_files"
```

Plugin connectors such as SharePoint on-prem (`capabilities.connection_api`) can also be connected
without the UI. The fields are in `config_fields`; the config is signed in before it is saved.

```typescript
const config = {
  root_url: "https://intranet.example",
  username: "svc",
  password: "...",
  domain: "DOMAIN",
  site_paths: "sites/finance",
};
await client.connectors.testConnection("sharepoint_onprem", { config });
const conn = await client.connectors.createConnection("sharepoint_onprem", {
  config,
  name: "Intranet",
});

// Rotate the password; fields left out keep their stored value
await client.connectors.updateConnection("sharepoint_onprem", conn.connection_id, {
  config: { username: "svc", password: "new" },
});
```

## Error Handling

```typescript
import {
  OpenRAGError,
  AuthenticationError,
  NotFoundError,
  ValidationError,
  RateLimitError,
  ServerError,
} from "openrag-sdk";

try {
  const response = await client.chat.create({ message: "Hello" });
} catch (e) {
  if (e instanceof AuthenticationError) {
    console.log(`Invalid API key: ${e.message}`);
  } else if (e instanceof NotFoundError) {
    console.log(`Resource not found: ${e.message}`);
  } else if (e instanceof ValidationError) {
    console.log(`Invalid request: ${e.message}`);
  } else if (e instanceof RateLimitError) {
    console.log(`Rate limited: ${e.message}`);
  } else if (e instanceof ServerError) {
    console.log(`Server error: ${e.message}`);
  } else if (e instanceof OpenRAGError) {
    console.log(`API error: ${e.message} (status: ${e.statusCode})`);
  }
}
```

## Browser Support

This SDK works in both Node.js and browser environments. The main difference is file ingestion:

- **Node.js**: Use `filePath` option
- **Browser**: Use `file` option with a `File` or `Blob` object

## TypeScript

This SDK is written in TypeScript and provides full type definitions. All types are exported from the main module:

```typescript
import type {
  ChatResponse,
  StreamEvent,
  SearchResponse,
  IngestResponse,
  SettingsResponse,
} from "openrag-sdk";
```

## License

MIT
