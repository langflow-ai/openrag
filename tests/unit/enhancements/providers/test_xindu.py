"""The optional gateway follows the normal catalogue and credential path."""

import httpx
import pytest

from config.config_manager import OpenRAGConfig
from config.model_providers import visible_provider_keys
from enhancements.providers import xindu
from enhancements.providers.registry import list_cluster_models_for
from services.llm_gateway import LlmGatewayError, resolve_call
from services.model_catalog import catalog, secret_field_keys

OPENAI_FIXTURE = "unrelated"
XINDU_FIXTURE = "fixture-key"


def test_xindu_is_an_oss_chat_provider_with_an_independent_key(monkeypatch):
    monkeypatch.setenv("OPENRAG_RUN_MODE", "oss")
    assert "xindu" in visible_provider_keys("oss")
    for mode in ("saas", "on_prem"):
        assert "xindu" not in visible_provider_keys(mode)
    entry = next(item for item in catalog()["providers"] if item["key"] == "xindu")
    assert entry["discovers_models"] and not entry["embedding_models"]
    assert entry["discovers_embedding_models"] is False
    assert secret_field_keys("xindu") == {"api_key"}

    config = OpenRAGConfig.from_dict({})
    config.providers.openai.api_key = OPENAI_FIXTURE
    config.providers.set_credentials("xindu", {"api_key": " "})
    with pytest.raises(LlmGatewayError, match="not configured"):
        resolve_call("xindu:gpt-6.3-astra", kind="chat", config=config)
    config.providers.set_credentials("xindu", {"api_key": XINDU_FIXTURE})
    for row in entry["models"]:
        model = row["model"]
        assert resolve_call(f"xindu:{model}", kind="chat", config=config) == (
            f"hosted_vllm/{model}",
            "xindu",
            {"api_key": XINDU_FIXTURE, "api_base": "https://xindu.xyz/v1"},
        )
    assert config.providers.openai.api_key == OPENAI_FIXTURE


@pytest.mark.asyncio
async def test_discovery_and_health_share_the_authenticated_models_endpoint(monkeypatch):
    monkeypatch.setenv("OPENRAG_RUN_MODE", "oss")
    requests = []
    payload = {"data": [{"id": "first"}, {"id": "first"}, {"id": "second"}]}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(ValueError, match="API key"):
        await xindu.lightweight_health_check({})
    credentials = {"api_key": XINDU_FIXTURE}
    assert not (await xindu.list_cluster_models(credentials, kind="embedding")).embedding
    assert not requests
    listed = await list_cluster_models_for(xindu, credentials, kind="chat")
    assert listed.chat == ("first", "second")
    payload["error"] = {"message": "upstream detail"}
    with pytest.raises(ValueError, match="valid model list"):
        await xindu.lightweight_health_check(credentials)
    assert len(requests) == 2
    for request in requests:
        assert request.method == "GET"
        assert str(request.url) == "https://xindu.xyz/v1/models"
        assert request.headers["authorization"] == f"Bearer {XINDU_FIXTURE}"
