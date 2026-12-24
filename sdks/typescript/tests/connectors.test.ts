/**
 * Offline tests for the connectors client.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NotFoundError, OpenRAGClient, OpenRAGError, ValidationError } from "../src";

type Route = [number, unknown];

let routes: Record<string, Route>;
let calls: { method: string; url: string; body: unknown }[];

function client(): OpenRAGClient {
  return new OpenRAGClient({ apiKey: "orag_test", baseUrl: "http://openrag.test" });
}

beforeEach(() => {
  routes = {};
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      const path = url.replace("http://openrag.test", "");
      calls.push({
        method: init.method ?? "GET",
        url: path,
        body: init.body ? JSON.parse(init.body as string) : undefined,
      });
      const [status, payload] = routes[`${init.method} ${path}`];
      return new Response(JSON.stringify(payload), { status });
    })
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("connectors.list", () => {
  it("returns connectors with capabilities and connections", async () => {
    const onprem = {
      type: "sharepoint_onprem",
      name: "SharePoint (on-prem)",
      kind: "bucket",
      available: true,
      capabilities: { sync_scopes: ["indexed", "files"], sync_modes: ["full"], connection_api: true },
      connections: [{ connection_id: "c1", name: "Intranet", is_active: true, created_at: null, last_sync: null }],
      config_fields: [
        { name: "root_url", type: "text", required: true },
        { name: "username", type: "secret", required: true },
        { name: "password", type: "secret", required: true },
        { name: "domain", type: "text", required: false },
        { name: "site_paths", type: "text", required: true },
      ],
    };
    routes["GET /api/v1/connectors"] = [200, { connectors: [onprem] }];

    const result = await client().connectors.list();

    expect(result.connectors).toEqual([onprem]);
  });
});

describe("connectors.sync", () => {
  it("sends camelCase options as the snake_case body", async () => {
    routes["POST /api/v1/connectors/sharepoint_onprem/sync"] = [
      202,
      { status: "sync_started", task_ids: ["t1", "t2"] },
    ];

    const result = await client().connectors.sync("sharepoint_onprem", {
      connectionId: "c1",
      selectedFiles: ["f1"],
      filterIds: ["kf-1"],
      maxFiles: 10,
    });

    expect(result).toEqual({ status: "sync_started", task_ids: ["t1", "t2"] });
    expect(calls[0].body).toEqual({
      connection_id: "c1",
      selected_files: ["f1"],
      filter_ids: ["kf-1"],
      max_files: 10,
    });
  });

  it.each(["selectedFiles", "bucketFilter"])(
    "rejects an empty %s list before sending",
    async (field) => {
      const error = await client()
        .connectors.sync("sharepoint_onprem", { [field]: [] })
        .catch((caught) => caught);

      expect(error).toBeInstanceOf(ValidationError);
      expect(calls).toEqual([]);
    }
  );

  it("sends an empty body to re-sync what is indexed", async () => {
    routes["POST /api/v1/connectors/s3/sync"] = [200, { status: "no_files", message: "No files to sync" }];

    const c = client();
    const result = await c.connectors.sync("s3");

    expect(calls[0].body).toEqual({});
    expect(result).toEqual({ status: "no_files", task_ids: [], message: "No files to sync" });
    expect(await c.connectors.wait(result)).toEqual([]);
  });

  it("reports filter membership", async () => {
    routes["POST /api/v1/connectors/s3/sync"] = [
      200,
      { status: "no_files", filter_ids: ["kf-1"], filters_applied: true, filters_skipped: 2 },
    ];

    const result = await client().connectors.sync("s3", { filterIds: ["kf-1"] });

    expect(result).toEqual({
      status: "no_files",
      task_ids: [],
      filter_ids: ["kf-1"],
      filters_applied: true,
      filters_skipped: 2,
    });
  });

  it.each([
    [400, ValidationError],
    [404, NotFoundError],
    [409, OpenRAGError],
    [422, ValidationError],
  ])("maps %i to an SDK error", async (status, errorClass) => {
    routes["POST /api/v1/connectors/x/sync"] = [status, { error: "nope" }];

    const error = await client().connectors.sync("x").catch((e) => e);

    expect(error).toBeInstanceOf(errorClass);
    expect(error.statusCode).toBe(status);
    expect(error.message).toBe("nope");
  });

  it("keeps the server's field error on a connection 422", async () => {
    routes["POST /api/v1/connectors/sharepoint_onprem/connections"] = [
      422,
      { error: "Missing required field: endpoint" },
    ];

    const error = await client()
      .connectors.createConnection("sharepoint_onprem", { config: {} })
      .catch((e) => e);

    expect(error).toBeInstanceOf(ValidationError);
    expect(error.statusCode).toBe(422);
    expect(error.message).toBe("Missing required field: endpoint");
    expect(error.connectionId).toBeUndefined();
  });

  it("keeps connection_id when create conflicts", async () => {
    routes["POST /api/v1/connectors/installed_demo/connections"] = [
      409,
      { error: "A installed_demo connection already exists", connection_id: "first" },
    ];

    const error = await client()
      .connectors.createConnection("installed_demo", { config: { endpoint: "https://intranet" } })
      .catch((caught) => caught);

    expect(error).toBeInstanceOf(OpenRAGError);
    expect(error.statusCode).toBe(409);
    expect(error.connectionId).toBe("first");
    expect(error.message).toBe("A installed_demo connection already exists");
  });
});

describe("connectors.wait", () => {
  it("waits on every task in order", async () => {
    routes["GET /api/v1/tasks/t1"] = [200, { task_id: "t1", status: "completed" }];
    routes["GET /api/v1/tasks/t2"] = [200, { task_id: "t2", status: "failed" }];

    const statuses = await client().connectors.wait(
      { status: "sync_started", task_ids: ["t1", "t2"] },
      { pollInterval: 0 }
    );

    expect(statuses.map((s) => s.status)).toEqual(["completed", "failed"]);
  });

  it("times out across all tasks", async () => {
    routes["GET /api/v1/tasks/t1"] = [200, { task_id: "t1", status: "running" }];

    await expect(
      client().connectors.wait(
        { status: "sync_started", task_ids: ["t1", "t2"] },
        { pollInterval: 0.01, timeout: 0.03 }
      )
    ).rejects.toThrow("did not complete");
  });
});

describe("connector connections", () => {
  it("creates, updates and tests through the connection routes", async () => {
    const base = "/api/v1/connectors/sharepoint_onprem/connections";
    routes[`POST ${base}`] = [201, { connection_id: "c1", status: "connected" }];
    routes[`PATCH ${base}/c1`] = [200, { connection_id: "c1", status: "connected" }];
    routes[`POST ${base}/test`] = [200, { status: "ok" }];
    const config = { endpoint: "https://intranet", username: "u", password: "p" };

    const c = client();
    const created = await c.connectors.createConnection("sharepoint_onprem", { config, name: "Intranet" });
    await c.connectors.updateConnection("sharepoint_onprem", "c1", { name: "Renamed" });
    const checked = await c.connectors.testConnection("sharepoint_onprem", { connectionId: "c1" });

    expect(created.connection_id).toBe("c1");
    expect(checked.status).toBe("ok");
    expect(calls.map((call) => call.body)).toEqual([
      { config, name: "Intranet" },
      { name: "Renamed" },
      { config: {}, connection_id: "c1" },
    ]);
  });

  it("escapes path segments", async () => {
    routes["PATCH /api/v1/connectors/a%2Fb/connections/c%2F1"] = [404, { error: "x" }];

    await expect(
      client().connectors.updateConnection("a/b", "c/1", { name: "n" })
    ).rejects.toBeInstanceOf(NotFoundError);
  });
});
