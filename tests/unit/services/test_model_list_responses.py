"""An HTTP 200 does not by itself make a provider catalogue usable."""

from unittest.mock import AsyncMock

import httpx
import pytest

from services import models_service
from services.models_service import ModelsService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "model_id"),
    [("get_openai_models", "gpt-6.3-astra"), ("get_anthropic_models", "claude-opus-5-6")],
)
async def test_model_list_error_never_registers_partial_results(monkeypatch, method, model_id):
    service = ModelsService()
    request = AsyncMock()
    register = AsyncMock()
    monkeypatch.setattr(models_service, "_http_request_with_retry", request)
    monkeypatch.setattr(service, "add_models_to_registry", register)
    fetch = getattr(service, method)
    rows = [{"id": model_id}]
    for payload in (
        {"error": {"message": "private provider detail"}, "data": rows},
        {"error": "unavailable", "data": []},
        {"data": {}},
    ):
        request.return_value = httpx.Response(200, json=payload)
        with pytest.raises(ValueError, match="valid model list") as exc:
            await fetch("fixture-key")
        assert "private provider detail" not in str(exc.value)
    register.assert_not_awaited()

    request.return_value = httpx.Response(200, json={"data": rows, "error": None})
    assert [row["value"] for row in (await fetch("fixture-key"))["language_models"]] == [model_id]
    register.assert_awaited_once()
    request.return_value = httpx.Response(200, json={"data": []})
    assert (await fetch("fixture-key", update_index=False))["language_models"] == []
