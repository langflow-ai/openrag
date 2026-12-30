"""find, grep and read against a real OpenSearch.

The unit tests evaluate queries in Python. These check what only OpenSearch can:
Lucene regular expressions, the text analyzer, and composite pagination. Uses a
throwaway index with the documents mapping, so it needs only OpenSearch.
"""

from uuid import uuid4

import pytest
from opensearchpy import AsyncOpenSearch
from opensearchpy._async.http_aiohttp import AIOHttpConnection

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.openrag_skip_app_onboard,
]

FILES = {
    "regulations/Records-Retention.md": "Scope\nThe retention period is seven years.",
    "regulations/eu/gdpr.md": "Data isn't kept beyond v3.14 of the policy.",
    "a+b (v1.0) #1 & ~x.txt": "Nothing relevant.",
    # The analyzer cuts this word at 255 characters, in the middle of "needle".
    "z-long-word.txt": "a" * 254 + "needle",
}


def _build_admin_opensearch_client():
    from config.settings import (
        OPENSEARCH_HOST,
        OPENSEARCH_PASSWORD,
        OPENSEARCH_PORT,
        OPENSEARCH_USERNAME,
    )

    if not OPENSEARCH_PASSWORD:
        pytest.skip("OPENSEARCH_PASSWORD is required for direct OpenSearch tests")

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


class _SessionManager:
    def __init__(self, client):
        self.client = client

    def get_user_opensearch_client(self, user_id, jwt_token):
        return self.client


async def test_find_grep_and_read_on_real_opensearch(monkeypatch):
    from services import knowledge_fs_service as fs
    from utils.embeddings import create_index_body

    client = _build_admin_opensearch_client()
    index_name = f"test_knowledge_fs_{uuid4().hex}"
    monkeypatch.setattr(fs, "get_index_name", lambda: index_name)
    service = fs.KnowledgeFsService(_SessionManager(client))
    user = {"user_id": "u", "jwt_token": None}

    async def find(pattern: str) -> list[str]:
        result = await service.find(**user, pattern=pattern)
        return [file["filename"] for file in result["files"]]

    async def grep(pattern: str, **options) -> list[tuple[str, int]]:
        result = await service.grep(**user, pattern=pattern, **options)
        return [(match["filename"], match["line"]) for match in result["matches"]]

    records, gdpr, odd, long_word = FILES
    try:
        await client.indices.create(
            index=index_name, body=await create_index_body("text-embedding-3-small", 1536)
        )
        for i, (filename, text) in enumerate(FILES.items()):
            await client.index(
                index=index_name,
                id=f"{'a' * 24}_doc{i}_0",
                body={
                    "document_id": f"doc{i}",
                    "filename": filename,
                    "text": text,
                    "page": 1,
                    "indexed_time": "2026-01-01T00:00:00Z",
                },
            )
        await client.indices.refresh(index=index_name)

        assert await find("*retention*") == [records]
        assert await find("regulations/") == [records, gdpr]
        assert await find("regulations/*.md") == [records]
        assert await find("**/gdpr.??") == [gdpr]
        assert await find(odd) == [odd]

        assert await grep("retention period") == [(records, 2)]
        # Words the analyzer keeps whole must not hide a partial match.
        assert await grep("tention per") == [(records, 2)]
        assert await grep("isn't kept") == [(gdpr, 1)]
        assert await grep("3.14") == [(gdpr, 1)]
        assert await grep("needle") == [(long_word, 1)]
        assert await grep("is seven years") == [(records, 2)]
        assert await grep("SEVEN", ignore_case=True, path="regulations/") == [(records, 2)]
        assert await grep(r"seven|v\d", is_regex=True) == [(records, 2), (gdpr, 1)]

        page = await service.find(**user, pattern="*", limit=2)
        rest = await service.find(**user, pattern="*", limit=2, cursor=page["next_cursor"])
        assert len(page["files"]) + len(rest["files"]) == len(FILES)
        assert rest["next_cursor"] is None

        assert (await service.read(**user, filename=records, start_line=2))["content"] == (
            "The retention period is seven years."
        )
    finally:
        await client.indices.delete(index=index_name, ignore_unavailable=True)
        await client.close()
