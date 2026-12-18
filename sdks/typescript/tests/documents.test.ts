/**
 * Offline tests for documents.ingest() request encoding.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  NotFoundError,
  OpenRAGClient,
  OpenRAGError,
  ValidationError,
  type IngestResponse,
} from "../src";

function stubFetch(status = 202, payload: unknown = { task_id: "task-1" }) {
  const fetchMock = vi.fn(
    async (_url: string, _init: RequestInit) =>
      new Response(JSON.stringify(payload), {
        status,
        headers: { "Content-Type": "application/json" },
      })
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function sentForm(fetchMock: ReturnType<typeof stubFetch>): FormData {
  return fetchMock.mock.calls[0][1].body as FormData;
}

const client = () =>
  new OpenRAGClient({ apiKey: "orag_test", baseUrl: "http://openrag.test" });

describe("documents.ingest filterIds", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends filterIds as a repeated filter_ids form field", async () => {
    const fetchMock = stubFetch(202, {
      task_id: "task-1",
      filename: "doc.md",
      filter_ids: ["f1", "f2"],
    });

    const result = (await client().documents.ingest({
      file: new Blob(["hello"]),
      filename: "doc.md",
      filterIds: ["f1", "f2"],
      wait: false,
    })) as IngestResponse;

    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://openrag.test/api/v1/documents/ingest"
    );
    const form = sentForm(fetchMock);
    expect(form.getAll("filter_ids")).toEqual(["f1", "f2"]);
    expect((form.get("file") as File).name).toBe("doc.md");
    expect(result.filter_ids).toEqual(["f1", "f2"]);
  });

  it.each([undefined, []])(
    "omits filter_ids when filterIds is %j",
    async (filterIds) => {
      const fetchMock = stubFetch();

      const result = (await client().documents.ingest({
        file: new Blob(["hello"]),
        filename: "doc.md",
        filterIds,
        wait: false,
      })) as IngestResponse;

      expect(sentForm(fetchMock).has("filter_ids")).toBe(false);
      expect(result.filter_ids).toEqual([]);
    }
  );

  it.each([
    [404, NotFoundError],
    [400, ValidationError],
  ])("raises when the server rejects a filter (%i)", async (status, error) => {
    stubFetch(status, { error: "rejected" });

    await expect(
      client().documents.ingest({
        file: new Blob(["hello"]),
        filename: "doc.md",
        filterIds: ["missing"],
        wait: false,
      })
    ).rejects.toBeInstanceOf(error);
  });

  it("rejects a completed task whose filters were not applied", async () => {
    stubFetch(200, {
      task_id: "task-1",
      status: "completed",
      filters_applied: false,
      files: {},
    });

    await expect(client().documents.waitForTask("task-1", 0.01, 1)).rejects.toBeInstanceOf(
      OpenRAGError
    );
  });
});
