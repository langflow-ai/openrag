"""Xindu uses the existing OpenAI-compatible chat transport and its own key."""

from collections.abc import Mapping
from typing import Any, NamedTuple

import httpx

from utils.model_listing import model_list_rows
from utils.run_mode_utils import is_run_mode_oss

PROVIDER_KEY = "xindu"
DISCOVERS_EMBEDDINGS = False
LITELLM_PROVIDER = "hosted_vllm"
API_BASE = "https://xindu.xyz/v1"
CREDENTIAL_FIELDS = [
    {"key": "api_key", "label": "API key", "field_type": "password", "required": True}
]


class ClusterModels(NamedTuple):
    chat: tuple[str, ...] | None
    embedding: tuple[str, ...] = ()


def litellm_credentials(stored: Mapping[str, Any]) -> dict[str, str]:
    if not stored:
        return {}
    if not is_run_mode_oss():
        raise ValueError("Xindu is only available in open-source mode.")
    key = str(stored.get("api_key") or "").strip()
    if not key:
        raise ValueError("Xindu requires an API key.")
    return {"api_key": key, "api_base": API_BASE}


async def list_cluster_models(
    credentials: Mapping[str, Any], *, kind: str | None = None
) -> ClusterModels:
    """Discover chat IDs from the current form without caching one account's list."""
    if kind == "embedding":
        return ClusterModels(None)
    values = litellm_credentials(credentials)
    if not values:
        raise ValueError("Xindu requires an API key.")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            f"{API_BASE}/models", headers={"Authorization": f"Bearer {values['api_key']}"}
        )
    response.raise_for_status()
    rows = model_list_rows(response.json())
    ids = (row["id"].strip() for row in rows if isinstance(row.get("id"), str))
    return ClusterModels(tuple(dict.fromkeys(name for name in ids if name)))


async def lightweight_health_check(credentials: Mapping[str, Any]) -> None:
    await list_cluster_models(credentials)
