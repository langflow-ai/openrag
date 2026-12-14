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
});
