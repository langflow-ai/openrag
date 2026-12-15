"""POST /v1/knowledge-filters/{filter_id}/documents, and its MCP tool (MF-61)."""

import inspect
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi import params as fastapi_params
from pydantic import ValidationError

from api.v1 import knowledge_filters
from api.v1.knowledge_filters import UpdateFilterDocumentsBody, update_documents_endpoint
from services.collection_membership import CollectionConditionError
from session_manager import User

USER = User(user_id="user-1", email="u@example.com", name="User", jwt_token="Bearer tok")
MEMBERSHIP_ONLY = json.dumps({"filters": {"data_sources": ["*"], "labels": ["collection:f1"]}})
SCOPED = json.dumps({"filters": {"data_sources": ["contract.pdf"]}})


class _FilterService:
    def __init__(self, filters: dict[str, str]):
        self.filters = filters

    async def get_knowledge_filter(self, filter_id, user_id=None, jwt_token=None):
        if filter_id in self.filters:
            return {
                "success": True,
                "filter": {"id": filter_id, "query_data": self.filters[filter_id]},
            }
        return {"success": False, "error": "Knowledge filter not found"}


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "true")


@pytest.fixture
def service_call(monkeypatch):
    call = AsyncMock(
        return_value={"updated": ["a.pdf"], "unchanged": [], "not_found": ["b.pdf"], "failed": []}
    )
    monkeypatch.setattr("services.collection_membership.update_filter_documents", call)
    return call


async def _call(action="add", documents=("a.pdf", "b.pdf"), filters=None, filter_id="f1"):
    return await update_documents_endpoint(
        filter_id=filter_id,
        body=UpdateFilterDocumentsBody(action=action, documents=list(documents)),
        knowledge_filter_service=_FilterService(
            filters if filters is not None else {"f1": MEMBERSHIP_ONLY}
        ),
        user=USER,
    )


@pytest.mark.asyncio
async def test_add_reports_each_document(flag_on, service_call):
    response = await _call()

    assert response.status_code == 200
    assert json.loads(response.body) == {
        "success": True,
        "filter_id": "f1",
        "action": "add",
        "updated": ["a.pdf"],
        "unchanged": [],
        "not_found": ["b.pdf"],
        "failed": [],
    }
    service_call.assert_awaited_once_with("f1", "add", ["a.pdf", "b.pdf"], "user-1")


@pytest.mark.asyncio
async def test_rejected_while_the_collections_flag_is_off(monkeypatch, service_call):
    monkeypatch.delenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", raising=False)

    response = await _call()

    assert response.status_code == 400
    service_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_a_filter_the_caller_cannot_see_is_404(flag_on, service_call, action):
    response = await _call(action=action, filters={})

    assert response.status_code == 404
    service_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_adding_to_a_filter_with_other_conditions_is_400(flag_on, service_call):
    response = await _call(filters={"f1": SCOPED})

    assert response.status_code == 400
    assert json.loads(response.body)["scoped_by"] == ["data_sources"]
    service_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_adding_to_a_filter_with_another_label_is_400(flag_on, service_call):
    other_label = json.dumps({"filters": {"labels": ["important"]}})

    response = await _call(filters={"f1": other_label})

    assert response.status_code == 400
    assert json.loads(response.body)["scoped_by"] == ["labels"]
    service_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_removing_from_a_filter_with_other_conditions_is_allowed(flag_on, service_call):
    response = await _call(action="remove", filters={"f1": SCOPED})

    assert response.status_code == 200
    service_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_condition_write_is_500_with_the_results(flag_on, monkeypatch):
    result = {"updated": ["a.pdf"], "unchanged": [], "not_found": [], "failed": []}
    monkeypatch.setattr(
        "services.collection_membership.update_filter_documents",
        AsyncMock(side_effect=CollectionConditionError("f1", result)),
    )

    response = await _call()

    body = json.loads(response.body)
    assert response.status_code == 500
    assert body["success"] is False
    assert body["updated"] == ["a.pdf"]


@pytest.mark.asyncio
async def test_an_unexpected_error_is_500(flag_on, monkeypatch):
    monkeypatch.setattr(
        "services.collection_membership.update_filter_documents",
        AsyncMock(side_effect=RuntimeError("OpenSearch client unavailable")),
    )

    response = await _call()

    assert response.status_code == 500
    assert json.loads(response.body)["success"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"action": "move", "documents": ["a.pdf"]},
        {"action": "add", "documents": []},
        {"action": "add", "documents": ["x"] * (knowledge_filters.MAX_FILTER_DOCUMENTS + 1)},
        {"action": "add"},
        {"action": "add", "documents": [" "]},
        {"action": "add", "documents": ["a.pdf", ""]},
    ],
)
def test_body_validation(body):
    with pytest.raises(ValidationError):
        UpdateFilterDocumentsBody(**body)


def test_document_entries_are_trimmed():
    body = UpdateFilterDocumentsBody(action="add", documents=[" a.pdf ", "doc-1"])

    assert body.documents == ["a.pdf", "doc-1"]


def test_requires_filter_edit_permission():
    dependency = inspect.signature(update_documents_endpoint).parameters["user"].default
    assert isinstance(dependency, fastapi_params.Depends)
    perms = [cell.cell_contents for cell in dependency.dependency.__closure__]
    assert perms == ["kf:edit:own"]


def _public_app() -> FastAPI:
    from app.routes.public_v1 import register_public_v1_routes

    app = FastAPI()
    register_public_v1_routes(app)
    return app


def test_route_is_registered():
    routes = {
        (route.path, method)
        for route in _public_app().routes
        for method in getattr(route, "methods", ())
    }
    assert ("/v1/knowledge-filters/{filter_id}/documents", "POST") in routes


@pytest.mark.asyncio
async def test_mcp_lists_the_endpoint_as_a_tool():
    from mcp_http.server import create_mcp_server

    tools = {tool.name: tool for tool in await create_mcp_server(_public_app()).list_tools()}

    tool = tools["openrag_update_filter_documents"]
    assert "remove" in tool.description
    properties = tool.parameters["properties"]
    assert {"filter_id", "action", "documents"} <= set(properties)
