import assert from "node:assert/strict";
import { describe, it } from "vitest";
import providerErrorContentCases from "../../tests/fixtures/provider_error_content_cases.json";
import {
  dedupeConsecutiveErrorMessages,
  extractStreamProviderError,
  formatProviderErrorMessage,
  looksLikeProviderErrorContent,
} from "./chat-stream-errors";

describe("extractStreamProviderError", () => {
  it("returns null for non-error chunks", () => {
    assert.equal(extractStreamProviderError({ status: "ok" }), null);
    assert.equal(extractStreamProviderError(null), null);
  });

  it("reads error.message from failed provider chunks", () => {
    assert.equal(
      extractStreamProviderError({
        status: "failed",
        finish_reason: "error",
        error: {
          message:
            "Rate limit exceeded for watsonx.ai. Please try again later.",
        },
      }),
      "Rate limit exceeded for watsonx.ai. Please try again later.",
    );
  });

  it("reads string error and top-level message fallbacks", () => {
    assert.equal(
      extractStreamProviderError({
        status: "failed",
        error: "Invalid API key for Anthropic.",
      }),
      "Invalid API key for Anthropic.",
    );
    assert.equal(
      extractStreamProviderError({
        finish_reason: "error",
        message: "Permission denied: model access not authorized.",
      }),
      "Permission denied: model access not authorized.",
    );
  });

  it("returns null when the error chunk has no message", () => {
    assert.equal(extractStreamProviderError({ status: "failed" }), null);
    assert.equal(extractStreamProviderError({ finish_reason: "error" }), null);
  });

  it("strips embedded JSON from provider error chunks", () => {
    assert.equal(
      extractStreamProviderError({
        status: "failed",
        error: {
          message:
            'Failed to authenticate with IBM Watson: {"errorCode":"BXNIM0415E","errorMessage":"Provided API key could not be found."}',
        },
      }),
      "Provided API key is Invalid.",
    );
  });
});

describe("looksLikeProviderErrorContent", () => {
  it.each(providerErrorContentCases)("classifies shared case: $text", ({
    text,
    expected,
  }) => {
    assert.equal(looksLikeProviderErrorContent(text), expected);
  });

  it("limits ambiguous rate-limit matches to 300 trimmed characters", () => {
    const prefix = "Rate limit headers ";
    assert.equal(
      looksLikeProviderErrorContent(
        `  ${prefix}${"a".repeat(300 - prefix.length)}  `,
      ),
      true,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        `${prefix}${"a".repeat(301 - prefix.length)}`,
      ),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        `${prefix}${"😀".repeat(300 - prefix.length)}`,
      ),
      true,
    );
    assert.equal(
      looksLikeProviderErrorContent(`${"a".repeat(301)} HTTP 429: rate limit`),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(`${"a".repeat(301)} Error: rate limit`),
      true,
    );
  });

  it("detects watsonx credential dumps streamed as assistant text", () => {
    assert.equal(
      looksLikeProviderErrorContent(
        'Failed to initialize IBM WatsonX embedding model: Error: {"errorCode":"BXNIM0415E","errorMessage":"Provided API key could not be found."} An error occurred while generating a response.',
      ),
      true,
    );
  });

  it("detects permission-denied style provider errors", () => {
    assert.equal(
      looksLikeProviderErrorContent(
        "Permission denied: model access not authorized.",
      ),
      true,
    );
  });

  it("does not flag ordinary replies", () => {
    assert.equal(
      looksLikeProviderErrorContent("OpenRAG uses Langflow and OpenSearch."),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "The docs explain unauthorized access patterns and when permission denied responses appear.",
      ),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "Unauthorized absence may be treated as disciplinary.",
      ),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "Unauthorized access to payroll records is prohibited.",
      ),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "Key features of the MCP Gateway include centralized control for authentication, authorization, routing, rate limiting, and quotas.",
      ),
      false,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "Minimum responsibilities include routing, health checks, rate limits, and audit trails.",
      ),
      false,
    );
  });

  it("recognizes error-shaped rate limit messages", () => {
    assert.equal(
      looksLikeProviderErrorContent("Rate limit exceeded, retry in 30s."),
      true,
    );
    assert.equal(looksLikeProviderErrorContent("HTTP 429: rate limit"), true);
    assert.equal(
      looksLikeProviderErrorContent("OpenAI rate limit reached."),
      true,
    );
    assert.equal(
      looksLikeProviderErrorContent("rate limit: too many requests"),
      true,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "Error from provider: You have exceeded your rate limit. Please try again later.",
      ),
      true,
    );
    assert.equal(
      looksLikeProviderErrorContent(
        "Error from provider: You have exceeded your rate limit. Please try again later. Check your plan and billing details for more information about your current usage quota, per-minute token limits, and request concurrency caps. Retry after waiting for the reset window to elapse, or contact your workspace administrator to request a higher allocation for this deployment.",
      ),
      true,
    );
  });

  it("recognizes error-shaped unauthorized messages", () => {
    assert.equal(looksLikeProviderErrorContent("Unauthorized"), true);
    assert.equal(looksLikeProviderErrorContent("HTTP 401: Unauthorized"), true);
    assert.equal(looksLikeProviderErrorContent("Error: unauthorized"), true);
    assert.equal(
      looksLikeProviderErrorContent("Unauthorized: Access token is expired"),
      true,
    );
  });

  it("flags IBM disabled API key messages", () => {
    assert.equal(
      looksLikeProviderErrorContent("Provided API key is disabled."),
      true,
    );
  });

  /** Recognize relayed SDK dictionaries as errors even without credential markers. */
  it("detects an OpenAI SDK error printed as a Python dict", () => {
    assert.equal(
      looksLikeProviderErrorContent(
        `Error code: 400 - {'error': {'message': "This model's maximum context length is 512 tokens.", 'code': 'context_length_exceeded'}}`,
      ),
      true,
    );
  });

  /** Allow ordinary assistant replies to contain dictionary examples. */
  it("does not flag a reply that shows a dict with no error key", () => {
    assert.equal(
      looksLikeProviderErrorContent(
        "Send {'message': 'hello', 'user': 'ana'} as the request body.",
      ),
      false,
    );
  });

  it("flags the exact generic stream fallback message", () => {
    assert.equal(
      looksLikeProviderErrorContent(
        "An error occurred while generating a response.",
      ),
      true,
    );
  });
});

const BENIGN_ERROR_KEY_TEXTS: string[] = [
  "Error code: 400 - {'message': \"see Error code: 500 - {'error': 'x'}\"}",
  'Error code: 400 - {"message": "see Error code: 500 - {\\"error\\": \\"x\\"}"}',
  "Error code: 400 - {'message': 'quoted Error code: 500 - {', 'note': 'x'}",
  '{"error": {"message": "x", "provider": "openai"}}',
  JSON.stringify({
    errors: Array.from({ length: 200_000 }, () => ({ code: "x" })),
  }),
  "Error code: 400 - {'a ".repeat(378),
  '{"error": {"code": "not_found_example"}}',
  '{"error": "not found"}',
  '{"error": {"code": "not_found_example"}}',
  '{"error": "not found"}',
  "Example: {'error': 'not found'}",
  'Example: {"error": "not found"}',
  '```json\n{"error": "not found"}\n```',
  "```python\nresp = {'error': 'not found'}\n```",
  "Example: {'message': 'error'}",
  "Error code: 400 - {'message': 'error'}",
  "Error code: 400 - {'error'}",
  "Error code: 40 - {'error': 'x'}",
  "Error code: 4000 - {'error': 'x'}",
  "Error code: 400; example: {'error': 'not found'}",
  "Example: {'error': 'not found'}; Error code: 400 - {'message': 'hello'}",
  "SDK shape: Error code: 400 - {'message': 'hello'}.\nApplication example: {'error': 'not found'}",
  "Error code: 400 - {'message': \"see 'error': for details\"}",
  "Error code: 400 - {\"error': 'x'}",
];
const SDK_ERROR_TEXTS: string[] = [
  "Error code: 400 - {'message': \"see Error code: 500 - {\", 'error': 'x'}",
  "Error code: 400 - {'message': 'unfinished Error code: 500 - {'error': {'message': 'x'}}",
  "Error code: 400 - {'a Error code: 500 - {'error': 'x'}",
  // The gateway's `_error_frame`, relayed as plain text or as the raw SSE line.
  '{"error": {"message": "boom", "type": "api_error", "code": "upstream_error", "provider": "openai", "model": "gpt-4o"}}',
  'data: {"error": {"message": "boom", "type": "api_error", "code": "upstream_error", "provider": "openai", "model": "gpt-4o"}}\n\n',
  '{"error": {"message": "x", "type": "other", "code": "upstream_auth_error"}}',
  // A large errors array with a recognized entry at the end must not overflow the call stack.
  JSON.stringify({
    errors: [
      ...Array.from({ length: 200_000 }, () => ({ code: "x" })),
      { code: "model_not_found" },
    ],
  }),
  // Hundreds of unfinished candidates must not hide the real error that follows.
  `${"Error code: 400 - {'a ".repeat(378)}Error code: 500 - {'error': {'message': 'Bad request'}}`,
  '{"error": {"message": "We could not parse the JSON body of your request", "type": "invalid_request_error", "code": null}}',
  '{"error": {"message": "Too many requests", "type": "rate_limit_error", "code": null}}',
  // Two short unterminated candidates must not exhaust the scan budget before the real error.
  "Error code: 400 - {\"message\": \"unfinished\nError code: 400 - {'message': 'unfinished\nError code: 500 - {'error': {'message': 'Bad request'}}",
  'Error code: 400 - {\'message\': \'unfinished\nError code: 500 - {"error":{"message":"Bad request"}}',
  'Error code: 400-{"error": {"message": "x"}}',
  '{"error": {"code": "context_length_exceeded"}}',
  '{"errors": [{"code": "model_not_found", "message": "x"}]}',
  "Error code: 400 - {} Error code: 400 - {'error': 'x'}",
  "Error code: 400 - {'error': {'message': 'Bad request'}}",
  "Error building Component Agent: Error code: 400 - {'error': {'message': 'Bad request'}}",
  'Error code: 400 - {"error": {"message": "Bad request"}}',
  "ERROR CODE: 400 - {'error': 'x'}",
  "error code: 429 {'error': 'x'}",
  "Error code:\n 400 -\n {'error': 'x'}",
  "Error code: 400 - {'message': 'x', 'error': 'y'}",
  "Error code: 400 - {'errors': [{'message': 'x'}]}",
  "Error code: 400 - {'errorMessage': 'x'}",
  "Error code: 400 - {'errorCode': 'x'}",
];

describe("looksLikeProviderErrorContent error-key rule", () => {
  it.each(BENIGN_ERROR_KEY_TEXTS)("ignores bare error keys: %j", (text) => {
    assert.equal(looksLikeProviderErrorContent(text), false);
  });

  it.each(SDK_ERROR_TEXTS)("flags SDK error bodies: %j", (text) => {
    assert.equal(looksLikeProviderErrorContent(text), true);
  });
});

describe("dedupeConsecutiveErrorMessages", () => {
  it("collapses repeated identical assistant errors", () => {
    const err = {
      role: "assistant",
      content: "Provided API key could not be found.",
      error: true,
    };
    assert.deepEqual(
      dedupeConsecutiveErrorMessages([
        { role: "user", content: "hello" },
        err,
        { ...err },
        { ...err },
      ]),
      [{ role: "user", content: "hello" }, err],
    );
  });

  it("keeps identical unflagged benign replies containing an error key", () => {
    const reply = {
      role: "assistant",
      content: "Example: {'error': 'not found'}",
    };
    assert.deepEqual(dedupeConsecutiveErrorMessages([reply, { ...reply }]), [
      reply,
      reply,
    ]);
  });
});

describe("formatProviderErrorMessage", () => {
  it("extracts OpenAI-style embedded JSON", () => {
    assert.equal(
      formatProviderErrorMessage(
        'Provider request failed: {"error":{"message":"Incorrect API key provided","type":"invalid_request_error"}}',
      ),
      "Incorrect API key provided",
    );
  });

  it("strips embedded JSON even with trailing text", () => {
    assert.equal(
      formatProviderErrorMessage(
        'Failed to authenticate. Error: {"errorCode":"BXNIM0415E","errorMessage":"Provided API key could not be found."} trailing junk',
      ),
      "Provided API key is Invalid.",
    );
  });

  it("keeps a readable prefix when JSON is truncated", () => {
    assert.equal(
      formatProviderErrorMessage("Invalid API key {not-valid-json"),
      "Invalid API key",
    );
  });

  it("strips Error <label>: wrappers and prefers nested JSON messages", () => {
    assert.equal(
      formatProviderErrorMessage(
        "Error running graph: Error building Component Language Model: Rate limit exceeded",
      ),
      "Rate limit exceeded",
    );
    assert.equal(
      formatProviderErrorMessage(
        'Error running graph: Error building Component Embedding Model: Failed to authenticate. Error: {"errorCode":"BXNIM0420E","errorMessage":"Provided API key is disabled."}',
      ),
      "Provided API key is disabled.",
    );
    assert.equal(formatProviderErrorMessage("Error: boom"), "Error: boom");
  });

  it("keeps the whole string when the prefix is only a syntactic fragment", () => {
    const body =
      '{"took":2719,"timed_out":false,"total":300,"updated":19,' +
      '"version_conflicts":1,"failures":[{"index":"documents","id":"20",' +
      '"cause":{"type":"version_conflict_engine_exception"}}]}';
    const raw = `ConflictError(409, '${body}')`;
    assert.equal(formatProviderErrorMessage(raw), raw);
  });

  it("still keeps a readable prefix that is a real sentence", () => {
    assert.equal(
      formatProviderErrorMessage("Invalid API key {not-valid-json"),
      "Invalid API key",
    );
  });

  // The OpenAI SDK prints the body as a Python dict, which is how a gateway
  // error reads once Langflow relays it. It used to collapse to "400 -".
  const overflow =
    "watsonx/intfloat/multilingual-e5-large: Invalid input argument for Model " +
    "'intfloat/multilingual-e5-large': This model's maximum context length is 512 " +
    "tokens. However, you requested 548 tokens in the input for embedding generation.";

  /** Preserve the provider's diagnosis through SDK and Langflow wrappers. */
  it("reads the message out of an OpenAI SDK error printed as a Python dict", () => {
    assert.equal(
      formatProviderErrorMessage(
        `Error code: 400 - {'error': {'message': "${overflow}", 'type': 'invalid_request_error', 'code': 'context_length_exceeded'}}`,
      ),
      overflow,
    );
    assert.equal(
      formatProviderErrorMessage(
        `Error building Component OpenSearch: \n\nError code: 400 - {'error': {'message': "${overflow}", 'type': 'invalid_request_error'}}`,
      ),
      overflow,
    );
  });

  /** Restore escaped apostrophes without losing embedded double quotes. */
  it("unescapes a single-quoted Python message", () => {
    assert.equal(
      formatProviderErrorMessage(
        "Error code: 404 - {'error': {'message': 'The model `x` doesn\\'t exist, said \"the API\"', 'type': 'api_error'}}",
      ),
      'The model `x` doesn\'t exist, said "the API"',
    );
  });

  /** Keep an unreadable payload rather than reducing it to a bare status code. */
  it("keeps the whole string when the prefix is only a status code", () => {
    const raw = "Error code: 502 - {'error': <object at 0x1>}";
    assert.equal(
      formatProviderErrorMessage(raw),
      "502 - {'error': <object at 0x1>}",
    );
  });

  /** Leave prose mentioning a message field intact when it is not an error object. */
  it("does not read a message out of prose that merely mentions one", () => {
    const raw = "The reply had 'message': 'hello' in it";
    assert.equal(formatProviderErrorMessage(raw), raw);
  });
});
