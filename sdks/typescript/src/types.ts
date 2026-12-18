/**
 * OpenRAG SDK types.
 */

// Chat types
export interface Source {
  filename: string;
  text: string;
  score: number;
  page?: number | null;
  mimetype?: string | null;
}

export interface ChatResponse {
  response: string;
  chatId?: string | null;
  sources: Source[];
}

export type StreamEventType = "content" | "sources" | "done";

export interface ContentEvent {
  type: "content";
  delta: string;
}

export interface SourcesEvent {
  type: "sources";
  sources: Source[];
}

export interface DoneEvent {
  type: "done";
  chatId?: string | null;
}

export type StreamEvent = ContentEvent | SourcesEvent | DoneEvent;

// Search types
export interface SearchResult {
  filename: string;
  text: string;
  score: number;
  page?: number | null;
  mimetype?: string | null;
}

/** A non-fatal problem with a search, such as an unreachable embedding model. */
export interface SearchWarning {
  code: string;
  message: string;
  models?: string[];
  semantic_search_available?: boolean | null;
}

export interface SearchResponse {
  results: SearchResult[];
  warnings?: SearchWarning[];
}

export interface SearchFilters {
  data_sources?: string[];
  document_types?: string[];
}

// Document types
export interface IngestResponse {
  task_id: string;
  status?: string | null;  // Optional - we poll for actual status
  filename?: string | null;
  /** Knowledge filters the document will join when the task completes. */
  filter_ids?: string[];
}

export interface IngestTaskStatus {
  task_id: string;
  status: string; // "pending", "running", "completed", "failed"
  total_files: number;
  processed_files: number;
  successful_files: number;
  failed_files: number;
  files: Record<string, unknown>;
  /**
   * Null when the task requested no filters. False when ingestion finished
   * but a requested filter was not applied.
   */
  filters_applied?: boolean | null;
}

// Connector types

/** What the /v1 connector routes accept for a connector type. */
export interface ConnectorCapabilities {
  sync_scopes: string[];
  sync_modes: string[];
  connection_api: boolean;
}

/** One of your connections. Config and secrets are never returned. */
export interface ConnectorConnection {
  connection_id: string;
  name: string | null;
  is_active: boolean;
  created_at: string | null;
  last_sync: string | null;
}

/** A connector type with your connections to it. */
export interface Connector {
  type: string;
  name: string | null;
  kind: string | null;
  available: boolean;
  capabilities: ConnectorCapabilities;
  connections: ConnectorConnection[];
  /** Form field descriptors; only for types with `capabilities.connection_api`. */
  config_fields?: Record<string, unknown>[];
}

export interface ConnectorListResponse {
  connectors: Connector[];
}

export interface ConnectorSyncOptions {
  /**
   * The connection to sync. Defaults to the first of your active connections
   * that signs in. Required with `selectedFiles` for plugin connectors.
   */
  connectionId?: string;
  /** File IDs (or file objects) to sync. */
  selectedFiles?: (string | Record<string, unknown>)[];
  /** Buckets to sync (bucket connectors only). */
  bucketFilter?: string[];
  /** Sync everything the connection can reach. */
  syncAll?: boolean;
  maxFiles?: number;
  /** Re-ingest files that are already indexed. */
  replaceDuplicates?: boolean;
  /** Knowledge filter IDs to label the synced documents with. */
  filterIds?: string[];
}

export interface ConnectorSyncResponse {
  /** "sync_started" or "no_files". */
  status: string;
  task_ids: string[];
  message?: string;
  /** Set on "no_files" when already-indexed documents joined `filterIds`. */
  filters_applied?: boolean;
  filter_ids?: string[];
  /** Already-indexed documents you don't own (shared, or another user's copy), left out of `filterIds`. */
  filters_skipped?: number;
}

export interface ConnectorWaitOptions {
  /** Seconds between status checks (default 1). */
  pollInterval?: number;
  /** Maximum seconds to wait for all tasks together (default 600). */
  timeout?: number;
}

export interface CreateConnectionOptions {
  /** Field values, secrets included. */
  config: Record<string, unknown>;
  name?: string;
}

export interface UpdateConnectionOptions {
  /** Field values to change; omitted fields keep their stored value. */
  config?: Record<string, unknown>;
  name?: string;
}

export interface TestConnectionOptions {
  config?: Record<string, unknown>;
  /** Fill the fields `config` leaves out from this stored connection. */
  connectionId?: string;
}

export interface ConnectorConnectionResponse {
  connection_id: string;
  status: string;
}

export interface ConnectionTestResponse {
  status: string;
}

export interface DeleteDocumentResponse {
  success: boolean;
  deleted_chunks: number;
  filename?: string | null;
  message?: string | null;
  error?: string | null;
  // Populated when deleting by filter_id — one entry per resolved data_source.
  filenames?: string[] | null;
  filter_id?: string | null;
  per_file?: Array<Record<string, unknown>> | null;
}

export interface DeleteDocumentOptions {
  filename?: string;
  filterId?: string;
}

/** A principal label entry in a file's ACL (connector-ingested files only). */
export interface PrincipalLabel {
  principal: string;
  kind: string;
  provider: string;
  display_name?: string;
  email?: string;
  external_id?: string;
}

// File structure type
export interface FileRecord {
  filename: string;
  document_id: string;
  mimetype: string;
  file_size: number;
  source_url: string;
  owner: string;
  owner_name: string;
  owner_email: string;
  connector_type: string;
  embedding_model: string;
  embedding_dimensions: number | null;
  indexed_time: string;
  chunk_count: number;
  allowed_users: string[];
  allowed_groups: string[];
  allowed_principal_labels: PrincipalLabel[];
}

/** Response from GET /v1/files/get_all (original v1 offset pagination) */
export interface GetAllFilesResponse {
  files: FileRecord[];
  total: number;
  page: number;
  page_size: number;
}

/** Response from GET /v2/files (cursor-based composite-aggregation pagination) */
export interface ListFilesResponse {
  files: FileRecord[];
  total: number;
  is_approximate: boolean;
  page: number;
  page_size: number;
  after_key: Record<string, unknown> | null;
}

/** Options for GET /v2/files (cursor-based pagination). */
export interface ListFilesOptions {
  page?: number;
  page_size?: number;
  sort_by?: string;
  sort_order?: "asc" | "desc";
  connector_type?: string;
  mimetype?: string;
  owner?: string;
  search?: string;
  after_key?: string;
  /** ISO 8601 timestamp; return only files indexed on or after this instant. */
  created_after?: string;
  /** ISO 8601 timestamp; return only files indexed on or before this instant. */
  created_before?: string;
}

// Chat history types
export interface Message {
  role: string;
  content: string;
  timestamp?: string | null;
}

export interface Conversation {
  chatId: string;
  title: string;
  createdAt?: string | null;
  lastActivity?: string | null;
  messageCount: number;
}

export interface ConversationDetail extends Conversation {
  messages: Message[];
}

export interface ConversationListResponse {
  conversations: Conversation[];
}

// Settings types
export interface AgentSettings {
  llm_provider?: string | null;
  llm_model?: string | null;
  system_prompt?: string | null;
}

export interface KnowledgeSettings {
  embedding_provider?: string | null;
  embedding_model?: string | null;
  chunk_size?: number | null;
  chunk_overlap?: number | null;
  table_structure?: boolean | null;
  ocr?: boolean | null;
  picture_descriptions?: boolean | null;
}

export interface SettingsResponse {
  agent: AgentSettings;
  knowledge: KnowledgeSettings;
}

/** Options for updating settings. */
export interface SettingsUpdateOptions {
  /** LLM model name. */
  llm_model?: string;
  /** LLM provider (openai, anthropic, watsonx, ollama). */
  llm_provider?: string;
  /** System prompt for the agent. */
  system_prompt?: string;
  /** Embedding model name. */
  embedding_model?: string;
  /** Embedding provider (openai, watsonx, ollama). */
  embedding_provider?: string;
  /** Chunk size for document splitting. */
  chunk_size?: number;
  /** Chunk overlap for document splitting. */
  chunk_overlap?: number;
  /** Enable table structure parsing. */
  table_structure?: boolean;
  /** Enable OCR for text extraction. */
  ocr?: boolean;
  /** Enable picture descriptions. */
  picture_descriptions?: boolean;
}

/** Response from settings update. */
export interface SettingsUpdateResponse {
  message: string;
}

// Knowledge filter types
/** Query configuration stored in a knowledge filter. */
export interface KnowledgeFilterQueryData {
  /** Semantic search query text. */
  query?: string;
  /** Filter criteria for documents. */
  filters?: {
    data_sources?: string[];
    document_types?: string[];
    owners?: string[];
    connector_types?: string[];
  };
  /** Maximum number of results. */
  limit?: number;
  /** Minimum relevance score threshold. */
  scoreThreshold?: number;
  /** UI color for the filter. */
  color?: string;
  /** UI icon for the filter. */
  icon?: string;
}

/** A knowledge filter definition. */
export interface KnowledgeFilter {
  id: string;
  name: string;
  description?: string;
  queryData: KnowledgeFilterQueryData;
  owner?: string;
  createdAt?: string;
  updatedAt?: string;
}

/** Options for creating a knowledge filter. */
export interface CreateKnowledgeFilterOptions {
  /** Filter name (required). */
  name: string;
  /** Filter description. */
  description?: string;
  /** Query configuration for the filter. */
  queryData: KnowledgeFilterQueryData;
}

/** Options for updating a knowledge filter. */
export interface UpdateKnowledgeFilterOptions {
  /** New filter name. */
  name?: string;
  /** New filter description. */
  description?: string;
  /** New query configuration. */
  queryData?: KnowledgeFilterQueryData;
}

/** Response from creating a knowledge filter. */
export interface CreateKnowledgeFilterResponse {
  success: boolean;
  id?: string;
  error?: string;
}

/** Response from searching knowledge filters. */
export interface KnowledgeFilterSearchResponse {
  success: boolean;
  filters: KnowledgeFilter[];
}

/** Response from getting a knowledge filter. */
export interface GetKnowledgeFilterResponse {
  success: boolean;
  filter?: KnowledgeFilter;
  error?: string;
}

/** Response from deleting a knowledge filter. */
export interface DeleteKnowledgeFilterResponse {
  success: boolean;
  error?: string;
}

// Client options
export interface OpenRAGClientOptions {
  /** API key for authentication. Falls back to OPENRAG_API_KEY env var.
   *  Optional when using IBM auth — pass credentials via extraHeaders instead. */
  apiKey?: string;
  /** Additional headers forwarded on every request. Used in IBM auth mode
   *  to pass X-Username and X-Api-Key from the user's MCP config. */
  extraHeaders?: Record<string, string>;
  /** Base URL for the API. Falls back to OPENRAG_URL env var. */
  baseUrl?: string;
  /** Request timeout in milliseconds (default 30000). */
  timeout?: number;
}

// Request types
export interface ChatCreateOptions {
  message: string;
  stream?: boolean;
  chatId?: string;
  filters?: SearchFilters;
  limit?: number;
  scoreThreshold?: number;
  /** Knowledge filter ID to apply to the chat. */
  filterId?: string;
}

export interface SearchQueryOptions {
  query: string;
  filters?: SearchFilters;
  limit?: number;
  scoreThreshold?: number;
  /** Knowledge filter ID to apply to the search. */
  filterId?: string;
  /**
   * "hybrid" (default) runs vector and keyword search together, as chat does.
   * "vector" or "keyword" runs only that half, to see which half finds or loses
   * a document. Needs an OpenRAG server that supports it; older servers ignore
   * the option and run hybrid search.
   */
  searchMode?: "hybrid" | "vector" | "keyword";
}

// Error types
export class OpenRAGError extends Error {
  constructor(
    message: string,
    public statusCode?: number,
    /** Set when a 409 names the connection that already exists. */
    public connectionId?: string
  ) {
    super(message);
    this.name = "OpenRAGError";
  }
}

export class AuthenticationError extends OpenRAGError {
  constructor(message: string, statusCode?: number, connectionId?: string) {
    super(message, statusCode, connectionId);
    this.name = "AuthenticationError";
  }
}

export class NotFoundError extends OpenRAGError {
  constructor(message: string, statusCode?: number, connectionId?: string) {
    super(message, statusCode, connectionId);
    this.name = "NotFoundError";
  }
}

export class ValidationError extends OpenRAGError {
  constructor(message: string, statusCode?: number, connectionId?: string) {
    super(message, statusCode, connectionId);
    this.name = "ValidationError";
  }
}

export class RateLimitError extends OpenRAGError {
  constructor(message: string, statusCode?: number, connectionId?: string) {
    super(message, statusCode, connectionId);
    this.name = "RateLimitError";
  }
}

export class ServerError extends OpenRAGError {
  constructor(message: string, statusCode?: number, connectionId?: string) {
    super(message, statusCode, connectionId);
    this.name = "ServerError";
  }
}
