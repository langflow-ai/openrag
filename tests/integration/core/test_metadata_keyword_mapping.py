"""Chunk metadata indexes as keywords on a real OpenSearch, whatever the value types.

Uses a throwaway index built from the same body as the documents index, so it
needs only OpenSearch, not the app.
"""

from uuid import uuid4

import pytest
from opensearchpy import AsyncOpenSearch
from opensearchpy._async.http_aiohttp import AIOHttpConnection

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.openrag_skip_app_onboard,
]


def _build_admin_opensearch_client():
    from config.settings import (
        OPENSEARCH_HOST,
        OPENSEARCH_PASSWORD,
        OPENSEARCH_PORT,
        OPENSEARCH_USERNAME,
    )

    if not OPENSEARCH_PASSWORD:
        pytest.skip("OPENSEARCH_PASSWORD is required for direct OpenSearch mapping tests")

    return AsyncOpenSearch(
        hosts=[{"host": OPENSEARCH_HOST, "port": OPENSEARCH_PORT}],
        connection_class=AIOHttpConnection,
        scheme="https",
        use_ssl=True,
        verify_certs=False,
        ssl_assert_fingerprint=None,
        http_auth=(OPENSEARCH_USERNAME, OPENSEARCH_PASSWORD),
        http_compress=True,
    )


async def _count(client, index_name: str, field: str, value) -> int:
    response = await client.count(index=index_name, body={"query": {"term": {field: value}}})
    return response["count"]


async def test_mixed_metadata_types_index_and_match_exactly():
    from utils.embeddings import create_index_body

    client = _build_admin_opensearch_client()
    index_name = f"test_metadata_mapping_{uuid4().hex}"
    try:
        await client.indices.create(
            index=index_name, body=await create_index_body("text-embedding-3-small", 1536)
        )
        # The first source sends a date, a number and a boolean; the second sends
        # free text under the same keys. Without the keyword templates the second
        # document fails with a mapper_parsing_exception.
        await client.index(
            index=index_name,
            id="a",
            body={
                "document_id": "a",
                "metadata": {
                    "review_date": "2024-01-01",
                    "size": 123,
                    "confidential": True,
                    "parents": ["folder-1", "folder-2"],
                    "department": "Legal Ops",
                },
            },
        )
        await client.index(
            index=index_name,
            id="b",
            body={
                "document_id": "b",
                "metadata": {
                    "review_date": "next quarter",
                    "size": "large",
                    "confidential": "unknown",
                },
            },
        )
        # A per-document refresh only covers that document's shard.
        await client.indices.refresh(index=index_name)

        mapping = await client.indices.get_mapping(index=index_name)
        metadata_fields = mapping[index_name]["mappings"]["properties"]["metadata"]["properties"]
        assert {name: spec["type"] for name, spec in metadata_fields.items()} == {
            "review_date": "keyword",
            "size": "keyword",
            "confidential": "keyword",
            "parents": "keyword",
            "department": "keyword",
        }

        # Exact, case-sensitive matches on the field itself, no `.keyword` suffix.
        assert await _count(client, index_name, "metadata.department", "Legal Ops") == 1
        assert await _count(client, index_name, "metadata.department", "legal") == 0
        assert await _count(client, index_name, "metadata.review_date", "next quarter") == 1
        assert await _count(client, index_name, "metadata.size", "123") == 1
        assert await _count(client, index_name, "metadata.parents", "folder-2") == 1
    finally:
        await client.indices.delete(index=index_name, ignore_unavailable=True)
        await client.close()


async def test_existing_index_picks_up_templates_for_new_keys():
    from config.settings import METADATA_DYNAMIC_TEMPLATES
    from utils.opensearch_init import _ensure_dynamic_templates

    client = _build_admin_opensearch_client()
    index_name = f"test_metadata_mapping_{uuid4().hex}"
    # An existing rule that also matches metadata strings. OpenSearch applies the
    # first matching template, so it must not take precedence after the upgrade.
    other = {"strings_as_text": {"match_mapping_type": "string", "mapping": {"type": "text"}}}
    try:
        # An index created before the templates existed, with a key already seen.
        await client.indices.create(
            index=index_name,
            body={
                "mappings": {
                    "dynamic_templates": [other],
                    "properties": {"metadata": {"type": "object"}},
                }
            },
        )
        await client.index(index=index_name, body={"metadata": {"old_key": "x"}})

        await _ensure_dynamic_templates(client, index_name, METADATA_DYNAMIC_TEMPLATES)
        await client.index(
            index=index_name,
            body={"metadata": {"new_key": "y", "old_key": "z"}},
        )

        mapping = (await client.indices.get_mapping(index=index_name))[index_name]["mappings"]
        assert mapping["dynamic_templates"] == [*METADATA_DYNAMIC_TEMPLATES, other]
        metadata_fields = mapping["properties"]["metadata"]["properties"]
        assert metadata_fields["new_key"]["type"] == "keyword"
        # Keys mapped before the upgrade keep their old mapping until a reindex.
        assert metadata_fields["old_key"]["type"] == "text"
    finally:
        await client.indices.delete(index=index_name, ignore_unavailable=True)
        await client.close()
