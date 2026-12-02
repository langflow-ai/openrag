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

/** OpenAI SDK error prefix leading directly into the body object (matched on lowercased text). */
const SDK_ERROR_PREFIX = /\berror code:\s*[0-9]{3}\s*-?\s*\{/g;
const ERROR_OBJECT_KEYS = new Set([
  "error",
  "errormessage",
  "errorcode",
  "errors",
]);

/**
 * Scan the object opening at `start` once. A key is a whole quoted string followed
 * by `:`, so `'error':` inside a quoted value does not count. Returns whether an
 * error key was found and the index after the object (end of text if unterminated).
 */
function scanSdkObjectForErrorKey(
  lowered: string,
  start: number,
): { found: boolean; end: number } {
  let depth = 0;
  let quote = "";
  let escaped = false;
  let tokenStart = 0;
  const n = lowered.length;
  for (let i = start; i < n; i++) {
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
            return { found: true, end: n };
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
        return { found: false, end: i + 1 };
      }
    }
  }
  return { found: false, end: n };
}

function hasSdkErrorBody(lowered: string): boolean {
  let pos = 0;
  while (pos < lowered.length) {
    SDK_ERROR_PREFIX.lastIndex = pos;
    const prefix = SDK_ERROR_PREFIX.exec(lowered);
    if (!prefix) {
      return false;
    }
    const { found, end } = scanSdkObjectForErrorKey(
      lowered,
      prefix.index + prefix[0].length - 1,
    );
    if (found) {
      return true;
    }
    pos = end;
  }
  return false;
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
    "rate limit",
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
  if (hasSdkErrorBody(lowered)) {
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
