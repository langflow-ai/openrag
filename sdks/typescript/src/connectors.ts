/**
 * OpenRAG SDK connectors client.
 */

import type { OpenRAGClient } from "./client";
import { ValidationError } from "./types";
import type {
  ConnectionTestResponse,
  ConnectorConnectionResponse,
  ConnectorListResponse,
  ConnectorSyncOptions,
  ConnectorSyncResponse,
  ConnectorWaitOptions,
  CreateConnectionOptions,
  IngestTaskStatus,
  TestConnectionOptions,
  UpdateConnectionOptions,
} from "./types";

function connectorPath(connectorType: string, ...parts: string[]): string {
  return ["/api/v1/connectors", connectorType, ...parts]
    .map((part, index) => (index === 0 ? part : encodeURIComponent(part)))
    .join("/");
}

export class ConnectorsClient {
  constructor(private client: OpenRAGClient) {}

  /**
   * List connector types, what each can sync, and your connections.
   * Connection config and secrets are never included.
   */
  async list(): Promise<ConnectorListResponse> {
    const response = await this.client._request("GET", "/api/v1/connectors");
    const data = await response.json();
    return { connectors: data.connectors ?? [] };
  }

  /**
   * Start a sync for a connector type.
   *
   * Pass at most one scope: `selectedFiles`, `bucketFilter` or `syncAll`.
   * With none, the files already indexed from this connector are re-synced.
   * The scopes a type supports are in `capabilities.sync_scopes` from list().
   *
   * @returns The started task IDs, or status "no_files".
   */
  async sync(
    connectorType: string,
    options: ConnectorSyncOptions = {}
  ): Promise<ConnectorSyncResponse> {
    if (options.selectedFiles !== undefined && options.selectedFiles.length === 0) {
      throw new ValidationError("selected_files must list at least one file");
    }
    if (options.bucketFilter !== undefined && options.bucketFilter.length === 0) {
      throw new ValidationError("bucket_filter must list at least one bucket");
    }
    const body = {
      ...(options.connectionId !== undefined && { connection_id: options.connectionId }),
      ...(options.selectedFiles !== undefined && { selected_files: options.selectedFiles }),
      ...(options.bucketFilter !== undefined && { bucket_filter: options.bucketFilter }),
      ...(options.syncAll && { sync_all: true }),
      ...(options.maxFiles !== undefined && { max_files: options.maxFiles }),
      ...(options.replaceDuplicates && { replace_duplicates: true }),
      ...(options.filterIds?.length && { filter_ids: options.filterIds }),
    };

    const response = await this.client._request(
      "POST",
      connectorPath(connectorType, "sync"),
      { body: JSON.stringify(body) }
    );
    const data = await response.json();
    return {
      status: data.status,
      task_ids: data.task_ids ?? [],
      ...(data.message !== undefined && { message: data.message }),
      ...(data.filters_applied !== undefined && { filters_applied: data.filters_applied }),
      ...(data.filter_ids !== undefined && { filter_ids: data.filter_ids }),
      ...(data.filters_skipped !== undefined && { filters_skipped: data.filters_skipped }),
    };
  }

  /**
   * Wait for every task a sync started.
   *
   * @returns The final status of each task, in `task_ids` order. Empty when
   * the sync had no files.
   */
  async wait(
    result: ConnectorSyncResponse,
    options: ConnectorWaitOptions = {}
  ): Promise<IngestTaskStatus[]> {
    const pollInterval = options.pollInterval ?? 1;
    const timeout = options.timeout ?? 600;
    const deadline = Date.now() + timeout * 1000;
    const statuses: IngestTaskStatus[] = [];
    for (const taskId of result.task_ids) {
      const remaining = (deadline - Date.now()) / 1000;
      if (remaining <= 0) {
        throw new Error(`Connector sync tasks did not complete within ${timeout}s`);
      }
      statuses.push(
        await this.client.documents.waitForTask(taskId, pollInterval, remaining)
      );
    }
    return statuses;
  }

  /**
   * Create your connection for a connector type.
   *
   * Only types with `capabilities.connection_api` (plugin connectors such as
   * SharePoint on-prem) accept this; the fields are in `config_fields` from
   * list(). The config is signed in before it is saved, and secrets are
   * stored encrypted and never returned. A second connection for the same
   * type is rejected with status 409. The error's `connectionId` is that
   * connection; pass it to updateConnection().
   */
  async createConnection(
    connectorType: string,
    options: CreateConnectionOptions
  ): Promise<ConnectorConnectionResponse> {
    const body = {
      config: options.config,
      ...(options.name !== undefined && { name: options.name }),
    };
    const response = await this.client._request(
      "POST",
      connectorPath(connectorType, "connections"),
      { body: JSON.stringify(body) }
    );
    return (await response.json()) as ConnectorConnectionResponse;
  }

  /**
   * Update a connection. Fields left out of `config`, and secret fields sent
   * empty, keep their stored value. The merged config is signed in again.
   */
  async updateConnection(
    connectorType: string,
    connectionId: string,
    options: UpdateConnectionOptions = {}
  ): Promise<ConnectorConnectionResponse> {
    const body = {
      ...(options.config !== undefined && { config: options.config }),
      ...(options.name !== undefined && { name: options.name }),
    };
    const response = await this.client._request(
      "PATCH",
      connectorPath(connectorType, "connections", connectionId),
      { body: JSON.stringify(body) }
    );
    return (await response.json()) as ConnectorConnectionResponse;
  }

  /** Check a config against the source without saving it. */
  async testConnection(
    connectorType: string,
    options: TestConnectionOptions = {}
  ): Promise<ConnectionTestResponse> {
    const body = {
      config: options.config ?? {},
      ...(options.connectionId !== undefined && { connection_id: options.connectionId }),
    };
    const response = await this.client._request(
      "POST",
      connectorPath(connectorType, "connections", "test"),
      { body: JSON.stringify(body) }
    );
    return (await response.json()) as ConnectionTestResponse;
  }
}
