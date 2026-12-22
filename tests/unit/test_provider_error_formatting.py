"""Unit tests for provider error message formatting helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from api.provider_validation import (
    context_window_token_counts,
    format_provider_error_message,
    is_context_window_error,
    is_generic_upstream_error,
    is_provider_credential_error,
    is_provider_truncated_response_error,
    looks_like_provider_error_content,
    resolve_chat_stream_error_message,
    sanitize_provider_error_content,
)


def test_parse_ibm_iam_error_message():
    raw = (
        'Failed to authenticate with IBM Watson: {"errorCode":"BXNIM0415E",'
        '"errorMessage":"Provided API key could not be found.",'
        '"context":{"requestId":"abc","url":"https://iam.cloud.ibm.com"}}'
    )
    assert format_provider_error_message(raw) == "Provided API key is Invalid."


def test_format_dedupes_identical_auth_failures_with_different_request_ids():
    first = (
        'Failed to authenticate with IBM Watson: {"errorCode":"BXNIM0415E",'
        '"errorMessage":"Provided API key could not be found.",'
        '"context":{"requestId":"req-1"}}'
    )
    second = (
        'Failed to authenticate with IBM Watson: {"errorCode":"BXNIM0415E",'
        '"errorMessage":"Provided API key could not be found.",'
        '"context":{"requestId":"req-2"}}'
    )
    assert format_provider_error_message(first) == format_provider_error_message(second)


def test_format_extracts_json_with_trailing_text():
    raw = (
        "Failed to initialize IBM WatsonX embedding model: Attempt of authenticating "
        "connection to service failed, please validate your credentials. Error: "
        '{"errorCode":"BXNIM0415E","errorMessage":"Provided API key could not be found.",'
        '"context":{"requestId":"abc"}} '
        "IBM WatsonX requires additional configuration parameters. "
        "An error occurred while generating a response."
    )
    assert format_provider_error_message(raw) == "Provided API key is Invalid."
    assert "{" not in sanitize_provider_error_content(raw)


def test_is_provider_credential_error():
    assert is_provider_credential_error("Incorrect API key provided")
    assert is_provider_credential_error("Provided API key could not be found.")
    assert is_provider_credential_error("Provided API key is disabled.")
    assert is_provider_credential_error(json.dumps({"errorMessage": "api key revoked"}))
    assert is_provider_credential_error("401, message='Unauthorized', url='http://x/v1/chat'")
    assert is_provider_credential_error("Error code: 401 - Unauthorized")
    assert is_provider_credential_error('{"detail":"Unauthorized"}')
    assert is_provider_credential_error("litellm.AuthenticationError: Unauthorized")
    assert not is_provider_credential_error("Rate limit exceeded")


def test_disabled_watsonx_key_embedding_dump_is_credential_error():
    """Langflow embedding failures for disabled keys omit 'failed to authenticate'."""
    raw = (
        "Error running graph: Error building Component Embedding Model: "
        "Failed to initialize IBM WatsonX embedding model: Attempt of authenticating "
        "connection to service failed, please validate your credentials. Error: "
        '{"errorCode":"BXNIM0420E","errorMessage":"Provided API key is disabled."}'
    )
    cleaned = sanitize_provider_error_content(raw)
    assert is_provider_credential_error(raw) or is_provider_credential_error(cleaned)
    assert cleaned == "Provided API key is disabled."
    assert "{" not in cleaned


def test_strip_error_label_prefixes_without_json():
    assert (
        format_provider_error_message(
            "Error running graph: Error building Component Language Model: Rate limit exceeded"
        )
        == "Rate limit exceeded"
    )
    # Bare "Error: …" is preserved (no label after Error).
    assert format_provider_error_message("Error: boom") == "Error: boom"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (case["text"], case["expected"])
        for case in json.loads(
            (
                Path(__file__).parents[1] / "fixtures" / "provider_error_content_cases.json"
            ).read_text()
        )
    ],
)
def test_shared_provider_error_content_cases(text, expected):
    assert looks_like_provider_error_content(text) is expected


def test_rate_limit_content_length_boundary():
    prefix = "Rate limit headers "
    assert looks_like_provider_error_content(f"  {prefix}{'a' * (300 - len(prefix))}  ")
    assert not looks_like_provider_error_content(f"{prefix}{'a' * (301 - len(prefix))}")
    assert looks_like_provider_error_content(f"{prefix}{'😀' * (300 - len(prefix))}")
    assert not looks_like_provider_error_content(f"{'a' * 301} HTTP 429: rate limit")
    assert looks_like_provider_error_content(f"{'a' * 301} Error: rate limit")


def test_looks_like_provider_error_content():
    assert looks_like_provider_error_content("Error: boom")
    assert looks_like_provider_error_content("An unknown error occurred.")
    assert looks_like_provider_error_content(
        'Failed to authenticate: {"errorMessage":"Provided API key could not be found."}'
    )
    assert not looks_like_provider_error_content("OpenRAG is an open-source package.")
    assert not looks_like_provider_error_content(
        "Unauthorized absence may be treated as disciplinary."
    )
    assert not looks_like_provider_error_content(
        "Unauthorized access to payroll records is prohibited."
    )
    assert looks_like_provider_error_content("Error: unauthorized")
    assert looks_like_provider_error_content("Unauthorized: Access token is expired")
    assert not looks_like_provider_error_content(
        "Key features of the MCP Gateway include routing, rate limiting, and quotas."
    )
    assert not looks_like_provider_error_content(
        "Minimum responsibilities include routing, rate limits, and audit trails."
    )
    assert looks_like_provider_error_content("Rate limit exceeded, retry in 30s.")
    assert looks_like_provider_error_content("HTTP 429: rate limit")
    assert looks_like_provider_error_content("OpenAI rate limit reached.")
    assert looks_like_provider_error_content("rate limit: too many requests")
    assert looks_like_provider_error_content(
        "Error from provider: You have exceeded your rate limit. Please try again later."
    )
    assert is_generic_upstream_error("An unknown error occurred.")


def test_looks_like_provider_error_content_reads_the_sdk_python_dict():
    """The OpenAI SDK prints the body as a Python dict, which is how Langflow relays it."""
    assert looks_like_provider_error_content(
        "Error code: 400 - {'error': {'message': \"This model's maximum context length is "
        "512 tokens.\", 'code': 'context_length_exceeded'}}"
    )
    assert not looks_like_provider_error_content(
        "Send {'message': 'hello', 'user': 'ana'} as the request body."
    )


_BENIGN_ERROR_KEY_TEXTS = [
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
]
_SDK_ERROR_TEXTS = [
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
]


@pytest.mark.parametrize("text", _BENIGN_ERROR_KEY_TEXTS)
def test_looks_like_provider_error_content_ignores_bare_error_keys(text):
    assert not looks_like_provider_error_content(text)


@pytest.mark.parametrize("text", _SDK_ERROR_TEXTS)
def test_looks_like_provider_error_content_requires_sdk_prefix_and_key(text):
    assert looks_like_provider_error_content(text)


def test_resolve_chat_stream_error_message_keeps_generic_without_probing():
    # Sync helper must not probe — that stays in the async path.
    assert (
        resolve_chat_stream_error_message("An unknown error occurred.")
        == "An unknown error occurred."
    )


@pytest.mark.asyncio
async def test_resolve_chat_stream_error_message_async_probes_llm_on_generic(monkeypatch):
    async def fake_llm_probe():
        return (
            "Model 'ibm/granite-4-h-small' was not found. "
            "This model may be unsupported, deprecated, or removed."
        )

    async def fake_cred_probe():
        raise AssertionError("must prefer LLM probe over credential probe")

    monkeypatch.setattr(
        "api.provider_validation.probe_chat_llm_error",
        fake_llm_probe,
    )
    monkeypatch.setattr(
        "api.provider_validation.probe_provider_credential_error",
        fake_cred_probe,
    )

    from api.provider_validation import resolve_chat_stream_error_message_async

    assert "granite-4-h-small" in await resolve_chat_stream_error_message_async(
        "An unknown error occurred."
    )


@pytest.mark.asyncio
async def test_resolve_chat_stream_error_message_async_falls_back_to_credentials(
    monkeypatch,
):
    async def fake_llm_probe():
        return None

    async def fake_cred_probe():
        return "Provided API key is disabled."

    monkeypatch.setattr(
        "api.provider_validation.probe_chat_llm_error",
        fake_llm_probe,
    )
    monkeypatch.setattr(
        "api.provider_validation.probe_provider_credential_error",
        fake_cred_probe,
    )

    from api.provider_validation import resolve_chat_stream_error_message_async

    assert (
        await resolve_chat_stream_error_message_async("An unknown error occurred.")
        == "Provided API key is disabled."
    )


@pytest.mark.asyncio
async def test_resolve_chat_stream_error_message_async_keeps_specific_errors(monkeypatch):
    async def fake_probe():
        raise AssertionError("must not probe specific errors")

    monkeypatch.setattr(
        "api.provider_validation.probe_chat_llm_error",
        fake_probe,
    )
    monkeypatch.setattr(
        "api.provider_validation.probe_provider_credential_error",
        fake_probe,
    )

    from api.provider_validation import resolve_chat_stream_error_message_async

    assert (
        await resolve_chat_stream_error_message_async("Rate limit exceeded")
        == "Rate limit exceeded"
    )


@pytest.mark.asyncio
async def test_probe_chat_llm_error_surfaces_missing_model(monkeypatch):
    class FakeProvider:
        def __init__(self):
            self.api_key = "wx-ok"
            self.endpoint = "https://us-south.ml.cloud.ibm.com"
            self.project_id = "proj"

    class FakeConfig:
        class agent:
            llm_provider = "watsonx"
            llm_model = "ibm/granite-4-h-small"

        def get_llm_provider_config(self):
            return FakeProvider()

    async def fake_validate(**kwargs):
        assert kwargs.get("test_completion") is True
        assert kwargs.get("llm_model") == "ibm/granite-4-h-small"
        assert kwargs.get("embedding_model") is None
        raise Exception(
            "Model 'ibm/granite-4-h-small' was not found. "
            "This model may be unsupported, deprecated, or removed."
        )

    monkeypatch.setattr("config.settings.get_openrag_config", lambda: FakeConfig())
    monkeypatch.setattr("api.provider_validation.validate_provider_setup", fake_validate)

    from api.provider_validation import probe_chat_llm_error

    result = await probe_chat_llm_error()
    assert result is not None
    assert "granite-4-h-small" in result
    assert "not found" in result.lower()


@pytest.mark.asyncio
async def test_resolve_ingest_error_message_probes_generic_embedding_with_credentials(
    monkeypatch,
):
    """Opaque Langflow failures must expose missing Azure deployments.

    Generic LiteLLM providers store their connection fields in ``credentials``
    rather than legacy ``api_key`` / ``endpoint`` attributes.
    """

    credentials = {
        "api_key": "azure-key",
        "api_base": "https://example.openai.azure.com",
        "api_version": "2025-01-01-preview",
    }

    class GenericProvider:
        configured = True

    class FakeProviders:
        custom = {"azure": GenericProvider()}
        openai = None
        anthropic = None
        watsonx = None
        ollama = None

        def credential_values(self, provider, *, kind="chat"):
            assert provider == "azure"
            return dict(credentials)

    class FakeConfig:
        class knowledge:
            embedding_provider = "azure"
            embedding_model = "missing-embedding-deployment"

        class agent:
            llm_provider = "azure"
            llm_model = "missing-chat-deployment"

        providers = FakeProviders()

        def get_embedding_provider_config(self):
            return self.providers.custom["azure"]

        def get_llm_provider_config(self):
            return self.providers.custom["azure"]

    calls = []

    async def fake_validate(**kwargs):
        calls.append(kwargs)
        assert kwargs["embedding_model"] == "missing-embedding-deployment"
        assert kwargs["credentials"] == credentials
        raise Exception("The API deployment for this resource does not exist.")

    monkeypatch.setattr("config.settings.get_openrag_config", lambda: FakeConfig())
    monkeypatch.setattr("api.provider_validation.validate_provider_setup", fake_validate)

    from api.provider_validation import resolve_ingest_error_message

    result = await resolve_ingest_error_message("Server disconnected without sending a response.")

    assert result == "The API deployment for this resource does not exist."
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ingest_recovery_probes_request_embedding_credentials(monkeypatch):
    """The embedding probes must ask for the *embedding* endpoint's credentials.

    A provider that serves chat and embeddings from separate endpoints (Red Hat
    OpenShift AI) narrows ``credential_values`` by ``kind``; probing the
    embedding model against the chat endpoint would report a bogus "model not
    found" and hide the real embedding-endpoint failure.
    """

    by_kind = {
        "chat": {"api_key": "token", "api_base": "https://chat.example/v1"},
        "embedding": {"api_key": "token", "api_base": "https://embed.example/v1"},
    }

    class GenericProvider:
        configured = True

    class FakeProviders:
        custom = {"rhoai": GenericProvider()}
        openai = None
        anthropic = None
        watsonx = None
        ollama = None

        def credential_values(self, provider, *, kind="chat"):
            assert provider == "rhoai"
            return dict(by_kind[kind])

    class FakeConfig:
        class knowledge:
            embedding_provider = "rhoai"
            embedding_model = "granite-embedding"

        class agent:
            llm_provider = "rhoai"
            llm_model = "granite-chat"

        providers = FakeProviders()

        def get_embedding_provider_config(self):
            return self.providers.custom["rhoai"]

        def get_llm_provider_config(self):
            return self.providers.custom["rhoai"]

    calls = []

    async def fake_validate(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr("config.settings.get_openrag_config", lambda: FakeConfig())
    monkeypatch.setattr("api.provider_validation.validate_provider_setup", fake_validate)

    from api.provider_validation import (
        probe_chat_llm_error,
        probe_embedding_error,
        probe_provider_credential_error,
    )

    assert await probe_embedding_error() is None
    assert await probe_chat_llm_error() is None
    assert await probe_provider_credential_error() is None

    # probe_embedding_error, probe_chat_llm_error, then the credential probe's
    # single rhoai candidate (the embedding row is checked first, so it wins).
    assert [c["credentials"]["api_base"] for c in calls] == [
        "https://embed.example/v1",
        "https://chat.example/v1",
        "https://embed.example/v1",
    ]
    assert [c["endpoint"] for c in calls] == [
        "https://embed.example/v1",
        "https://chat.example/v1",
        "https://embed.example/v1",
    ]


@pytest.mark.asyncio
async def test_probe_chat_llm_error_uses_generic_provider_credentials(monkeypatch):
    credentials = {
        "api_key": "azure-key",
        "api_base": "https://example.openai.azure.com",
        "api_version": "2025-01-01-preview",
    }

    class GenericProvider:
        configured = True

    class FakeProviders:
        custom = {"azure": GenericProvider()}

        def credential_values(self, provider, *, kind="chat"):
            assert provider == "azure"
            return dict(credentials)

    class FakeConfig:
        class agent:
            llm_provider = "azure"
            llm_model = "missing-chat-deployment"

        providers = FakeProviders()

        def get_llm_provider_config(self):
            return self.providers.custom["azure"]

    async def fake_validate(**kwargs):
        assert kwargs["llm_model"] == "missing-chat-deployment"
        assert kwargs["credentials"] == credentials
        raise Exception("DeploymentNotFound: missing-chat-deployment")

    monkeypatch.setattr("config.settings.get_openrag_config", lambda: FakeConfig())
    monkeypatch.setattr("api.provider_validation.validate_provider_setup", fake_validate)

    from api.provider_validation import probe_chat_llm_error

    assert await probe_chat_llm_error() == "DeploymentNotFound: missing-chat-deployment"


@pytest.mark.asyncio
async def test_resolve_ingest_error_message_probes_credentials_on_disconnect(monkeypatch):
    async def fake_none():
        return None

    async def fake_cred_probe():
        return "Provided API key could not be found."

    monkeypatch.setattr("api.provider_validation.probe_embedding_error", fake_none)
    monkeypatch.setattr("api.provider_validation.probe_chat_llm_error", fake_none)
    monkeypatch.setattr(
        "api.provider_validation.probe_provider_credential_error",
        fake_cred_probe,
    )

    from api.provider_validation import resolve_ingest_error_message

    assert (
        await resolve_ingest_error_message("Server disconnected without sending a response.")
        == "Provided API key could not be found."
    )


@pytest.mark.asyncio
async def test_resolve_ingest_error_message_keeps_disconnect_when_probe_clean(monkeypatch):
    async def fake_probe():
        return None

    monkeypatch.setattr("api.provider_validation.probe_embedding_error", fake_probe)
    monkeypatch.setattr("api.provider_validation.probe_chat_llm_error", fake_probe)
    monkeypatch.setattr(
        "api.provider_validation.probe_provider_credential_error",
        fake_probe,
    )

    from api.provider_validation import resolve_ingest_error_message

    raw = "Server disconnected without sending a response."
    assert await resolve_ingest_error_message(raw) == raw


@pytest.mark.asyncio
async def test_resolve_ingest_error_message_prefers_model_over_mislabeled_api_key(
    monkeypatch,
):
    """Langflow often says API key invalid when the chat/LLM model is missing."""

    async def fake_none():
        return None

    async def fake_llm_probe():
        return (
            "Model 'ibm/granite-4-h-small' was not found. "
            "This model may be unsupported, deprecated, or removed."
        )

    async def fake_cred_probe():
        raise AssertionError("credential probe must not run after LLM model diagnosis")

    monkeypatch.setattr("api.provider_validation.probe_embedding_error", fake_none)
    monkeypatch.setattr("api.provider_validation.probe_chat_llm_error", fake_llm_probe)
    monkeypatch.setattr(
        "api.provider_validation.probe_provider_credential_error",
        fake_cred_probe,
    )

    from api.provider_validation import resolve_ingest_error_message

    result = await resolve_ingest_error_message("API key is invalid")
    assert "granite-4-h-small" in result
    assert "not found" in result.lower()


@pytest.mark.asyncio
async def test_probe_checks_non_selected_providers_with_keys(monkeypatch):
    """Revoked watsonx must be detected even when openai is the selected provider."""

    class FakeProvider:
        def __init__(self, api_key="", endpoint=None, project_id=None):
            self.api_key = api_key
            self.endpoint = endpoint
            self.project_id = project_id

    class FakeConfig:
        class knowledge:
            embedding_provider = "openai"
            embedding_model = "text-embedding-3-small"

        class agent:
            llm_provider = "openai"
            llm_model = "gpt-4o-mini"

        class providers:
            openai = FakeProvider(api_key="sk-ok")
            anthropic = FakeProvider()
            watsonx = FakeProvider(api_key="bad-watsonx", project_id="proj")
            ollama = FakeProvider()

        def get_embedding_provider_config(self):
            return self.providers.openai

        def get_llm_provider_config(self):
            return self.providers.openai

    async def fake_validate(**kwargs):
        if kwargs.get("provider") == "watsonx":
            raise Exception("Provided API key could not be found.")

    monkeypatch.setattr("config.settings.get_openrag_config", lambda: FakeConfig())
    monkeypatch.setattr("api.provider_validation.validate_provider_setup", fake_validate)

    from api.provider_validation import probe_provider_credential_error

    assert await probe_provider_credential_error() == "Provided API key is Invalid."


@pytest.mark.parametrize(
    "text",
    [
        "This model's maximum context length is 32768 tokens. However, you requested 0 "
        "output tokens and your prompt contains at least 32769 input tokens",
        '{"error": {"code": "context_length_exceeded"}}',
        "ContextWindowExceededError: litellm.ContextWindowExceededError: ...",
        "prompt is too long: 210000 tokens > 200000 maximum",
        # An oversized chunk sent for embedding (tracker issue 93001).
        "This model's maximum context length is 512 tokens. However, you requested 548 "
        "tokens in the input for embedding generation.",
        # Wordings LiteLLM recognises without always raising its typed error.
        "the request exceeds the available context size, try increasing it",
        "Input tokens exceed the configured limit of 272000 tokens.",
        "The input token count exceeds the maximum number of tokens allowed (1048575).",
    ],
)
def test_is_context_window_error(text):
    """Recognize the context-window error wordings used by supported providers."""
    assert is_context_window_error(text)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "Incorrect API key provided",
        "The model `x` does not exist",
        "rate limit",
        # A limit on tokens per minute is the provider's, not this request's.
        "Rate limit reached: limit 30000 tokens per min, requested 31000",
    ],
)
def test_is_context_window_error_rejects_other_failures(text):
    """Distinguish context-window overflow from credentials and rate-limit failures."""
    assert not is_context_window_error(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # watsonx.ai / vLLM embeddings, as reported in tracker issue 93001.
        (
            "This model's maximum context length is 512 tokens. However, you requested 548 "
            "tokens in the input for embedding generation.",
            (512, 548),
        ),
        # vLLM chat also says "requested 0 output tokens": not the prompt's size.
        (
            "This model's maximum context length is 32768 tokens. However, you requested 0 "
            "output tokens and your prompt contains at least 32769 input tokens",
            (32768, 32769),
        ),
        (
            "This model's maximum context length is 8192 tokens, however you requested 9000 "
            "tokens (9000 in your prompt; 0 for the completion).",
            (8192, 9000),
        ),
        (
            "This model's maximum context length is 4097 tokens. However, your messages "
            "resulted in 4275 tokens. Please reduce the length of the messages.",
            (4097, 4275),
        ),
        ("prompt is too long: 210000 tokens > 200000 maximum", (200000, 210000)),
        # Stated limit, unstated size: half an answer beats a guessed one.
        ("This model's maximum context length is 512 tokens.", (512, None)),
        ('{"error": {"code": "context_length_exceeded"}}', (None, None)),
        (None, (None, None)),
    ],
)
def test_context_window_token_counts(text, expected):
    """Extract stated input limits and counts without mistaking output tokens for input."""
    assert context_window_token_counts(text) == expected


_EMBEDDING_OVERFLOW = (
    "watsonx/intfloat/multilingual-e5-large: Invalid input argument for Model "
    "'intfloat/multilingual-e5-large': This model's maximum context length is 512 tokens. "
    "However, you requested 548 tokens in the input for embedding generation. Please reduce "
    "the length of the input."
)
#: How the OpenAI SDK prints a gateway error: a Python dict, not JSON.
_SDK_ERROR = (
    f"Error code: 400 - {{'error': {{'message': \"{_EMBEDDING_OVERFLOW}\", "
    "'type': 'invalid_request_error', 'code': 'context_length_exceeded'}}"
)


@pytest.mark.parametrize(
    "raw",
    [
        _SDK_ERROR,
        "Error building Component OpenSearch (Multi-Model Multi-Embedding): \n\n" + _SDK_ERROR,
        "Error code: 400 - " + json.dumps({"error": {"message": _EMBEDDING_OVERFLOW}}),
        _EMBEDDING_OVERFLOW,
    ],
    ids=["sdk-dict", "langflow-wrapped", "json", "bare"],
)
def test_sanitize_keeps_the_providers_sentence_whatever_wraps_it(raw):
    """The dict form used to collapse to "502 -", which is all the file's error showed."""
    assert sanitize_provider_error_content(raw) == _EMBEDDING_OVERFLOW


def test_sanitize_reads_a_python_dict_quoted_either_way():
    """Preserve apostrophes and quotes when extracting an SDK dictionary message."""
    raw = (
        "Error code: 404 - {'error': {'message': 'The model `e5` doesn\\'t exist, "
        "said \"the API\"', 'type': 'api_error'}}"
    )
    assert sanitize_provider_error_content(raw) == 'The model `e5` doesn\'t exist, said "the API"'


@pytest.mark.parametrize(
    "raw",
    [
        "Error code: 502 - {'error': <Response [502]>}",
        "502 - {not json",
        "Error code: 502 - {'error': {'type': 'api_error'}}",
    ],
)
def test_sanitize_never_passes_off_a_bare_status_code_as_the_message(raw):
    """Use the fallback when an unreadable error body leaves only a status code."""
    assert sanitize_provider_error_content(raw) == "An error occurred while generating a response."


@pytest.mark.asyncio
async def test_resolve_ingest_error_message_keeps_the_gateway_error_langflow_relayed():
    """No probe is needed for it: the provider already said exactly what is wrong."""
    from api.provider_validation import resolve_ingest_error_message

    raw = "Error building Component OpenSearch (Multi-Model Multi-Embedding): \n\n" + _SDK_ERROR

    assert await resolve_ingest_error_message(raw) == _EMBEDDING_OVERFLOW


_KUBE_RBAC_PROXY_CUTOFF = (
    "MidStreamFallbackError: litellm.MidStreamFallbackError: litellm.APIConnectionError: "
    "APIConnectionError: Hosted_vllmException - Response payload is not completed: "
    "<TransferEncodingError: 400, message='Not enough data to satisfy transfer length header.'>"
)


@pytest.mark.parametrize(
    "text",
    [
        _KUBE_RBAC_PROXY_CUTOFF,
        "ClientPayloadError: Response payload is not completed",
        "httpx.RemoteProtocolError: peer closed connection (incomplete chunked read)",
    ],
)
def test_is_provider_truncated_response_error(text):
    assert is_provider_truncated_response_error(text)


@pytest.mark.parametrize(
    "text",
    [None, "", "Incorrect API key provided", "Connection refused", "maximum context length"],
)
def test_is_provider_truncated_response_error_rejects_other_failures(text):
    assert not is_provider_truncated_response_error(text)


def test_looks_like_provider_error_content_scales_linearly_with_repeated_prefixes():
    import time

    text = "Error code: 400 - {} " * 4000
    start = time.perf_counter()
    assert not looks_like_provider_error_content(text)
    assert time.perf_counter() - start < 0.5


def test_looks_like_provider_error_content_separator_does_not_backtrack():
    import time

    text = "error code: 400" + " " * 20000
    start = time.perf_counter()
    assert not looks_like_provider_error_content(text)
    assert time.perf_counter() - start < 0.2


def test_looks_like_provider_error_content_unterminated_candidates_stay_linear():
    import time

    text = "Error code: 400 - {'a " * 6000
    start = time.perf_counter()
    looks_like_provider_error_content(text)
    assert time.perf_counter() - start < 0.5


_TWO_UNFINISHED_THEN_SDK_ERROR = (
    'Error code: 400 - {"message": "unfinished\n'
    "Error code: 400 - {'message': 'unfinished\n"
    "Error code: 500 - {'error': {'message': 'Bad request'}}"
)


def test_looks_like_provider_error_content_short_unterminated_candidates_keep_budget():
    # Each incomplete object is charged for what was scanned, not the whole window,
    # so two short ones cannot exhaust the budget before the real error is reached.
    assert looks_like_provider_error_content(_TWO_UNFINISHED_THEN_SDK_ERROR)


def test_has_sdk_error_body_charges_actual_scan_work():
    from api.provider_validation import _sdk_object_has_error_key

    text = "error code: 400 - {'a"
    start = text.index("{")
    found, resume, scanned = _sdk_object_has_error_key(text, start)
    # No later prefix, so nothing more to find: resume at the end, charged for the distance.
    assert (found, resume, scanned) == (False, len(text), len(text) - start)


def test_looks_like_provider_error_content_deeply_nested_json_does_not_raise():
    assert not looks_like_provider_error_content("{" + '"a":{' * 100000)


def test_looks_like_provider_error_content_hundreds_of_unfinished_candidates_keep_real_error():
    import time

    real = "Error code: 500 - {'error': {'message': 'Bad request'}}"
    text = ("Error code: 400 - {'a " * 378) + real
    start = time.perf_counter()
    assert looks_like_provider_error_content(text)
    assert time.perf_counter() - start < 0.5


def test_looks_like_provider_error_content_many_unfinished_candidates_alone_are_not_errors():
    assert not looks_like_provider_error_content("Error code: 400 - {'a " * 378)


@pytest.mark.parametrize(
    "text",
    [
        '{"error": {"message": "We could not parse the JSON body of your request", '
        '"type": "invalid_request_error", "code": null}}',
        '{"error": {"message": "Too many requests", "type": "rate_limit_error", "code": null}}',
    ],
)
def test_looks_like_provider_error_content_flags_typed_raw_envelopes(text):
    assert looks_like_provider_error_content(text)


@pytest.mark.parametrize(
    "text",
    [
        '{"error": {"code": "not_found_example"}}',
        '{"error": "not found"}',
        "Example: {'error': 'not found'}",
    ],
)
def test_looks_like_provider_error_content_keeps_unknown_envelopes_as_replies(text):
    assert not looks_like_provider_error_content(text)


@pytest.mark.parametrize(
    "text",
    [
        "Error code: 400 - {'message': \"see Error code: 500 - {'error': 'x'}\"}",
        'Error code: 400 - {"message": "see Error code: 500 - {\\"error\\": \\"x\\"}"}',
        "Error code: 400 - {'message': 'quoted Error code: 500 - {', 'note': 'x'}",
    ],
)
def test_looks_like_provider_error_content_ignores_sdk_prefix_inside_quoted_value(text):
    assert not looks_like_provider_error_content(text)


@pytest.mark.parametrize(
    "text",
    [
        # Outer object is complete and carries the error key after the quoted prefix.
        "Error code: 400 - {'message': \"see Error code: 500 - {\", 'error': 'x'}",
        # Outer object is unterminated: recover at the quoted prefix, which is a real error.
        "Error code: 400 - {'message': 'unfinished Error code: 500 - {'error': {'message': 'x'}}",
        # Unquoted prefix ends an unfinished outer object and is then scanned itself.
        "Error code: 400 - {'a Error code: 500 - {'error': 'x'}",
    ],
)
def test_looks_like_provider_error_content_recovers_after_quoted_or_unfinished_prefix(text):
    assert looks_like_provider_error_content(text)


def test_looks_like_provider_error_content_gateway_error_frame_relayed_as_text():
    import json

    envelope = {
        "error": {
            "message": "The model server closed the connection",
            "type": "api_error",
            "code": "upstream_error",
            "provider": "openai",
            "model": "gpt-4o",
        }
    }
    assert looks_like_provider_error_content(json.dumps(envelope))
    assert looks_like_provider_error_content("data: " + json.dumps(envelope) + "\n\n")
    assert looks_like_provider_error_content(
        json.dumps({"error": {**envelope["error"], "type": "x", "code": "upstream_auth_error"}})
    )


def test_gateway_error_frame_is_recognized_as_emitted():
    from services.llm_gateway import _error_frame

    assert looks_like_provider_error_content(_error_frame("boom", "openai", "gpt-4o"))


def test_looks_like_provider_error_content_bare_error_key_is_still_not_enough():
    assert not looks_like_provider_error_content(
        '{"error": {"message": "x", "provider": "openai"}}'
    )
