"""Exercise the OpenAI tool probe through its HTTP request helper."""

import json

import httpx
import pytest

from api import provider_validation

_TOOL_CONFLICT = (
    "Function tools with reasoning_effort are not supported for gpt-6.1-sol in "
    "/v1/chat/completions. To use function tools, use /v1/responses or set "
    "reasoning_effort to 'none'."
)
_TOKEN_ERROR = "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."


def _mock_openai(monkeypatch, replies):
    requests = []
    responses = iter(replies)

    def respond(request):
        requests.append(request)
        status, message = next(responses)
        return httpx.Response(status, json={"error": {"message": message}} if message else {})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda: real_client(transport=transport))
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_token_error", [False, True])
async def test_probe_uses_responses_for_function_tools_with_reasoning(
    monkeypatch, initial_token_error
):
    replies = [(400, _TOKEN_ERROR)] if initial_token_error else []
    requests = _mock_openai(monkeypatch, [*replies, (400, _TOOL_CONFLICT), (200, None)])

    await provider_validation._test_openai_completion_with_tools("probe-key", "gpt-6.1-sol")

    assert [r.url.path for r in requests] == [
        *["/v1/chat/completions"] * (1 + initial_token_error),
        "/v1/responses",
    ]
    first = json.loads(requests[0].content)
    fallback = json.loads(requests[-1].content)
    assert requests[-1].headers["Authorization"] == "Bearer probe-key"
    assert fallback == {
        "model": first["model"],
        "input": first["messages"],
        "tools": [{"type": "function", **first["tools"][0]["function"]}],
        "max_output_tokens": 50,
        "store": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_token_error", [False, True])
async def test_chat_compatible_probe_retains_existing_token_handling(
    monkeypatch, initial_token_error
):
    replies = [(400, _TOKEN_ERROR)] if initial_token_error else []
    requests = _mock_openai(monkeypatch, [*replies, (200, None)])

    await provider_validation._test_openai_completion_with_tools("probe-key", "gpt-4o")

    assert [r.url.path for r in requests] == ["/v1/chat/completions"] * (1 + initial_token_error)
    assert json.loads(requests[0].content)["max_tokens"] == 50
    if initial_token_error:
        assert json.loads(requests[1].content)["max_completion_tokens"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning_conflict", [False, True])
async def test_probe_reports_non_success_without_assuming_responses_work(
    monkeypatch, reasoning_conflict
):
    initial_error = _TOOL_CONFLICT if reasoning_conflict else _TOKEN_ERROR
    requests = _mock_openai(monkeypatch, [(400, initial_error), (401, "Invalid API key")])

    with pytest.raises(Exception, match="Invalid API key"):
        await provider_validation._test_openai_completion_with_tools("probe-key", "gpt-6.1-sol")

    assert requests[-1].url.path == (
        "/v1/responses" if reasoning_conflict else "/v1/chat/completions"
    )
