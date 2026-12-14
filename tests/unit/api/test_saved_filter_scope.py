"""The UI's own endpoints scope by a saved filter's ID, the same way /v1 does.

A collection filter keeps its membership in a ``labels`` condition that the
browser doesn't know about, so the server resolves the saved filter rather than
trusting the dimensions the browser sends.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from api.v1._filter_resolution import apply_saved_filter
from session_manager import User

USER = User(user_id="user-1", email="u@example.com", name="User", jwt_token="Bearer tok")

COLLECTION_QUERY_DATA = {
    "query": "",
    "filters": {
        "data_sources": ["*"],
        "document_types": ["application/pdf"],
        "owners": ["*"],
        "connector_types": ["*"],
        "labels": ["collection:legal"],
        "created_after": "2026-01-01T00:00:00Z",
    },
    "limit": 7,
    "scoreThreshold": 0.3,
}


class _FilterService:
    def __init__(self, filters: dict[str, dict]):
        self.filters = filters

    async def get_knowledge_filter(self, filter_id, user_id=None, jwt_token=None):
        if filter_id in self.filters:
            return {
                "success": True,
                "filter": {"id": filter_id, "query_data": json.dumps(self.filters[filter_id])},
            }
        return {"success": False, "error": "not found"}


FILTERS = _FilterService({"legal": COLLECTION_QUERY_DATA})


# --- the helper ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_saved_dimensions_replace_the_inline_ones():
    inline = {"data_sources": ["stale.pdf"], "owners": ["mallory"]}

    scoped = await apply_saved_filter("legal", inline, FILTERS, USER)

    assert scoped["labels"] == ["collection:legal"]
    assert scoped["document_types"] == ["application/pdf"]
    # Wildcard and missing dimensions on the saved filter mean "any", so the
    # inline values for them are dropped rather than kept.
    assert "data_sources" not in scoped
    assert "owners" not in scoped


@pytest.mark.asyncio
async def test_request_dates_and_page_scopes_are_kept():
    """The Knowledge toolbar owns the date range; web pages scope to one source."""
    inline = {"created_before": "2026-06-01T00:00:00Z", "web_source_ids": ["w1"]}

    scoped = await apply_saved_filter("legal", inline, FILTERS, USER)

    assert scoped["created_before"] == "2026-06-01T00:00:00Z"
    assert scoped["web_source_ids"] == ["w1"]
    # The saved bound is not used: the toolbar sent its effective range, and a
    # range the user cleared must stay cleared.
    assert "created_after" not in scoped


@pytest.mark.asyncio
async def test_without_filter_id_the_inline_filters_are_used_as_is():
    inline = {"owners": ["alice"]}

    assert await apply_saved_filter(None, inline, FILTERS, USER) == inline
    assert await apply_saved_filter("", None, FILTERS, USER) == {}


@pytest.mark.asyncio
async def test_unknown_filter_is_rejected():
    with pytest.raises(HTTPException) as err:
        await apply_saved_filter("missing", {}, FILTERS, USER)
    assert err.value.status_code == 404


class _RejectedCredentials:
    async def get_knowledge_filter(self, filter_id, user_id=None, jwt_token=None):
        from utils.opensearch_utils import AUTH_ERROR_MESSAGE

        return {"success": False, "error": AUTH_ERROR_MESSAGE}


@pytest.mark.asyncio
async def test_rejected_credentials_are_a_401_not_a_missing_filter():
    with pytest.raises(HTTPException) as err:
        await apply_saved_filter("legal", {}, _RejectedCredentials(), USER)
    assert err.value.status_code == 401


@pytest.mark.asyncio
async def test_list_files_answers_401_when_the_filter_lookup_is_unauthenticated():
    from api.files import list_files

    file_service = MagicMock()
    file_service.list_files = AsyncMock()

    with pytest.raises(HTTPException) as err:
        await list_files(
            page=1,
            page_size=25,
            sort_by="filename",
            sort_order="asc",
            connector_type=None,
            mimetype=None,
            owner=None,
            search=None,
            after_key=None,
            data_sources=None,
            created_after=None,
            created_before=None,
            filter_id="legal",
            file_service=file_service,
            knowledge_filter_service=_RejectedCredentials(),
            user=USER,
        )

    assert err.value.status_code == 401
    file_service.list_files.assert_not_awaited()


# --- the endpoints -------------------------------------------------------------


def _search_service():
    service = MagicMock()
    service.search = AsyncMock(return_value={"results": [], "total": 0})
    service.suggest = AsyncMock(return_value={"suggestions": [], "files": []})
    return service


@pytest.mark.asyncio
async def test_search_endpoint_scopes_by_filter_id():
    from api.search import SearchBody, search

    service = _search_service()
    body = SearchBody(
        query="contract",
        filters={"data_sources": ["stale.pdf"]},
        filter_id="legal",
        limit=50,
        created_after="2026-03-01T00:00:00Z",
    )

    response = await search(
        body, search_service=service, knowledge_filter_service=FILTERS, user=USER
    )

    assert response.status_code == 200
    kwargs = service.search.await_args.kwargs
    assert kwargs["filters"] == {
        "document_types": ["application/pdf"],
        "labels": ["collection:legal"],
        "created_after": "2026-03-01T00:00:00Z",
    }
    # The table's own page size and threshold still apply.
    assert kwargs["limit"] == 50


@pytest.mark.asyncio
async def test_suggest_endpoint_scopes_by_filter_id():
    from api.search import SuggestBody, suggest

    service = _search_service()
    body = SuggestBody(query="con", filters={}, filter_id="legal")

    response = await suggest(
        body, search_service=service, knowledge_filter_service=FILTERS, user=USER
    )

    assert response.status_code == 200
    assert service.suggest.await_args.kwargs["filters"]["labels"] == ["collection:legal"]


def test_suggest_forwards_the_labels_condition_to_opensearch():
    from services.search_service import _filters_to_clauses

    clauses = _filters_to_clauses({"labels": ["collection:legal"]})

    assert {"term": {"labels": "collection:legal"}} in clauses


@pytest.mark.asyncio
async def test_list_files_endpoint_scopes_by_filter_id():
    from api.files import list_files

    file_service = MagicMock()
    file_service.list_files = AsyncMock(return_value={"files": []})

    response = await list_files(
        page=1,
        page_size=25,
        sort_by="filename",
        sort_order="asc",
        connector_type=None,
        mimetype=None,
        owner=["mallory"],
        search=None,
        after_key=None,
        data_sources=None,
        created_after=None,
        created_before=None,
        filter_id="legal",
        file_service=file_service,
        knowledge_filter_service=FILTERS,
        user=USER,
    )

    assert response.status_code == 200
    kwargs = file_service.list_files.await_args.kwargs
    assert kwargs["labels"] == ["collection:legal"]
    assert kwargs["mimetype"] == ["application/pdf"]
    assert kwargs["owner"] is None
    assert kwargs["created_after"] is None


@pytest.mark.asyncio
async def test_upload_histogram_endpoint_scopes_by_filter_id():
    from api.files import upload_histogram

    file_service = MagicMock()
    file_service.upload_histogram = AsyncMock(return_value={"total": 0, "days": {}})

    response = await upload_histogram(
        start="2024-05-01T00:00:00Z",
        end="2024-06-01T00:00:00Z",
        tz="UTC",
        connector_type=None,
        mimetype=None,
        owner=["mallory"],
        data_sources=None,
        filter_id="legal",
        file_service=file_service,
        knowledge_filter_service=FILTERS,
        user=USER,
    )

    assert response.status_code == 200
    kwargs = file_service.upload_histogram.await_args.kwargs
    assert kwargs["labels"] == ["collection:legal"]
    assert kwargs["mimetype"] == ["application/pdf"]
    assert kwargs["owner"] is None


@pytest.mark.asyncio
async def test_upload_histogram_query_restricts_to_labels():
    from services.file_service_v2 import FileServiceV2

    client = MagicMock()
    client.search = AsyncMock(return_value={"aggregations": {}})
    session_manager = MagicMock()
    session_manager.get_user_opensearch_client.return_value = client

    await FileServiceV2(session_manager).upload_histogram(
        user_id="u1",
        start="2024-05-01T00:00:00Z",
        end="2024-06-01T00:00:00Z",
        labels=["collection:legal"],
    )

    query = client.search.await_args.kwargs["body"]["query"]
    assert {"term": {"labels": "collection:legal"}} in json.loads(json.dumps(query))["bool"][
        "filter"
    ]


def test_file_list_query_restricts_to_labels():
    from services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query("user-1", labels=["collection:legal"])

    assert {"term": {"labels": "collection:legal"}} in json.loads(json.dumps(query))["bool"][
        "filter"
    ]


@pytest.mark.asyncio
async def test_nudges_endpoint_scopes_by_filter_id():
    from api.nudges import NudgesBody, nudges_from_kb_endpoint

    chat_service = MagicMock()
    chat_service.nudges_chat = AsyncMock(return_value={"response": []})

    response = await nudges_from_kb_endpoint(
        NudgesBody(filters={"owners": ["mallory"]}, filter_id="legal", limit=3),
        chat_service=chat_service,
        session_manager=MagicMock(),
        search_service=MagicMock(),
        knowledge_filter_service=FILTERS,
        user=USER,
    )

    assert response.status_code == 200
    filters = chat_service.nudges_chat.await_args.kwargs["filters"]
    assert filters["labels"] == ["collection:legal"]
    assert "owners" not in filters


# --- two collections ----------------------------------------------------------


@pytest.mark.asyncio
async def test_each_collection_filter_searches_only_its_own_members():
    """Regression (MF-63): two collections, each filter_id excludes the other's files."""
    from api.search import SearchBody, search
    from services.search_service import _build_search_filter_clauses

    def collection(filter_id):
        return {
            "query": "",
            "filters": {
                "data_sources": ["*"],
                "document_types": ["*"],
                "owners": ["*"],
                "connector_types": ["*"],
                "labels": [f"collection:{filter_id}"],
            },
        }

    filters = _FilterService({"legal": collection("legal"), "marketing": collection("marketing")})

    for filter_id, other in (("legal", "marketing"), ("marketing", "legal")):
        service = _search_service()
        # The browser sends only wildcards: it doesn't know about membership.
        body = SearchBody(
            query="*",
            filters={"data_sources": ["*"], "owners": ["*"]},
            filter_id=filter_id,
            resultMode="knowledge_sources",
        )

        await search(body, search_service=service, knowledge_filter_service=filters, user=USER)

        clauses = _build_search_filter_clauses(service.search.await_args.kwargs["filters"])
        assert clauses == [{"term": {"labels": f"collection:{filter_id}"}}]
        assert f"collection:{other}" not in json.dumps(clauses)


ID_SCOPED_FILTERS = _FilterService(
    {
        "docs": {
            "query": "",
            "filters": {"document_ids": ["d1"], "web_source_ids": ["w1"]},
        }
    }
)


@pytest.mark.asyncio
async def test_list_files_endpoint_forwards_id_scopes():
    from api.files import list_files

    file_service = MagicMock()
    file_service.list_files = AsyncMock(return_value={"files": []})

    response = await list_files(
        page=1,
        page_size=25,
        sort_by="filename",
        sort_order="asc",
        connector_type=None,
        mimetype=None,
        owner=None,
        search=None,
        after_key=None,
        data_sources=None,
        created_after=None,
        created_before=None,
        filter_id="docs",
        file_service=file_service,
        knowledge_filter_service=ID_SCOPED_FILTERS,
        user=USER,
    )

    assert response.status_code == 200
    kwargs = file_service.list_files.await_args.kwargs
    assert kwargs["document_ids"] == ["d1"]
    assert kwargs["web_source_ids"] == ["w1"]


@pytest.mark.asyncio
async def test_upload_histogram_endpoint_forwards_id_scopes():
    from api.files import upload_histogram

    file_service = MagicMock()
    file_service.upload_histogram = AsyncMock(return_value={"total": 0, "days": {}})

    response = await upload_histogram(
        start="2024-05-01T00:00:00Z",
        end="2024-06-01T00:00:00Z",
        tz="UTC",
        connector_type=None,
        mimetype=None,
        owner=None,
        data_sources=None,
        filter_id="docs",
        file_service=file_service,
        knowledge_filter_service=ID_SCOPED_FILTERS,
        user=USER,
    )

    assert response.status_code == 200
    kwargs = file_service.upload_histogram.await_args.kwargs
    assert kwargs["document_ids"] == ["d1"]
    assert kwargs["web_source_ids"] == ["w1"]
