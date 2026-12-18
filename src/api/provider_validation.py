"""Provider validation utilities for testing API keys and models during onboarding."""

import ast
import asyncio
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from enhancements.providers.registry import get as get_provider_enhancement
from utils.container_utils import transform_localhost_url
from utils.logging_config import get_logger

logger = get_logger(__name__)

# Peel leading "Error <label>:" wrappers (e.g. Langflow graph/component noise).
# Requires a label after "Error" so bare "Error: …" messages are preserved.
_ERROR_LABEL_PREFIX_RE = re.compile(r"^Error\s+\S[^:]*:\s*", re.IGNORECASE)


def _strip_error_label_prefixes(text: str) -> str:
    """Remove leading ``Error <label>:`` segments; keep the innermost message."""
    cleaned = text.strip()
    while True:
        updated = _ERROR_LABEL_PREFIX_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            return cleaned
        cleaned = updated


_PROVIDER_CREDENTIAL_ERROR_MARKERS = (
    "incorrect api key",
    "invalid api key",
    "invalid_api_key",
    "api key could not be found",
    "api key is invalid",
    "api key has been revoked",
    "api key revoked",
    "revoked api key",
    "provided api key could not be found",
    # IBM IAM returns this when the key still exists but is toggled off.
    "api key is disabled",
    "api key disabled",
    "authentication_error",
    "failed to authenticate",
    "invalid x-api-key",
    "unauthorized",
    "authentication failed",
    "invalid credentials",
    "could not authenticate",
)

# ``unauthorized`` is a reliable signal in provider exceptions, but ordinary
# assistant replies can use it in policy language ("unauthorized absence" or
# "unauthorized access").  Content needs an error-shaped use of the word.
_UNAUTHORIZED_PROVIDER_ERROR_CONTENT_RE = re.compile(
    r"(?:\berror\b[:\s]*|\b(?:401|403)\b[:\s]*)unauthorized\b"
    r"|^\s*unauthorized\s*(?:[.!]?\s*$|:)",
    re.IGNORECASE,
)


_PROVIDER_ERROR_CONTENT_MARKERS = tuple(
    marker for marker in _PROVIDER_CREDENTIAL_ERROR_MARKERS if marker != "unauthorized"
) + (
    "rate limit",
    "rate_limit",
    "permission denied",
    "quota exceeded",
    "provider request failed",
    "insufficient_quota",
)


def _extract_balanced_json_object(text: str) -> str | None:
    """Return the first top-level `{...}` substring, ignoring trailing junk.

    Either quote opens a string: the OpenAI SDK prints an error body as a
    Python dict, which quotes with `'` wherever the text allows.
    """
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    quote = ""
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _humanize_provider_error_message(message: str) -> str:
    """Rewrite provider-specific messages into clearer user-facing copy."""
    lowered = message.lower()
    # IBM IAM returns "could not be found" for invalid/unknown keys.
    if "api key could not be found" in lowered:
        return "Provided API key is Invalid."
    return message


def format_provider_error_message(exc: BaseException | str) -> str:
    """Return a concise, user-facing provider error string from an exception or text."""
    text = _strip_error_label_prefixes((str(exc) if not isinstance(exc, str) else exc).strip())
    if not text:
        return "An error occurred while generating a response."

    parsed = _parse_json_error_message(text)
    if parsed != text:
        # Pure JSON (or JSON-shaped) payloads: prefer the extracted message only.
        return _humanize_provider_error_message(_strip_error_label_prefixes(parsed))

    json_blob = _extract_balanced_json_object(text)
    if json_blob:
        nested = _parse_json_error_message(json_blob)
        if nested != json_blob:
            # Embedded provider JSON already has the real message — drop wrappers.
            return _humanize_provider_error_message(_strip_error_label_prefixes(nested))

    return _humanize_provider_error_message(text)


def is_provider_credential_error(text: str | BaseException | None) -> bool:
    """True when the error indicates an invalid, missing, or revoked provider API key."""
    if text is None:
        return False
    lowered = (str(text) if not isinstance(text, str) else text).lower()
    return any(marker in lowered for marker in _PROVIDER_CREDENTIAL_ERROR_MARKERS)


#: Markers for a TLS trust failure, which is neither a bad credential nor an
#: unreachable host: the request never left because this deployment does not
#: trust the certificate the provider presented. Common on an on-prem cluster
#: fronted by an internal or self-signed CA.
_PROVIDER_TLS_ERROR_MARKERS = (
    "certificate_verify_failed",
    "certificate verify failed",
    "sslcertverificationerror",
    "ssl: certificate",
    "self-signed certificate",
    "self signed certificate",
    "unable to get local issuer certificate",
    "certificate has expired",
    "hostname mismatch",
)


def is_provider_tls_error(text: str | BaseException | None) -> bool:
    """True when the call failed because the provider's certificate is not trusted."""
    if text is None:
        return False
    lowered = (str(text) if not isinstance(text, str) else text).lower()
    return any(marker in lowered for marker in _PROVIDER_TLS_ERROR_MARKERS)


#: Markers for a response the connection dropped before it finished: the server
#: promised more body than arrived. Nearly always something between OpenRAG and
#: the model server closing a long response — an authenticating proxy with a
#: fixed request timeout (RHOAI's kube-rbac-proxy cuts at 30s), a load balancer
#: idle timeout. aiohttp names it with a "400" of its own, which reads like the
#: model rejecting the request.
_PROVIDER_TRUNCATED_RESPONSE_MARKERS = (
    "transferencodingerror",
    "response payload is not completed",
    "not enough data to satisfy transfer length",
    "incomplete chunked read",
)


def is_provider_truncated_response_error(text: str | BaseException | None) -> bool:
    """True when the provider's response was cut off mid-transfer."""
    if text is None:
        return False
    lowered = (str(text) if not isinstance(text, str) else text).lower()
    return any(marker in lowered for marker in _PROVIDER_TRUNCATED_RESPONSE_MARKERS)


#: How deep to follow `__cause__` / `__context__`. LiteLLM wraps the transport
#: error three times (its exception, the provider's, `httpx.ReadError`).
_MAX_EXCEPTION_CHAIN_DEPTH = 8


def is_provider_stale_connection_error(exc: BaseException | None) -> bool:
    """True when the connection closed before any response to the request began.

    Nearly always a pooled keep-alive connection the model server had already
    closed: LiteLLM keeps idle connections for 120s, vLLM (uvicorn) closes them
    after 5s, and a request sent while the close is still in flight finds a
    dead socket. The server never saw the request, so sending it again on a
    fresh connection is safe. Matched on the transport's own exception type,
    not its text: a response cut off mid-body raises a different error
    (`is_provider_truncated_response_error`) and must not be replayed.
    """
    disconnect_types: tuple[type[BaseException], ...] = ()
    try:
        from aiohttp import ServerDisconnectedError
    except ImportError:  # pragma: no cover - aiohttp ships with LiteLLM
        pass
    else:
        disconnect_types = (ServerDisconnectedError,)

    current = exc
    for _ in range(_MAX_EXCEPTION_CHAIN_DEPTH):
        if current is None:
            return False
        if isinstance(current, disconnect_types):
            return True
        # The same failure on LiteLLM's httpx transport (a provider handed its
        # own client). Other RemoteProtocolErrors can follow a partial response.
        if isinstance(current, httpx.RemoteProtocolError) and (
            "without sending a response" in str(current).lower()
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


#: Markers for a prompt that does not fit the model's context window. That is a
#: property of one request — a long conversation, a lot of retrieved text, an
#: oversized chunk sent for embedding — and says nothing about whether the
#: provider is serving.
_CONTEXT_WINDOW_ERROR_MARKERS = (
    "maximum context length",
    "context_length_exceeded",
    "contextwindowexceeded",
    "prompt is too long",
    # The wordings LiteLLM itself recognises (ExceptionCheckers
    # .is_error_str_context_window_exceeded), for the providers whose errors it
    # does not already raise as ContextWindowExceededError.
    "exceed context limit",
    "maximum context limit",
    "longer than the model's context length",
    "input tokens exceed the configured limit",
    "exceeds the available context size",
    "exceeds the maximum number of tokens allowed",
)


def is_context_window_error(text: str | BaseException | None) -> bool:
    """True when the call failed because the prompt exceeds the model's context window."""
    if text is None:
        return False
    lowered = (str(text) if not isinstance(text, str) else text).lower()
    return any(marker in lowered for marker in _CONTEXT_WINDOW_ERROR_MARKERS)


_CONTEXT_LIMIT_RE = re.compile(r"maximum context length is (\d+)", re.IGNORECASE)
#: Tried in order: vLLM's chat wording also says "requested 0 output tokens",
#: which is not the size of the prompt.
_CONTEXT_REQUESTED_RES = (
    re.compile(r"prompt contains (?:at least )?(\d+) input tokens", re.IGNORECASE),
    re.compile(r"resulted in (\d+) tokens", re.IGNORECASE),
    re.compile(r"requested (\d+) tokens", re.IGNORECASE),
)
#: Anthropic: "prompt is too long: 210000 tokens > 200000 maximum".
_CONTEXT_COMPARISON_RE = re.compile(r"(\d+) tokens > (\d+) maximum", re.IGNORECASE)


def context_window_token_counts(
    text: str | BaseException | None,
) -> tuple[int | None, int | None]:
    """The `(limit, requested)` token counts a context-window error states.

    Either is None when the provider did not say. Callers use the pair to tell
    how far over the limit an input was, so a wrong number is worse than none:
    only wordings that name the quantity outright are read.
    """
    if text is None:
        return None, None
    message = str(text) if not isinstance(text, str) else text
    comparison = _CONTEXT_COMPARISON_RE.search(message)
    if comparison:
        return int(comparison.group(2)), int(comparison.group(1))
    limit = _CONTEXT_LIMIT_RE.search(message)
    requested = next(
        (found for pattern in _CONTEXT_REQUESTED_RES if (found := pattern.search(message))),
        None,
    )
    return (
        int(limit.group(1)) if limit else None,
        int(requested.group(1)) if requested else None,
    )


_GENERIC_UPSTREAM_ERROR_MARKERS = (
    "an unknown error occurred",
    "an error occurred while generating a response",
    "unknown error occurred",
    "something went wrong",
)


def is_generic_upstream_error(text: str | BaseException | None) -> bool:
    """True when upstream returned an opaque error with no actionable detail."""
    if text is None:
        return True
    lowered = (str(text) if not isinstance(text, str) else text).strip().lower().rstrip(".")
    if not lowered:
        return True
    generics = {marker.rstrip(".") for marker in _GENERIC_UPSTREAM_ERROR_MARKERS}
    return lowered in generics


# OpenAI SDK prefix leading directly into the body object, e.g. `Error code: 400 - {`.
# `\s*(?:-\s*)?` (not `\s*-?\s*`) so two whitespace runs never compete for the same text.
_SDK_ERROR_PREFIX_RE = re.compile(r"\berror code:\s*[0-9]{3}\s*(?:-\s*)?\{")
_ERROR_OBJECT_KEYS = frozenset({"error", "errormessage", "errorcode", "errors"})
# Longest object scanned for one SDK prefix, so an unterminated candidate cannot
# swallow a genuine SDK error that follows it.
_SDK_OBJECT_SCAN_WINDOW = 8192
# Codes and types that identify a raw `{"error": {"code": ...}}` envelope as a failure:
# the providers' own, and the OpenRAG gateway's (`api_error` plus the `upstream_*` codes
# of `_classify_upstream_failure`). A bare `error` key is ordinary content, so only
# these count.
_PROVIDER_ERROR_ENVELOPE_CODES = frozenset(
    {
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
    }
)


def _sdk_object_has_error_key(lowered: str, start: int) -> tuple[bool, int, int]:
    """Scan the object opening at ``start`` once.

    Returns ``(has error key, resume index, work done)``.

    Keys are whole quoted strings followed by ``:``, so ``'error':`` inside a quoted
    value does not count. A finished object resumes just after its closing brace, and
    an SDK prefix inside it (in a quoted value, say) is part of the object, not a
    candidate of its own.

    Quote and escape state is tracked through the whole object. A prefix met on the way
    is remembered and used only if the object turns out to be incomplete: at a prefix
    outside any quote (the object cannot continue past it), or at the end of the bounded
    window or text. The scan then resumes at the first remembered prefix, so a later SDK
    error is still found; with none it resumes at the window end. The caller charges the
    work done, which keeps total work linear.
    """
    depth = 0
    quote = ""
    escaped = False
    token_start = 0
    n = len(lowered)
    limit = min(n, start + _SDK_OBJECT_SCAN_WINDOW)
    # Prefix lookups stop at the window, so one scan never searches past it.
    following = _SDK_ERROR_PREFIX_RE.search(lowered, start + 1, limit)
    next_prefix = following.start() if following else n
    first_prefix = -1
    i = start
    while i < limit:
        if i == next_prefix:
            if first_prefix < 0:
                first_prefix = i
            if not quote:
                return False, first_prefix, i - start
            following = _SDK_ERROR_PREFIX_RE.search(lowered, i + 1, limit)
            next_prefix = following.start() if following else n
        ch = lowered[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
                if lowered[token_start:i] in _ERROR_OBJECT_KEYS:
                    j = i + 1
                    while j < n and lowered[j].isspace():
                        j += 1
                    if j < n and lowered[j] == ":":
                        return True, n, i + 1 - start
        elif ch in "\"'":
            quote = ch
            token_start = i + 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return False, i + 1, i + 1 - start
        i += 1
    return False, first_prefix if first_prefix >= 0 else limit, limit - start


def _has_sdk_error_body(lowered: str) -> bool:
    """True when an `Error code: NNN - {...}` object contains a real error key."""
    pos = 0
    # Total work stays linear even when every candidate is unterminated.
    budget = 4 * len(lowered) + _SDK_OBJECT_SCAN_WINDOW
    while budget > 0 and (prefix := _SDK_ERROR_PREFIX_RE.search(lowered, pos)) is not None:
        start = prefix.end() - 1
        found, pos, scanned = _sdk_object_has_error_key(lowered, start)
        if found:
            return True
        budget -= scanned
    return False


def _is_provider_error_envelope(content: str) -> bool:
    """True when the whole reply is a JSON error envelope with a known provider code.

    The gateway's SSE error frame (``data: {...}``) counts too: Langflow can relay it as text.
    """
    body = content.removeprefix("data:").lstrip()
    if not body.startswith("{"):
        return False
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        # Deeply nested content is ordinary text to this check, not an envelope.
        return False
    if not isinstance(data, dict):
        return False
    entries: list[Any] = []
    error = data.get("error")
    if isinstance(error, dict):
        entries.append(error)
    errors = data.get("errors")
    if isinstance(errors, list):
        entries.extend(errors)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for field in ("code", "type"):
            value = entry.get(field)
            if isinstance(value, str) and value.lower() in _PROVIDER_ERROR_ENVELOPE_CODES:
                return True
    return False


def looks_like_provider_error_content(text: str | None) -> bool:
    """True when assistant text looks like a provider/auth failure rather than a normal reply."""
    if not text or not text.strip():
        return False
    content = text.strip()
    if content.startswith("Error:"):
        return True
    if is_generic_upstream_error(content):
        return True
    lowered = content.lower()
    if any(marker in lowered for marker in _PROVIDER_ERROR_CONTENT_MARKERS) or (
        _UNAUTHORIZED_PROVIDER_ERROR_CONTENT_RE.search(lowered)
    ):
        return True
    # Ordinary assistant replies can contain error keys (examples, docs), so a
    # bare key is insufficient: require the SDK's `Error code: NNN - {` prefix
    # and a quoted error key inside that object.
    if _has_sdk_error_body(lowered) or _is_provider_error_envelope(content):
        return True
    return False


def sanitize_provider_error_content(text: str | BaseException | None) -> str:
    """Format provider error text and fall back when JSON still leaks through."""
    if text is None:
        return "An error occurred while generating a response."
    if not isinstance(text, str):
        text = str(text)
    if not text.strip():
        return "An error occurred while generating a response."
    cleaned = format_provider_error_message(text)
    if "{" in cleaned or "}" in cleaned:
        if is_provider_credential_error(text) or is_provider_credential_error(cleaned):
            return (
                "The configured API key is invalid or has been revoked. "
                "Update it in Settings and retry."
            )
        # Strip the first JSON object as a last resort.
        json_start = cleaned.find("{")
        prefix = cleaned[:json_start].rstrip(": ").strip()
        # "Error code: 502 - {...}" leaves "502 -", which names no cause at all.
        if not any(ch.isalpha() for ch in prefix):
            return "An error occurred while generating a response."
        return prefix
    return cleaned


_LANGFLOW_TRANSPORT_ERROR_MARKERS = (
    "server disconnected",
    "disconnected without sending a response",
    "remote protocol error",
    "connection reset",
    "broken pipe",
    "all connection attempts failed",
    "connection refused",
)


def is_langflow_transport_error(text: str | BaseException | None) -> bool:
    """True when Langflow dropped the HTTP connection mid-ingest."""
    if text is None:
        return False
    lowered = (str(text) if not isinstance(text, str) else text).lower()
    return any(marker in lowered for marker in _LANGFLOW_TRANSPORT_ERROR_MARKERS)


async def _probe_provider_credential_error(
    *,
    provider: str | None,
    api_key: str | None,
    endpoint: str | None = None,
    project_id: str | None = None,
    embedding_model: str | None = None,
    llm_model: str | None = None,
    credentials: dict[str, str] | None = None,
) -> str | None:
    """Run a lightweight provider check; return a cleaned credential error if auth fails."""
    if not provider:
        return None
    try:
        await validate_provider_setup(
            provider=provider,
            api_key=api_key,
            embedding_model=embedding_model,
            llm_model=llm_model,
            endpoint=endpoint,
            project_id=project_id,
            test_completion=False,
            credentials=credentials,
        )
    except Exception as probe_exc:
        cleaned = sanitize_provider_error_content(probe_exc)
        if is_provider_credential_error(probe_exc) or is_provider_credential_error(cleaned):
            return cleaned
    return None


def _provider_probe_inputs(
    config: Any,
    provider: str,
    provider_config: Any,
    *,
    kind: str = "chat",
) -> tuple[str | None, str | None, str | None, dict[str, str]]:
    """Return legacy fields plus the complete LiteLLM credential map.

    The original four providers expose attributes such as ``api_key`` and
    ``endpoint``. Generic providers (Azure, Bedrock, Gemini, and others) keep
    every LiteLLM keyword argument in ``ProvidersConfig.credentials`` instead.
    Recovery probes must use both representations because they run specifically
    when Langflow has hidden the provider's real failure.

    ``kind`` (``"chat"`` or ``"embedding"``) selects the endpoint for a provider
    that serves the two from different places (Red Hat OpenShift AI), so an
    embedding probe hits the endpoint the real embedding call will.
    """
    credentials: dict[str, str] = {}
    credential_values = getattr(getattr(config, "providers", None), "credential_values", None)
    if callable(credential_values):
        values = credential_values(provider, kind=kind)
        if isinstance(values, dict):
            credentials = dict(values)

    api_key = getattr(provider_config, "api_key", None) or credentials.get("api_key")
    endpoint = (
        getattr(provider_config, "resolved_endpoint", None)
        or getattr(provider_config, "endpoint", None)
        or credentials.get("api_base")
    )
    project_id = getattr(provider_config, "project_id", None) or credentials.get("project_id")
    return api_key, endpoint, project_id, credentials


async def probe_provider_credential_error() -> str | None:
    """Return a credential error if any ingest-relevant provider key fails auth.

    Langflow receives every configured provider key, so a revoked watsonx key can
    crash ingest even when the selected embedding provider is OpenAI.
    """
    from config.settings import get_openrag_config

    config = get_openrag_config()
    checked: set[str] = set()

    candidates: list[tuple[str | None, object, str | None, str | None]] = [
        (
            config.knowledge.embedding_provider,
            config.get_embedding_provider_config(),
            config.knowledge.embedding_model,
            None,
        ),
        (
            config.agent.llm_provider,
            config.get_llm_provider_config(),
            None,
            config.agent.llm_model,
        ),
    ]
    for name in ("openai", "anthropic", "watsonx", "ollama"):
        candidates.append((name, getattr(config.providers, name, None), None, None))

    for provider, provider_config, embedding_model, llm_model in candidates:
        if not provider or provider in checked or provider_config is None:
            continue
        checked.add(provider)
        api_key, endpoint, project_id, credentials = _provider_probe_inputs(
            config,
            provider,
            provider_config,
            kind="embedding" if embedding_model else "chat",
        )
        if provider == "ollama":
            if not endpoint:
                continue
        elif provider not in (
            config.knowledge.embedding_provider,
            config.agent.llm_provider,
        ) and not (api_key or credentials):
            continue

        error = await _probe_provider_credential_error(
            provider=provider,
            api_key=api_key,
            endpoint=endpoint,
            project_id=project_id,
            embedding_model=embedding_model,
            llm_model=llm_model,
            credentials=credentials,
        )
        if error:
            return error
    return None


async def probe_chat_llm_error() -> str | None:
    """Return a cleaned error if the configured chat LLM fails auth or inference.

    Unlike :func:`probe_provider_credential_error`, this runs a completion check
    against the selected ``llm_model`` so missing/deprecated models surface
    instead of being misreported as API-key failures (or left as opaque
    Langflow text).
    """
    from config.settings import get_openrag_config

    config = get_openrag_config()
    provider = config.agent.llm_provider
    llm_model = (config.agent.llm_model or "").strip()
    if not provider or not llm_model:
        return None

    provider_config = config.get_llm_provider_config()
    if provider_config is None:
        return None

    api_key, endpoint, project_id, credentials = _provider_probe_inputs(
        config,
        provider,
        provider_config,
    )
    if provider == "ollama":
        if not endpoint:
            return None
    elif not (api_key or credentials):
        return None

    try:
        # Pass only llm_model so validate_provider_setup runs completion (not
        # the embedding branch of the test_completion if/elif).
        await validate_provider_setup(
            provider=provider,
            api_key=api_key,
            llm_model=llm_model,
            endpoint=endpoint,
            project_id=project_id,
            test_completion=True,
            credentials=credentials,
        )
    except Exception as probe_exc:
        return sanitize_provider_error_content(probe_exc)
    return None


async def probe_embedding_error() -> str | None:
    """Return a cleaned error if the configured embedding model fails auth or inference."""
    from config.settings import get_openrag_config

    config = get_openrag_config()
    provider = config.knowledge.embedding_provider
    embedding_model = (config.knowledge.embedding_model or "").strip()
    if not provider or not embedding_model:
        return None

    provider_config = config.get_embedding_provider_config()
    if provider_config is None:
        return None

    api_key, endpoint, project_id, credentials = _provider_probe_inputs(
        config,
        provider,
        provider_config,
        kind="embedding",
    )
    if provider == "ollama":
        if not endpoint:
            return None
    elif not (api_key or credentials):
        return None

    try:
        await validate_provider_setup(
            provider=provider,
            api_key=api_key,
            embedding_model=embedding_model,
            endpoint=endpoint,
            project_id=project_id,
            test_completion=True,
            credentials=credentials,
        )
    except Exception as probe_exc:
        return sanitize_provider_error_content(probe_exc)
    return None


async def resolve_ingest_error_message(exc: BaseException | str) -> str:
    """Sanitize ingest failures; probe model/setup when Langflow is opaque or mislabels auth.

    Langflow often reports disconnects or "API key is invalid" when the real issue is a
    missing/deprecated model. Mirror chat/banner diagnosis: test the configured embedding
    and chat LLM (``test_completion``) before falling back to lightweight credential probes.
    """
    raw = (str(exc) if not isinstance(exc, str) else exc).strip() or "Ingestion failed"
    cleaned = sanitize_provider_error_content(raw)

    should_probe = (
        is_generic_upstream_error(cleaned)
        or is_langflow_transport_error(raw)
        or is_langflow_transport_error(cleaned)
        or is_provider_credential_error(raw)
        or is_provider_credential_error(cleaned)
    )

    if should_probe:
        # Ingest primarily uses embeddings; also probe chat LLM so task UI matches the
        # banner when the selected LLM model is missing/deprecated.
        for probe_name, probe_fn in (
            ("embedding", probe_embedding_error),
            ("llm", probe_chat_llm_error),
            ("credentials", probe_provider_credential_error),
        ):
            probe = await probe_fn()
            if not probe:
                continue
            logger.info(
                "Ingest failure attributed via provider probe",
                upstream_error=cleaned,
                probe=probe_name,
                resolved_error=probe,
            )
            return probe

    if is_provider_credential_error(raw) or is_provider_credential_error(cleaned):
        return cleaned

    # Prefer the sanitized form whenever JSON / boilerplate was stripped.
    if cleaned != raw and "{" not in cleaned:
        return cleaned
    return raw


def resolve_chat_stream_error_message(text: str | BaseException | None) -> str:
    """Sanitize chat stream errors synchronously (no provider probing)."""
    raw = (str(text) if not isinstance(text, str) else text) if text is not None else ""
    if not raw.strip():
        return "An error occurred while generating a response."
    return sanitize_provider_error_content(raw)


async def resolve_chat_stream_error_message_async(
    text: str | BaseException | None,
) -> str:
    """Sanitize chat stream errors, probing the active LLM for opaque upstream text.

    Langflow often collapses auth/model failures to "An unknown error occurred."
    Probe only when the sanitized message is still generic/transport-level so we
    do not overwrite a more specific upstream failure.

    Order matters: diagnose the selected chat LLM (credentials + model) before
    scanning other configured keys. Otherwise a revoked secondary key can mask
    the real chat failure (e.g. missing watsonx model).
    """
    cleaned = resolve_chat_stream_error_message(text)
    if is_generic_upstream_error(cleaned) or is_langflow_transport_error(cleaned):
        llm_probe = await probe_chat_llm_error()
        if llm_probe:
            logger.info(
                "Chat stream opaque error attributed to configured LLM",
                upstream_error=cleaned,
                llm_error=llm_probe,
            )
            return llm_probe

        cred_probe = await probe_provider_credential_error()
        if cred_probe:
            logger.info(
                "Chat stream opaque error attributed to provider credentials",
                upstream_error=cleaned,
                credential_error=cred_probe,
            )
            return cred_probe
    return cleaned


def _load_error_body(error_text: str) -> Any:
    """Parse an error body sent as JSON or printed as a Python literal.

    The OpenAI SDK formats its exceptions as `Error code: 400 - {'error': ...}`,
    a dict repr that `json.loads` rejects. That is the form a gateway error
    takes by the time Langflow relays it.
    """
    try:
        return json.loads(error_text)
    except ValueError:
        if not error_text.lstrip().startswith("{"):
            raise
        return ast.literal_eval(error_text)


def _parse_json_error_message(error_text: str) -> str:
    """Parse JSON error message and extract just the message field."""
    try:
        error_data = _load_error_body(error_text)

        if isinstance(error_data, dict):
            # WatsonX format: {"errors": [{"code": "...", "message": "..."}], ...}
            if "errors" in error_data and isinstance(error_data["errors"], list):
                errors = error_data["errors"]
                if len(errors) > 0 and isinstance(errors[0], dict):
                    message = errors[0].get("message", "")
                    if message:
                        return message
                    code = errors[0].get("code", "")
                    if code:
                        return f"Error: {code}"

            # OpenAI format: {"error": {"message": "...", "type": "...", "code": "..."}}
            if "error" in error_data:
                error_obj = error_data["error"]
                if isinstance(error_obj, dict):
                    message = error_obj.get("message", "")
                    if message:
                        return message

            # Direct message field
            if "message" in error_data:
                return error_data["message"]

            # IBM IAM format: {"errorCode": "...", "errorMessage": "...", "context": {...}}
            if "errorMessage" in error_data:
                return error_data["errorMessage"]

            # Generic format: {"detail": "..."}
            if "detail" in error_data:
                return error_data["detail"]
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        pass

    # Return original text if not JSON or can't parse
    return error_text


def _extract_error_details(response: httpx.Response) -> str:
    """Extract detailed error message from API response."""
    try:
        # Try to parse JSON error response
        error_data = response.json()

        # Common error response formats
        if isinstance(error_data, dict):
            # WatsonX format: {"errors": [{"code": "...", "message": "..."}], ...}
            if "errors" in error_data and isinstance(error_data["errors"], list):
                errors = error_data["errors"]
                if len(errors) > 0 and isinstance(errors[0], dict):
                    # Extract just the message from the first error
                    message = errors[0].get("message", "")
                    if message:
                        return message
                    # Fallback to code if no message
                    code = errors[0].get("code", "")
                    if code:
                        return f"Error: {code}"

            # OpenAI format: {"error": {"message": "...", "type": "...", "code": "..."}}
            if "error" in error_data:
                error_obj = error_data["error"]
                if isinstance(error_obj, dict):
                    message = error_obj.get("message", "")
                    if message:
                        return message

            # Anthropic / generic: {"message": "..."}
            if "message" in error_data:
                return error_data["message"]

            # IBM IAM format: {"errorCode": "...", "errorMessage": "...", "context": {...}}
            if "errorMessage" in error_data:
                return error_data["errorMessage"]

            # Generic format: {"detail": "..."}
            if "detail" in error_data:
                return error_data["detail"]

        # If JSON parsing worked but no structured error found, try parsing text
        response_text = response.text[:500]
        parsed = _parse_json_error_message(response_text)
        if parsed != response_text:
            return parsed
        return response_text

    except (json.JSONDecodeError, ValueError):
        # If JSON parsing fails, try parsing the text as JSON string
        response_text = response.text[:500] if response.text else f"HTTP {response.status_code}"
        parsed = _parse_json_error_message(response_text)
        if parsed != response_text:
            return parsed
        return response_text


#: Providers with a validation path of their own, so they are never handed to
#: the generic LiteLLM probe. Everything else is validated by making a real call,
#: which needs a model name.
_NATIVELY_VALIDATED_PROVIDERS = frozenset({"openai", "azure", "watsonx", "ollama", "anthropic"})


def is_azure_ai_foundry_endpoint(api_base: str | None) -> bool:
    """Whether ``api_base`` is an Azure AI Foundry resource endpoint.

    LiteLLM accepts the resource root and appends its own Foundry request path.
    Such an endpoint must not use the Azure OpenAI-specific HTTP health check.
    """
    if not api_base:
        return False
    return (urlparse(api_base).hostname or "").endswith(".services.ai.azure.com")


@dataclass(frozen=True)
class ProbeResult:
    """What a successful `validate_provider_setup()` call actually exercised.

    Passing validation is weaker evidence than it looks: depending on the
    provider and arguments it may have listed deployments, checked a key, or
    made no call at all. Callers deciding whether a provider is *serving* — as
    the health check does before erasing a real-traffic failure — need to know
    which.

    ``model_probed``: a real call was made to the model under test — the
    embedding model when one was given, otherwise the LLM.
    ``tools_exercised``: that call was a completion carrying tool definitions,
    the shape the agent's own traffic has.
    """

    model_probed: bool = False
    tools_exercised: bool = False


async def validate_provider_setup(
    provider: str,
    api_key: str = None,
    embedding_model: str = None,
    llm_model: str = None,
    endpoint: str = None,
    project_id: str = None,
    test_completion: bool = False,
    credentials: dict[str, str] | None = None,
    stored_credentials: Mapping[str, Any] | None = None,
    verify_model: bool = False,
) -> ProbeResult:
    """
    Validate provider setup by testing completion with tool calling and embedding.

    Args:
        provider: Provider name ('openai', 'watsonx', 'ollama', 'anthropic')
        api_key: API key for the provider (optional for ollama)
        embedding_model: Embedding model to test
        llm_model: LLM model to test
        endpoint: Provider endpoint (required for ollama and watsonx)
        project_id: Project ID (required for watsonx)
        test_completion: If True, performs full validation with completion/embedding tests (consumes credits).
                        If False, performs lightweight validation (no credits consumed). Default: False.
        credentials: LiteLLM kwargs for the provider, as the real call will be made.
        stored_credentials: The provider's credentials as the operator entered them, untranslated.
                        Only a provider enhancement's lightweight check reads it: a provider with
                        separate chat and embedding endpoints has ``credentials`` narrowed to one
                        of them, and the check has to see both to probe both.
        verify_model: Call the given model through LiteLLM even without ``test_completion``.
                        The settings save passes it: for a provider enhancement that real call
                        is the only check that rejects a model the cluster does not serve
                        before it is stored. Without it, and without ``test_completion``, an
                        enhancement gets its model-free lightweight check like any other
                        provider.

    Returns:
        ProbeResult: what the successful validation exercised.

    Raises:
        Exception: If validation fails, raises the original exception with the actual error message.
    """
    provider_lower = provider.lower()
    supplied = dict(credentials or {})
    if api_key:
        supplied.setdefault("api_key", api_key)
    if endpoint:
        supplied.setdefault("api_base", endpoint)
    if project_id:
        supplied.setdefault("project_id", project_id)

    try:
        logger.info(
            f"Starting validation for provider: {provider_lower} (test_completion={test_completion})"
        )

        # Foundry model probes use LiteLLM directly, so guard the configured
        # endpoint here as well as in the Azure lightweight-health path.
        if provider_lower == "azure":
            # LiteLLM falls back to AZURE_API_BASE when api_base is omitted.
            # Validate the same effective endpoint before credentials reach it.
            azure_api_base = supplied.get("api_base") or os.getenv("AZURE_API_BASE")
            if azure_api_base:
                _require_https_provider_endpoint(azure_api_base, "Azure")

        enhancement = get_provider_enhancement(provider_lower)
        if (
            provider_lower == "rhoai"
            and bool(embedding_model or llm_model)
            and (test_completion or verify_model)
        ):
            # Validate both stored endpoints and require the selected one
            # before LiteLLM can fall back to HOSTED_VLLM_API_BASE/API_KEY.
            selected_kind = "embedding" if embedding_model else "chat"
            stored = stored_credentials if stored_credentials is not None else supplied
            if enhancement is not None:
                from enhancements.providers.registry import credentials_for

                selected_endpoint = credentials_for(enhancement, stored, kind=selected_kind).get(
                    "api_base"
                )
            else:
                # The provider alias may still reach LiteLLM if its enhancement
                # is unavailable; inspect the untranslated endpoint directly
                # so an environment fallback cannot receive the credentials.
                endpoint_field = "embedding_api_base" if embedding_model else "api_base"
                selected_endpoint = stored.get(endpoint_field)
            if not selected_endpoint:
                raise ValueError(
                    f"OpenShift AI {selected_kind} endpoint is required for model validation"
                )
            _require_https_provider_endpoint(selected_endpoint, "OpenShift AI")

        # A provider enhancement has no bespoke model probe of its own: a real
        # call through LiteLLM *is* its model probe, and it is what makes
        # switching to a model the cluster does not serve fail instead of saving
        # silently. It runs only when asked for — on save (`verify_model`) or a
        # full check (`test_completion`). The polled health check asks for
        # neither and gets the model-free lightweight check, as every other
        # provider does: polling inference every 30s holds a GPU slot (RHOAI) or
        # bills (watsonx.ai on-prem), and its pooled connections race the
        # model server's keep-alive and fail with "Server disconnected".
        azure_ai_foundry_endpoint = provider_lower == "azure" and is_azure_ai_foundry_endpoint(
            supplied.get("api_base")
        )
        probes_the_model = (
            bool(embedding_model or llm_model) and (test_completion or verify_model)
            if enhancement is not None
            else (
                provider_lower not in _NATIVELY_VALIDATED_PROVIDERS
                # Preserve main's Azure/LiteLLM route for Foundry resource URLs.
                or (azure_ai_foundry_endpoint and bool(embedding_model or llm_model))
            )
        )
        if probes_the_model:
            runtime_kwargs: dict[str, Any] = {}
            if enhancement is not None:
                from enhancements.providers.registry import runtime_kwargs_for

                runtime_kwargs = runtime_kwargs_for(
                    enhancement,
                    stored_credentials if stored_credentials is not None else supplied,
                )
            await _test_litellm_provider(
                provider=provider_lower,
                credentials=supplied,
                runtime_kwargs=runtime_kwargs,
                embedding_model=embedding_model,
                llm_model=llm_model,
            )
            # The LiteLLM probe is a plain completion: it proves the model
            # answers, not that it can take the tool-calling request the agent
            # sends.
            result = ProbeResult(model_probed=True)
        elif test_completion:
            if provider_lower == "azure":
                # Azure deployments are user-defined, so a model completion is
                # not a safe generic probe during onboarding. The deployments
                # request still verifies the selected authentication method.
                await test_lightweight_health(
                    provider=provider_lower,
                    api_key=api_key,
                    endpoint=endpoint,
                    project_id=project_id,
                    credentials=supplied,
                    stored_credentials=stored_credentials,
                )
                return ProbeResult()
            # Full validation with completion/embedding tests (consumes credits)
            if embedding_model:
                # Test embedding
                await test_embedding(
                    provider=provider_lower,
                    api_key=api_key,
                    embedding_model=embedding_model,
                    endpoint=endpoint,
                    project_id=project_id,
                )
                result = ProbeResult(model_probed=True)
            elif llm_model:
                # Test completion with tool calling
                await test_completion_with_tools(
                    provider=provider_lower,
                    api_key=api_key,
                    llm_model=llm_model,
                    endpoint=endpoint,
                    project_id=project_id,
                )
                result = ProbeResult(model_probed=True, tools_exercised=True)
            else:
                # No model to test with, so nothing was called at all.
                result = ProbeResult()
        else:
            # Lightweight validation (no credits consumed)
            await test_lightweight_health(
                provider=provider_lower,
                api_key=api_key,
                endpoint=endpoint,
                project_id=project_id,
                credentials=supplied,
                stored_credentials=stored_credentials,
            )
            result = ProbeResult()

        logger.info(f"Validation successful for provider: {provider_lower}")
        return result

    except Exception as e:
        logger.error(f"Validation failed for provider {provider_lower}: {str(e)}")
        # Preserve the original error message instead of replacing it with a generic one
        raise


async def _test_litellm_provider(
    *,
    provider: str,
    credentials: Mapping[str, Any],
    runtime_kwargs: Mapping[str, Any],
    embedding_model: str | None,
    llm_model: str | None,
) -> None:
    """Validate arbitrary providers through the same LiteLLM adapter used at runtime."""
    import litellm

    from observability.tracing import gateway_trace_kwargs
    from services.llm_gateway import LlmGatewayError, with_stale_connection_retry
    from services.model_catalog import litellm_provider_key

    model = embedding_model or llm_model
    if not model:
        raise ValueError("A model is required to validate the provider")
    # Same aliasing the gateway applies, so the probe hits the route the real
    # call will: `watsonx_onprem/<model>` is not a prefix LiteLLM can resolve.
    try:
        route = litellm_provider_key(provider, credentials)
    except ValueError as exc:
        raise LlmGatewayError(str(exc), 400) from exc
    litellm_model = f"{route}/{model}"
    # And the same retry: a dead pooled connection is not a provider failure,
    # and reporting one would block a save or raise the banner for nothing.
    if embedding_model:
        await with_stale_connection_retry(
            lambda: litellm.aembedding(
                model=litellm_model,
                # A list, never a bare string. OpenAI accepts either and LiteLLM
                # forwards whatever it is given, so a string reaches watsonx.ai as
                # `"inputs": "..."` where it requires `[]string` — the cluster then
                # answers "Mismatch type []string with value string" and the
                # pre-save check fails for every embedding model, which leaves a
                # wrongly-chosen one impossible to change.
                input=["OpenRAG provider validation"],
                **credentials,
                **(runtime_kwargs or {}),
                **gateway_trace_kwargs("embedding", "provider_check", provider=provider),
            ),
            provider=provider,
            model=litellm_model,
            kind="embedding",
        )
        return
    await with_stale_connection_retry(
        lambda: litellm.acompletion(
            model=litellm_model,
            messages=[{"role": "user", "content": "Reply with OK."}],
            max_tokens=4,
            **credentials,
            **(runtime_kwargs or {}),
            **gateway_trace_kwargs("chat", "provider_check", provider=provider),
        ),
        provider=provider,
        model=litellm_model,
        kind="chat",
    )


async def test_lightweight_health(
    provider: str,
    api_key: str = None,
    endpoint: str = None,
    project_id: str = None,
    credentials: dict[str, str] | None = None,
    stored_credentials: Mapping[str, Any] | None = None,
) -> None:
    """Test provider health with lightweight check (no credits consumed).

    ``stored_credentials`` is the untranslated form and is what a provider
    enhancement's check is given when the caller has it; ``credentials`` is the
    LiteLLM form and the fallback. See ``validate_provider_setup``.
    """

    if provider == "openai":
        await _test_openai_lightweight_health(api_key)
    elif provider == "azure":
        await _test_azure_lightweight_health(
            credentials or {"api_key": api_key, "api_base": endpoint}
        )
    elif provider == "watsonx":
        await _test_watsonx_lightweight_health(api_key, endpoint, project_id)
    elif provider == "ollama":
        await _test_ollama_lightweight_health(endpoint)
    elif provider == "anthropic":
        await _test_anthropic_lightweight_health(api_key)
    elif enhancement := get_provider_enhancement(provider):
        await enhancement.lightweight_health_check(
            stored_credentials if stored_credentials is not None else (credentials or {})
        )
    else:
        raise ValueError(f"Unknown provider: {provider}")


async def test_completion_with_tools(
    provider: str,
    api_key: str = None,
    llm_model: str = None,
    endpoint: str = None,
    project_id: str = None,
) -> None:
    """Test completion with tool calling for the provider."""

    if provider == "openai":
        await _test_openai_completion_with_tools(api_key, llm_model)
    elif provider == "watsonx":
        await _test_watsonx_completion_with_tools(api_key, llm_model, endpoint, project_id)
    elif provider == "ollama":
        await _test_ollama_completion_with_tools(llm_model, endpoint)
    elif provider == "anthropic":
        await _test_anthropic_completion_with_tools(api_key, llm_model)
    else:
        raise ValueError(f"Unknown provider: {provider}")


async def test_embedding(
    provider: str,
    api_key: str = None,
    embedding_model: str = None,
    endpoint: str = None,
    project_id: str = None,
) -> None:
    """Test embedding generation for the provider."""

    if provider == "openai":
        await _test_openai_embedding(api_key, embedding_model)
    elif provider == "watsonx":
        await _test_watsonx_embedding(api_key, embedding_model, endpoint, project_id)
    elif provider == "ollama":
        await _test_ollama_embedding(embedding_model, endpoint)
    else:
        raise ValueError(f"Unknown provider: {provider}")


async def _http_request_with_retry(
    method: str,
    url: str,
    *,
    max_retries: int = 2,
    backoff_factor: float = 0.5,
    retryable_status_codes: tuple[int, ...] = (429, 500, 502, 503, 504),
    retry_timeout_on_post: bool = False,
    client: httpx.AsyncClient | None = None,
    **kwargs,
) -> httpx.Response:
    """Execute an HTTP request with retries for transient network/timeout/server errors.

    Retries GET requests on network timeouts and 429/5xx status codes.
    For POST requests, retries status codes (429/5xx) by default, and only retries
    network timeouts if `retry_timeout_on_post=True` is explicitly set (e.g. for test probes).
    """
    last_exc: Exception | None = None
    is_post = method.upper() == "POST"
    for attempt in range(max_retries + 1):
        try:
            if client is not None:
                if method.upper() == "GET":
                    response = await client.get(url, **kwargs)
                elif is_post:
                    response = await client.post(url, **kwargs)
                else:
                    response = await client.request(method, url, **kwargs)
            else:
                async with httpx.AsyncClient() as ac:
                    if method.upper() == "GET":
                        response = await ac.get(url, **kwargs)
                    elif is_post:
                        response = await ac.post(url, **kwargs)
                    else:
                        response = await ac.request(method, url, **kwargs)

            if attempt < max_retries and response.status_code in retryable_status_codes:
                logger.warning(
                    "Transient HTTP %d from %s (attempt %d/%d), retrying in %.2fs...",
                    response.status_code,
                    url,
                    attempt + 1,
                    max_retries + 1,
                    backoff_factor * (2**attempt),
                )
                await asyncio.sleep(backoff_factor * (2**attempt))
                continue
            return response
        except (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            httpx.ConnectError,
        ) as exc:
            last_exc = exc
            if attempt < max_retries and (not is_post or retry_timeout_on_post):
                logger.warning(
                    "Transient %s requesting %s (attempt %d/%d), retrying in %.2fs...",
                    type(exc).__name__,
                    url,
                    attempt + 1,
                    max_retries + 1,
                    backoff_factor * (2**attempt),
                )
                await asyncio.sleep(backoff_factor * (2**attempt))
            else:
                raise

    if last_exc:
        raise last_exc from None
    raise RuntimeError(f"HTTP request to {url} failed after retries")


# OpenAI validation functions
async def _test_openai_lightweight_health(api_key: str) -> None:
    """Test OpenAI API key validity with lightweight check.

    Only checks if the API key is valid without consuming credits.
    Uses the /v1/models endpoint which doesn't consume credits.
    """
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        # Use /v1/models endpoint which validates the key without consuming credits
        response = await _http_request_with_retry(
            "GET",
            "https://api.openai.com/v1/models",
            headers=headers,
            timeout=30.0,
        )

        if response.status_code != 200:
            error_details = _extract_error_details(response)
            logger.error(
                f"OpenAI lightweight health check failed: {response.status_code} - {error_details}"
            )
            raise Exception(error_details)

        logger.info("OpenAI lightweight health check passed")

    except httpx.TimeoutException:
        logger.error("OpenAI lightweight health check timed out")
        raise Exception("OpenAI API request timed out") from None
    except Exception as e:
        logger.error(f"OpenAI lightweight health check failed: {str(e)}")
        raise


def _require_https_provider_endpoint(endpoint: str, provider: str) -> None:
    """Reject credential-bearing provider endpoints that do not use HTTPS."""
    parsed = urlparse(endpoint)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"The {provider} endpoint must use HTTPS")


async def _test_azure_lightweight_health(credentials: dict[str, str]) -> None:
    """Validate Azure OpenAI credentials without selecting or billing a deployment.

    Azure deployment enumeration is an Azure Resource Manager operation, not an
    Azure OpenAI data-plane operation. Both Azure OpenAI Service and Foundry
    resource roots expose authenticated, read-only model listing routes.
    """
    api_base = credentials.get("api_base")
    api_version = credentials.get("api_version")
    api_key = credentials.get("api_key")
    access_token = credentials.get("azure_ad_token")
    if not (api_key or access_token or credentials.get("client_secret")):
        raise ValueError("Azure credentials are required")
    if not api_base:
        raise ValueError("API Base is required")
    _require_https_provider_endpoint(api_base, "Azure")

    if not access_token and credentials.get("client_secret"):
        tenant_id = credentials.get("tenant_id")
        client_id = credentials.get("client_id")
        if not tenant_id or not client_id:
            raise ValueError("tenant_id and client_id are required for Azure service principal")
        token_response = await _http_request_with_retry(
            "POST",
            f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
            data={
                "client_id": client_id,
                "client_secret": credentials["client_secret"],
                "grant_type": "client_credentials",
                "scope": "https://cognitiveservices.azure.com/.default",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30.0,
        )
        if token_response.status_code != 200:
            raise Exception(_extract_error_details(token_response))
        access_token = token_response.json().get("access_token")
        if not access_token:
            raise ValueError("Azure service principal did not return an access token")

    headers = {"Content-Type": "application/json"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    else:
        headers["api-key"] = api_key or ""
    if is_azure_ai_foundry_endpoint(api_base):
        # Azure OpenAI deployments on Foundry resource roots use the OpenAI v1
        # route. The older /models/info route excludes Azure OpenAI endpoints.
        url = f"{api_base.rstrip('/')}/openai/v1/models"
        params = None
    else:
        url = f"{api_base.rstrip('/')}/openai/models"
        params = {"api-version": api_version or "2024-10-21"}
    response = await _http_request_with_retry(
        "GET",
        url,
        headers=headers,
        params=params,
        timeout=30.0,
    )
    if response.status_code != 200:
        raise Exception(_extract_error_details(response))


async def _test_openai_completion_with_tools(api_key: str, llm_model: str) -> None:
    """Test OpenAI completion with tool calling."""
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        # Simple tool calling test
        base_payload = {
            "model": llm_model,
            "messages": [{"role": "user", "content": "What tools do you have available?"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get the current weather",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "location": {"type": "string", "description": "The city and state"}
                            },
                            "required": ["location"],
                        },
                    },
                }
            ],
        }

        # Try with max_tokens first
        payload = {**base_payload, "max_tokens": 50}
        response = await _http_request_with_retry(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=45.0,
            retry_timeout_on_post=True,
        )

        # If max_tokens doesn't work, try with max_completion_tokens
        if response.status_code != 200:
            logger.warning(
                "[API] max_tokens parameter failed, trying max_completion_tokens instead"
            )
            payload = {**base_payload, "max_completion_tokens": 50}
            response = await _http_request_with_retry(
                "POST",
                "https://api.openai.com/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=45.0,
                retry_timeout_on_post=True,
            )

        if response.status_code != 200:
            error_details = _extract_error_details(response)
            logger.error(f"OpenAI completion test failed: {response.status_code} - {error_details}")
            raise Exception(error_details)

        logger.info("OpenAI completion with tool calling test passed")

    except httpx.TimeoutException:
        logger.error("OpenAI completion test timed out")
        raise Exception("Request timed out") from None
    except Exception as e:
        logger.error(f"OpenAI completion test failed: {str(e)}")
        raise


async def _test_openai_embedding(api_key: str, embedding_model: str) -> None:
    """Test OpenAI embedding generation."""
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        payload = {
            "model": embedding_model,
            "input": "test embedding",
        }

        response = await _http_request_with_retry(
            "POST",
            "https://api.openai.com/v1/embeddings",
            headers=headers,
            json=payload,
            timeout=45.0,
            retry_timeout_on_post=True,
        )

        if response.status_code != 200:
            error_details = _extract_error_details(response)
            logger.error(f"OpenAI embedding test failed: {response.status_code} - {error_details}")
            raise Exception(error_details)

        data = response.json()
        if not data.get("data") or len(data["data"]) == 0:
            raise Exception("No embedding data returned")

        logger.info("OpenAI embedding test passed")

    except httpx.TimeoutException:
        logger.error("OpenAI embedding test timed out")
        raise Exception("Request timed out") from None
    except Exception as e:
        logger.error(f"OpenAI embedding test failed: {str(e)}")
        raise


# IBM Watson validation functions
async def _test_watsonx_lightweight_health(api_key: str, endpoint: str, project_id: str) -> None:
    """Test WatsonX API key validity with lightweight check.

    Only checks if the API key is valid by getting a bearer token.
    Does not consume credits by avoiding model inference requests.
    """
    try:
        _require_https_provider_endpoint(endpoint, "watsonx")
        # Get bearer token from IBM IAM - this validates the API key without consuming credits
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                "https://iam.cloud.ibm.com/identity/token",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
                    "apikey": api_key,
                },
                timeout=10.0,  # Short timeout for lightweight check
            )

            if token_response.status_code != 200:
                error_details = _extract_error_details(token_response)
                logger.error(
                    f"IBM IAM token request failed: {token_response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            bearer_token = token_response.json().get("access_token")
            if not bearer_token:
                raise Exception("No access token received from IBM")

            logger.info("WatsonX lightweight health check passed - API key is valid")

    except httpx.TimeoutException:
        logger.error("WatsonX lightweight health check timed out")
        raise Exception("WatsonX API request timed out") from None
    except Exception as e:
        logger.error(f"WatsonX lightweight health check failed: {str(e)}")
        raise


async def _test_watsonx_completion_with_tools(
    api_key: str, llm_model: str, endpoint: str, project_id: str
) -> None:
    """Test IBM Watson completion with tool calling."""
    try:
        _require_https_provider_endpoint(endpoint, "watsonx")
        # Get bearer token from IBM IAM
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                "https://iam.cloud.ibm.com/identity/token",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
                    "apikey": api_key,
                },
                timeout=30.0,
            )

            if token_response.status_code != 200:
                error_details = _extract_error_details(token_response)
                logger.error(
                    f"IBM IAM token request failed: {token_response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            bearer_token = token_response.json().get("access_token")
            if not bearer_token:
                raise Exception("No access token received from IBM")

        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Content-Type": "application/json",
        }

        # Test completion with tools
        url = f"{endpoint}/ml/v1/text/chat"
        params = {"version": "2026-04-15"}
        payload = {
            "model_id": llm_model,
            "project_id": project_id,
            "messages": [{"role": "user", "content": "What tools do you have available?"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get the current weather",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "location": {"type": "string", "description": "The city and state"}
                            },
                            "required": ["location"],
                        },
                    },
                }
            ],
            "max_tokens": 50,
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers=headers,
                params=params,
                json=payload,
                timeout=30.0,
            )

            if response.status_code != 200:
                error_details = _extract_error_details(response)
                logger.error(
                    f"IBM Watson completion test failed: {response.status_code} - {error_details}"
                )
                # If error_details is still JSON, parse it to extract just the message
                parsed_details = _parse_json_error_message(error_details)
                raise Exception(parsed_details)

            logger.info("IBM Watson completion with tool calling test passed")

    except httpx.TimeoutException:
        logger.error("IBM Watson completion test timed out")
        raise Exception("Request timed out") from None
    except Exception as e:
        logger.error(f"IBM Watson completion test failed: {str(e)}")
        # If the error message contains JSON, parse it to extract just the message
        error_str = str(e)
        if "IBM Watson API error: " in error_str:
            json_part = error_str.split("IBM Watson API error: ", 1)[1]
            parsed_message = _parse_json_error_message(json_part)
            if parsed_message != json_part:
                raise Exception(parsed_message) from e
        raise


async def _test_watsonx_embedding(
    api_key: str, embedding_model: str, endpoint: str, project_id: str
) -> None:
    """Test IBM Watson embedding generation."""
    try:
        _require_https_provider_endpoint(endpoint, "watsonx")
        # Get bearer token from IBM IAM
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                "https://iam.cloud.ibm.com/identity/token",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
                    "apikey": api_key,
                },
                timeout=30.0,
            )

            if token_response.status_code != 200:
                error_details = _extract_error_details(token_response)
                logger.error(
                    f"IBM IAM token request failed: {token_response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            bearer_token = token_response.json().get("access_token")
            if not bearer_token:
                raise Exception("No access token received from IBM")

        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Content-Type": "application/json",
        }

        # Test embedding
        url = f"{endpoint}/ml/v1/text/embeddings"
        params = {"version": "2026-04-15"}
        payload = {
            "model_id": embedding_model,
            "project_id": project_id,
            "inputs": ["test embedding"],
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers=headers,
                params=params,
                json=payload,
                timeout=30.0,
            )

            if response.status_code != 200:
                error_details = _extract_error_details(response)
                logger.error(
                    f"IBM Watson embedding test failed: {response.status_code} - {error_details}"
                )
                # If error_details is still JSON, parse it to extract just the message
                parsed_details = _parse_json_error_message(error_details)
                raise Exception(parsed_details)

            data = response.json()
            if not data.get("results") or len(data["results"]) == 0:
                raise Exception("No embedding data returned")

            logger.info("IBM Watson embedding test passed")

    except httpx.TimeoutException:
        logger.error("IBM Watson embedding test timed out")
        raise Exception("Request timed out") from None
    except Exception as e:
        logger.error(f"IBM Watson embedding test failed: {str(e)}")
        # If the error message contains JSON, parse it to extract just the message
        error_str = str(e)
        if "IBM Watson API error: " in error_str:
            json_part = error_str.split("IBM Watson API error: ", 1)[1]
            parsed_message = _parse_json_error_message(json_part)
            if parsed_message != json_part:
                raise Exception(parsed_message) from e
        raise


# Ollama validation functions
async def _test_ollama_lightweight_health(endpoint: str) -> None:
    """Test Ollama availability with lightweight status check.

    Only checks if the endpoint returns a 200 status without fetching data.
    """
    try:
        ollama_url = transform_localhost_url(endpoint)

        async with httpx.AsyncClient() as client:
            response = await client.get(
                ollama_url,
                timeout=10.0,  # Short timeout for lightweight check
            )

            if response.status_code != 200:
                error_details = _extract_error_details(response)
                logger.error(
                    f"Ollama lightweight health check failed: {response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            logger.info("Ollama lightweight health check passed")

    except httpx.TimeoutException:
        logger.error("Ollama lightweight health check timed out")
        raise Exception("Ollama endpoint timed out") from None
    except Exception as e:
        logger.error(f"Ollama lightweight health check failed: {str(e)}")
        raise


async def _test_ollama_completion_with_tools(llm_model: str, endpoint: str) -> None:
    """Test Ollama completion with tool calling."""
    try:
        ollama_url = transform_localhost_url(endpoint)
        url = f"{ollama_url}/api/chat"

        payload = {
            "model": llm_model,
            "messages": [{"role": "user", "content": "What tools do you have available?"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get the current weather",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "location": {"type": "string", "description": "The city and state"}
                            },
                            "required": ["location"],
                        },
                    },
                }
            ],
            "stream": False,
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                json=payload,
                timeout=60.0,  # Increased timeout for Ollama when potentially busy
            )

            if response.status_code != 200:
                error_details = _extract_error_details(response)
                logger.error(
                    f"Ollama completion test failed: {response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            logger.info("Ollama completion with tool calling test passed")

    except httpx.TimeoutException:
        logger.error("Ollama completion test timed out")
        raise httpx.TimeoutException("Ollama is busy or model inference timed out") from None
    except Exception as e:
        logger.error(f"Ollama completion test failed: {str(e)}")
        raise


async def _test_ollama_embedding(embedding_model: str, endpoint: str) -> None:
    """Test Ollama embedding generation."""
    try:
        ollama_url = transform_localhost_url(endpoint)
        url = f"{ollama_url}/api/embeddings"

        payload = {
            "model": embedding_model,
            "prompt": "test embedding",
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                json=payload,
                timeout=60.0,  # Increased timeout for Ollama when potentially busy
            )

            if response.status_code != 200:
                error_details = _extract_error_details(response)
                logger.error(
                    f"Ollama embedding test failed: {response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            data = response.json()
            if not data.get("embedding"):
                raise Exception("No embedding data returned")

            logger.info("Ollama embedding test passed")

    except httpx.TimeoutException:
        logger.error("Ollama embedding test timed out")
        raise httpx.TimeoutException("Ollama is busy or embedding generation timed out") from None
    except Exception as e:
        logger.error(f"Ollama embedding test failed: {str(e)}")
        raise


# Anthropic validation functions
async def _test_anthropic_lightweight_health(api_key: str) -> None:
    """Test Anthropic API key validity with lightweight check.

    Only checks if the API key is valid without consuming credits.
    Uses the /v1/models endpoint which doesn't consume credits.
    """
    try:
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

        response = await _http_request_with_retry(
            "GET",
            "https://api.anthropic.com/v1/models",
            headers=headers,
            timeout=30.0,
        )

        if response.status_code != 200:
            error_details = _extract_error_details(response)
            logger.error(
                f"Anthropic lightweight health check failed: {response.status_code} - {error_details}"
            )
            raise Exception(error_details)

        logger.info("Anthropic lightweight health check passed")

    except httpx.TimeoutException:
        logger.error("Anthropic lightweight health check timed out")
        raise Exception("Anthropic API request timed out") from None
    except Exception as e:
        logger.error(f"Anthropic lightweight health check failed: {str(e)}")
        raise


async def _test_anthropic_completion_with_tools(api_key: str, llm_model: str) -> None:
    """Test Anthropic completion with tool calling."""
    try:
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

        # Simple tool calling test with Anthropic's format
        payload = {
            "model": llm_model,
            "max_tokens": 50,
            "messages": [{"role": "user", "content": "What tools do you have available?"}],
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Get the current weather",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "location": {"type": "string", "description": "The city and state"}
                        },
                        "required": ["location"],
                    },
                }
            ],
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers=headers,
                json=payload,
                timeout=30.0,
            )

            if response.status_code != 200:
                error_details = _extract_error_details(response)
                logger.error(
                    f"Anthropic completion test failed: {response.status_code} - {error_details}"
                )
                raise Exception(error_details)

            logger.info("Anthropic completion with tool calling test passed")

    except httpx.TimeoutException:
        logger.error("Anthropic completion test timed out")
        raise Exception("Request timed out") from None
    except Exception as e:
        logger.error(f"Anthropic completion test failed: {str(e)}")
        raise
