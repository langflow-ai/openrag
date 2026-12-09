#!/usr/bin/env python3
"""Validate a saved docling-serve /v1/result payload the way Langflow loads it.

Run with the Python environment of the OpenRAG Langflow image so the real
docling-core is used (no mocks, no separately installed version):

    docker run --rm --entrypoint python -v "$PWD:/w:ro" IMAGE \
        /w/scripts/docling/validate_docling_result.py /w/result.json

Exit codes: 0 valid, 1 invalid for Langflow, 2 usage error / unreadable input.
"""

import importlib.metadata
import json
import sys


def conversion_problems(result) -> list[str]:
    """Conversion-level failures and missing document data (no docling-core needed)."""
    if not isinstance(result, dict):
        return ["result is not a JSON object"]
    problems = []
    if result.get("status") == "failure":
        problems.append("status is failure")
    if result.get("errors"):
        problems.append(f"errors is not empty: {result['errors']}")
    document = result.get("document")
    content = document.get("json_content") if isinstance(document, dict) else None
    if not isinstance(content, dict) or not content:
        problems.append("document.json_content is missing, null or empty")
    return problems


def validate(result) -> tuple[bool, str]:
    """Return (ok, message). The message always names producer and consumer versions."""
    problems = conversion_problems(result)
    if problems:
        return False, "conversion result unusable: " + "; ".join(problems)

    from docling_core.types.doc.document import CURRENT_VERSION, DoclingDocument

    content = result["document"]["json_content"]
    producer = content.get("version", "(none; docling-core defaults it)")
    consumer = (
        f"docling-core {importlib.metadata.version('docling-core')}, schema {CURRENT_VERSION}"
    )
    try:
        DoclingDocument.model_validate(content)
    except Exception as exc:  # pydantic.ValidationError and version ValueErrors
        return False, (
            f"DoclingDocument.model_validate rejected the result: producer schema "
            f"{producer}, consumer {consumer}\n{exc}"
        )
    return (
        True,
        f"DoclingDocument.model_validate accepted producer schema {producer}; consumer {consumer}",
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} RESULT_JSON", file=sys.stderr)
        return 2
    try:
        with open(argv[1], encoding="utf-8") as fh:
            result = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"cannot read {argv[1]}: {exc}", file=sys.stderr)
        return 2
    ok, message = validate(result)
    print(("PASS: " if ok else "FAIL: ") + message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
