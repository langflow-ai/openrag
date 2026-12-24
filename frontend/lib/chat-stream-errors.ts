/**
 * Extract / sanitize provider stream errors for chat display.
 */

/**
 * Peel leading "Error <label>:" wrappers (Langflow graph/component noise, etc.).
 * Requires a label after "Error" so bare "Error: …" messages are preserved.
 */
const ERROR_LABEL_PREFIX = /^Error\s+\S[^:]*:\s*/i;

function stripErrorLabelPrefixes(text: string): string {
  let cleaned = text.trim();
  while (true) {
    const updated = cleaned.replace(ERROR_LABEL_PREFIX, "").trim();
    if (updated === cleaned) {
      return cleaned;
    }
    cleaned = updated;
  }
}

/**
 * The OpenAI SDK prints an error body as a Python dict —
 * `Error code: 400 - {'error': {'message': "...", ...}}` — which JSON.parse
 * rejects. That is the shape a gateway error has once Langflow relays it.
 * Mirrors _load_error_body in src/api/provider_validation.py.
 */
const PYTHON_DICT_MESSAGE =
  /^\s*\{[\s\S]*?'message':\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')/;

/** Extract a nonempty SDK dictionary message and unescape its quotes and backslashes. */
function tryParsePythonDictMessage(text: string): string | null {
  const match = PYTHON_DICT_MESSAGE.exec(text);
  const message = (match?.[1] ?? match?.[2])?.replace(/\\(['"\\])/g, "$1");
  return message?.trim() ? message : null;
}

/** Read a provider message from JSON, falling back to the SDK's Python dictionary form. */
function tryParseJsonMessage(text: string): string | null {
  try {
    const data = JSON.parse(text) as Record<string, unknown>;
    if (!data || typeof data !== "object") {
      return null;
    }

    const errors = data.errors;
    if (Array.isArray(errors) && errors[0] && typeof errors[0] === "object") {
      const first = errors[0] as { message?: unknown; code?: unknown };
      if (typeof first.message === "string" && first.message.trim()) {
        return first.message;
      }
      if (typeof first.code === "string" && first.code.trim()) {
        return `Error: ${first.code}`;
      }
    }

    const errorObj = data.error;
    if (errorObj && typeof errorObj === "object") {
      const message = (errorObj as { message?: unknown }).message;
      if (typeof message === "string" && message.trim()) {
        return message;
      }
    }

    if (typeof data.message === "string" && data.message.trim()) {
      return data.message;
    }
    if (typeof data.errorMessage === "string" && data.errorMessage.trim()) {
      return data.errorMessage;
    }
    if (typeof data.detail === "string" && data.detail.trim()) {
      return data.detail;
    }
  } catch {
    return tryParsePythonDictMessage(text);
  }
  return null;
}

/** Return the first balanced object, ignoring braces inside either style of quoted string. */
function extractBalancedJsonObject(text: string): string | null {
  const start = text.indexOf("{");
  if (start < 0) {
    return null;
  }
  let depth = 0;
  // Either quote opens a string: a Python dict repr uses `'` where it can.
  let quote = "";
  let escaped = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (quote) {
      if (escaped) {
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (ch === quote) {
        quote = "";
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === "{") {
      depth += 1;
    } else if (ch === "}") {
      depth -= 1;
      if (depth === 0) {
        return text.slice(start, i + 1);
      }
    }
  }
  return null;
}

/**
 * OpenAI SDK error prefix leading directly into the body object (matched on lowercased
 * text). `\s*(?:-\s*)?` rather than `\s*-?\s*` so two whitespace runs never compete.
 */
const SDK_ERROR_PREFIX = /\berror code:\s*[0-9]{3}\s*(?:-\s*)?\{/g;
const ERROR_OBJECT_KEYS = new Set([
  "error",
  "errormessage",
  "errorcode",
  "errors",
]);
/** Longest object scanned per SDK prefix, so an unterminated one cannot hide a later error. */
const SDK_OBJECT_SCAN_WINDOW = 8192;
/**
 * Codes and types marking a raw `{"error": {"code": ...}}` envelope as a failure: the
 * providers' own and the OpenRAG gateway's (`api_error` plus the `upstream_*` codes of
 * `_classify_upstream_failure`). A bare key is not enough.
 */
const PROVIDER_ERROR_ENVELOPE_CODES = new Set([
  "context_length_exceeded",
  "invalid_api_key",
  "insufficient_quota",
  "rate_limit_exceeded",
  "model_not_found",
  "authentication_error",
  "invalid_request_error",
  "rate_limit_error",
  "api_error",
  "upstream_error",
  "upstream_unreachable",
  "upstream_auth_error",
  "upstream_timeout",
  "upstream_unavailable",
  "upstream_invalid_request",
]);

/**
 * Scan the object opening at `start` once. A key is a whole quoted string followed
 * by `:`, so `'error':` inside a quoted value does not count. Returns whether an
 * error key was found, where to resume, and the work done (charged to the caller's
 * budget, which keeps total work linear).
 *
 * A finished object resumes just after its closing brace, and an SDK prefix inside it
 * (in a quoted value, say) is part of the object, not a candidate of its own. Quote and
 * escape state is tracked through the whole object. A prefix met on the way is
 * remembered and used only if the object turns out to be incomplete: at a prefix
 * outside any quote (the object cannot continue past it), or at the end of the bounded
 * window or text. The scan then resumes at the first remembered prefix, so a later SDK
 * error is still found; with none it resumes at the window end.
 */
function scanSdkObjectForErrorKey(
  lowered: string,
  start: number,
): { found: boolean; resume: number; scanned: number } {
  let depth = 0;
  let quote = "";
  let escaped = false;
  let tokenStart = 0;
  const n = lowered.length;
  const limit = Math.min(n, start + SDK_OBJECT_SCAN_WINDOW);
  // Prefix lookups see only the window, so one scan never searches past it.
  const view = lowered.slice(0, limit);
  const prefixAfter = (from: number): number => {
    SDK_ERROR_PREFIX.lastIndex = from;
    const match = SDK_ERROR_PREFIX.exec(view);
    return match ? match.index : n;
  };
  let nextPrefix = prefixAfter(start + 1);
  let firstPrefix = -1;
  for (let i = start; i < limit; i++) {
    if (i === nextPrefix) {
      if (firstPrefix < 0) {
        firstPrefix = i;
      }
      if (!quote) {
        return { found: false, resume: firstPrefix, scanned: i - start };
      }
      nextPrefix = prefixAfter(i + 1);
    }
    const ch = lowered[i];
    if (quote) {
      if (escaped) {
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (ch === quote) {
        quote = "";
        if (ERROR_OBJECT_KEYS.has(lowered.slice(tokenStart, i))) {
          let j = i + 1;
          while (j < n && /\s/.test(lowered[j])) {
            j += 1;
          }
          if (lowered[j] === ":") {
            return { found: true, resume: n, scanned: i + 1 - start };
          }
        }
      }
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      tokenStart = i + 1;
    } else if (ch === "{") {
      depth += 1;
    } else if (ch === "}") {
      depth -= 1;
      if (depth === 0) {
        return { found: false, resume: i + 1, scanned: i + 1 - start };
      }
    }
  }
  return {
    found: false,
    resume: firstPrefix >= 0 ? firstPrefix : limit,
    scanned: limit - start,
  };
}

function hasSdkErrorBody(lowered: string): boolean {
  let pos = 0;
  // Total work stays linear even when every candidate is unterminated.
  let budget = 4 * lowered.length + SDK_OBJECT_SCAN_WINDOW;
  while (pos < lowered.length && budget > 0) {
    SDK_ERROR_PREFIX.lastIndex = pos;
    const prefix = SDK_ERROR_PREFIX.exec(lowered);
    if (!prefix) {
      return false;
    }
    const start = prefix.index + prefix[0].length - 1;
    const { found, resume, scanned } = scanSdkObjectForErrorKey(lowered, start);
    if (found) {
      return true;
    }
    budget -= scanned;
    pos = resume;
  }
  return false;
}

/** True when `entry` is an error object whose `code` or `type` is a known failure code. */
function isKnownProviderErrorEntry(entry: unknown): boolean {
  if (!entry || typeof entry !== "object") {
    return false;
  }
  return ["code", "type"].some((field) => {
    const value = (entry as Record<string, unknown>)[field];
    return (
      typeof value === "string" &&
      PROVIDER_ERROR_ENVELOPE_CODES.has(value.toLowerCase())
    );
  });
}

/**
 * True when the whole reply is a JSON error envelope carrying a known provider code.
 * The gateway's SSE error frame (`data: {...}`) counts too: Langflow can relay it as text.
 */
function isProviderErrorEnvelope(content: string): boolean {
  const body = content.replace(/^data:\s*/, "");
  if (!body.startsWith("{")) {
    return false;
  }
  let data: unknown;
  try {
    data = JSON.parse(body);
  } catch {
    return false;
  }
  if (!data || typeof data !== "object") {
    return false;
  }
  const { error, errors } = data as { error?: unknown; errors?: unknown };
  // Inspect `errors` in place: spreading a huge array into a call overflows the
  // engine's argument limit and would throw during classification.
  return (
    isKnownProviderErrorEntry(error) ||
    (Array.isArray(errors) && errors.some(isKnownProviderErrorEntry))
  );
}

/**
 * True when assistant text looks like a provider/auth failure rather than a reply.
 * Marker list aligned with src/api/provider_validation.py (_PROVIDER_ERROR_CONTENT_MARKERS).
 * Ambiguous phrases use tighter patterns so ordinary assistant prose is not flagged.
 */
export function looksLikeProviderErrorContent(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed) {
    return false;
  }
  if (trimmed.startsWith("Error:")) {
    return true;
  }
  const lowered = trimmed.toLowerCase().replace(/\.$/, "");
  if (
    lowered === "an unknown error occurred" ||
    lowered === "an error occurred while generating a response" ||
    lowered === "unknown error occurred" ||
    lowered === "something went wrong"
  ) {
    return true;
  }
  const markers = [
    "incorrect api key",
    "invalid api key",
    "invalid_api_key",
    "api key could not be found",
    "api key is invalid",
    "api key has been revoked",
    "api key revoked",
    "revoked api key",
    "provided api key could not be found",
    // IBM IAM: key still exists but is toggled off (vs deleted/not found).
    "api key is disabled",
    "api key disabled",
    "authentication_error",
    "failed to authenticate",
    "invalid x-api-key",
    "authentication failed",
    "invalid credentials",
    "could not authenticate",
    "rate_limit",
    "provider request failed",
    "insufficient_quota",
  ];
  if (markers.some((marker) => lowered.includes(marker))) {
    return true;
  }
  // Tighter matches for phrases that also appear in ordinary explanations.
  if (
    /(?:\berror\b[:\s]*|\b(?:401|403)\b[:\s]*)unauthorized\b|^\s*unauthorized\s*(?:[.!]?\s*$|:)/.test(
      lowered,
    ) ||
    /\berror\b[:\s]*(?:rate limit(?:ed)?|too many requests)\b|^error from provider:.*\brate limit(?:ed)?\b|\b(?:(?:would\s+)?exceed|exceeded|hit|reached)\s+(?:(?:your|its|the|call|api|request|token|tokens|per-minute|per-second|per-day|minute|second|daily|monthly|hourly|input|output|organization(?:'s)?|org(?:'s)?|workspace|account|model|current)\s+)*rate limit\b/.test(
      lowered,
    ) ||
    (trimmed.length <= 600 &&
      Array.from(trimmed).length <= 300 &&
      /(?:\brate limited\b|^too many requests\b|^rate limit\b|\brate limit(?:ed)?\s+(?:exceeded|reached|hit)\b|\brate limit\s*:|\b429\b[:\s]*(?:rate limit(?:ed)?|too many requests)\b)/.test(
        lowered,
      )) ||
    /(?:^|\berror\b[:\s]*)permission denied\b/.test(lowered) ||
    /\bpermission denied\s*:/.test(lowered) ||
    /(?:^|\berror\b[:\s]*)quota exceeded\b/.test(lowered) ||
    /\bquota exceeded\s*:/.test(lowered)
  ) {
    return true;
  }
  // Ordinary assistant replies can contain error keys (examples, docs), so a
  // bare key is insufficient: require the OpenAI SDK's `Error code: NNN - {`
  // prefix and a quoted error key inside that object.
  if (hasSdkErrorBody(lowered) || isProviderErrorEnvelope(trimmed)) {
    return true;
  }
  return false;
}

/** Rewrite provider-specific messages into clearer user-facing copy. */
function humanizeProviderErrorMessage(message: string): string {
  // IBM IAM returns "could not be found" for invalid/unknown keys.
  if (message.toLowerCase().includes("api key could not be found")) {
    return "Provided API key is Invalid.";
  }
  return message;
}

/**
 * A prefix ending on an unclosed delimiter is a syntactic fragment, not a message.
 * `ConflictError(409, '` is the whole of what precedes the JSON in an opensearch-py
 * transport error, and the payload after that quote is the entire diagnosis — so
 * keeping only the prefix discards everything useful. A real prefix ("Invalid API
 * key {...") ends on a word character and is still preferred.
 *
 * Nor is a prefix with no words in it: `Error code: 502 - {...}` leaves "502 -",
 * which names no cause at all.
 */
const SYNTACTIC_FRAGMENT_TAIL = /[([{'"`,=:]$/;

/** Require a letter and a complete ending before using a prefix as an error message. */
function isReadablePrefix(prefix: string): boolean {
  return /\p{L}/u.test(prefix) && !SYNTACTIC_FRAGMENT_TAIL.test(prefix);
}

/**
 * Strip embedded provider JSON payloads so chat never shows raw error objects.
 */
export function formatProviderErrorMessage(text: string): string {
  const trimmed = stripErrorLabelPrefixes(text.trim());
  if (!trimmed) {
    return "An error occurred while generating a response.";
  }

  const direct = tryParseJsonMessage(trimmed);
  if (direct) {
    // Pure JSON payloads: prefer the extracted message only.
    return humanizeProviderErrorMessage(stripErrorLabelPrefixes(direct));
  }

  const jsonBlob = extractBalancedJsonObject(trimmed);
  if (jsonBlob) {
    const nested = tryParseJsonMessage(jsonBlob);
    if (nested) {
      // Embedded provider JSON already has the real message — drop wrappers.
      return humanizeProviderErrorMessage(stripErrorLabelPrefixes(nested));
    }
    const prefix = stripErrorLabelPrefixes(
      trimmed
        .slice(0, trimmed.indexOf(jsonBlob))
        .replace(/[:\s]+$/, "")
        .trim(),
    );
    if (isReadablePrefix(prefix)) {
      return humanizeProviderErrorMessage(prefix);
    }
  }

  // Truncated / unbalanced JSON — keep the readable prefix only.
  const jsonStart = trimmed.indexOf("{");
  if (jsonStart > 0) {
    const prefix = stripErrorLabelPrefixes(
      trimmed
        .slice(0, jsonStart)
        .replace(/[:\s]+$/, "")
        .trim(),
    );
    if (isReadablePrefix(prefix)) {
      return humanizeProviderErrorMessage(prefix);
    }
  }

  return humanizeProviderErrorMessage(trimmed);
}

/**
 * Collapse consecutive identical assistant error messages.
 * Langflow often stores the same provider failure multiple times in one session.
 */
export function dedupeConsecutiveErrorMessages<
  T extends { role?: string; content?: string; error?: boolean },
>(messages: T[]): T[] {
  const result: T[] = [];
  for (const message of messages) {
    const prev = result[result.length - 1];
    const isErrorAssistant =
      message.role === "assistant" &&
      (Boolean(message.error) ||
        looksLikeProviderErrorContent(message.content || ""));
    const prevIsSameError =
      prev?.role === "assistant" &&
      (Boolean(prev.error) ||
        looksLikeProviderErrorContent(prev.content || "")) &&
      (prev.content || "").trim() === (message.content || "").trim();
    if (isErrorAssistant && prevIsSameError) {
      continue;
    }
    result.push(message);
  }
  return result;
}

/**
 * Extract a user-facing provider/stream error message from an NDJSON chunk.
 * Returns null when the chunk is not a failed/error terminal event.
 */
export function extractStreamProviderError(chunk: unknown): string | null {
  if (!chunk || typeof chunk !== "object") {
    return null;
  }

  const c = chunk as {
    finish_reason?: unknown;
    status?: unknown;
    error?: unknown;
    message?: unknown;
  };

  if (c.finish_reason !== "error" && c.status !== "failed") {
    return null;
  }

  let raw: string | null = null;

  if (typeof c.error === "string" && c.error.trim()) {
    raw = c.error;
  } else if (c.error && typeof c.error === "object") {
    const message = (c.error as { message?: unknown }).message;
    if (typeof message === "string" && message.trim()) {
      raw = message;
    }
  } else if (typeof c.message === "string" && c.message.trim()) {
    raw = c.message;
  }

  // Empty error payloads are common from Langflow (finish_reason=error with no
  // message). Return null so the client can fall back to accumulated content or
  // a later sanitized error chunk instead of a generic placeholder.
  if (!raw) {
    return null;
  }

  return formatProviderErrorMessage(raw);
}
