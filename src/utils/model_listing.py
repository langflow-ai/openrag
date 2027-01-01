"""Validation shared by providers returning OpenAI-style model lists."""

from typing import Any


def model_list_rows(payload: object) -> list[dict[str, Any]]:
    """Reject error envelopes before a partial list reaches a picker or registry."""
    rows = payload.get("data") if isinstance(payload, dict) and not payload.get("error") else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("The provider did not return a valid model list.")
    return rows
