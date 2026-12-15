import assert from "node:assert/strict";
import { describe, it } from "vitest";
import type { FunctionCall } from "@/app/chat/_types/types";
import { parseRealtimeChunk } from "./chat-stream-parsers";

function run(chunks: unknown[]): FunctionCall[] {
  const calls: FunctionCall[] = [];
  const content = { value: "" };
  const usage = { value: undefined };
  for (const chunk of chunks) parseRealtimeChunk(chunk, content, calls, usage);
  return calls;
}

const added = (id: string) => ({
  type: "response.output_item.added",
  item: { type: "function_call", id, name: "search_documents" },
});
const done = (id: string, results: unknown[]) => ({
  type: "response.output_item.done",
  item: {
    type: "function_call",
    id,
    name: "search_documents",
    status: "completed",
    results,
  },
});

describe("parseRealtimeChunk repeated tool calls", () => {
  it("keeps each result on its own call when the same tool runs twice", () => {
    const calls = run([
      added("call-1"),
      added("call-2"),
      done("call-1", [{ text: "first" }]),
      done("call-2", [{ text: "second" }]),
    ]);

    assert.equal(calls.length, 2);
    assert.deepEqual(calls[0].result, [{ text: "first" }]);
    assert.deepEqual(calls[1].result, [{ text: "second" }]);
    assert.ok(calls.every((c) => c.status === "completed"));
  });

  it("keeps results on the right call when the second call finishes first", () => {
    const calls = run([
      added("call-1"),
      added("call-2"),
      done("call-2", [{ text: "second" }]),
      done("call-1", [{ text: "first" }]),
    ]);

    assert.deepEqual(
      calls.map((c) => c.id),
      ["call-1", "call-2"],
    );
    assert.deepEqual(calls[0].result, [{ text: "first" }]);
    assert.deepEqual(calls[1].result, [{ text: "second" }]);
  });

  it("falls back to a pending call with the same name when ids are unknown", () => {
    const calls = run([
      added("call-1"),
      done("call-1", [{ text: "first" }]),
      added("call-2"),
      done("call-2", [{ text: "second" }]),
    ]);

    assert.deepEqual(calls[0].result, [{ text: "first" }]);
    assert.deepEqual(calls[1].result, [{ text: "second" }]);
  });

  it("falls back to any call with the same name when no id or pending call matches", () => {
    const calls = run([
      added("call-1"),
      done("call-1", [{ text: "first" }]),
      // Unknown id and no pending call left: matches the completed one by name.
      done("call-9", [{ text: "late" }]),
    ]);

    assert.equal(calls.length, 1);
    assert.equal(calls[0].id, "call-9");
    assert.deepEqual(calls[0].result, [{ text: "late" }]);
  });
});

describe("parseRealtimeChunk repeated *_call items", () => {
  const callAdded = (id: string) => ({
    type: "response.output_item.added",
    item: { type: "web_search_call", id },
  });
  const callDone = (id: string, results: unknown[]) => ({
    type: "response.output_item.done",
    item: { type: "web_search_call", id, status: "completed", results },
  });

  it("matches by id so each call keeps its own result", () => {
    const calls = run([
      callAdded("ws-1"),
      callAdded("ws-2"),
      callDone("ws-1", [{ text: "first" }]),
      callDone("ws-2", [{ text: "second" }]),
    ]);

    assert.equal(calls.length, 2);
    assert.deepEqual(calls[0].result, [{ text: "first" }]);
    assert.deepEqual(calls[1].result, [{ text: "second" }]);
  });

  it("keeps results on the right call when the second call finishes first", () => {
    const calls = run([
      callAdded("ws-1"),
      callAdded("ws-2"),
      callDone("ws-2", [{ text: "second" }]),
      callDone("ws-1", [{ text: "first" }]),
    ]);

    assert.deepEqual(
      calls.map((c) => c.id),
      ["ws-1", "ws-2"],
    );
    assert.deepEqual(calls[0].result, [{ text: "first" }]);
    assert.deepEqual(calls[1].result, [{ text: "second" }]);
  });

  it("prefers a pending call over a completed one when ids differ", () => {
    const calls = run([
      callAdded("ws-1"),
      callDone("ws-1", [{ text: "first" }]),
      callAdded("ws-2"),
      // Unknown id: should land on the pending ws-2 call, not the finished ws-1.
      callDone("ws-x", [{ text: "second" }]),
    ]);

    assert.equal(calls.length, 2);
    assert.deepEqual(calls[0].result, [{ text: "first" }]);
    assert.deepEqual(calls[1].result, [{ text: "second" }]);
  });

  it("falls back to a completed call with the same name when none is pending", () => {
    const calls = run([
      callAdded("ws-1"),
      callDone("ws-1", [{ text: "first" }]),
      callDone("ws-9", [{ text: "late" }]),
    ]);

    assert.equal(calls.length, 1);
    assert.equal(calls[0].id, "ws-9");
  });
});
