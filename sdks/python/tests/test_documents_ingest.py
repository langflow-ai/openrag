"""Offline tests for documents.ingest() request encoding."""

import io
import re

import httpx
import pytest

from openrag_sdk import OpenRAGClient
from openrag_sdk.exceptions import NotFoundError, OpenRAGError, ValidationError
from openrag_sdk.models import IngestResponse


def _client(handler) -> OpenRAGClient:
    return OpenRAGClient(
        api_key="orag_test",
        base_url="http://openrag.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _form_values(request: httpx.Request, field: str) -> list[str]:
    body = request.read().decode("latin-1")
    pattern = rf'name="{field}"\r\n\r\n(.*?)\r\n--'
    return re.findall(pattern, body, flags=re.DOTALL)


class _Recorder:
    def __init__(self, status_code: int = 202, payload: dict | None = None):
        self.requests: list[httpx.Request] = []
        self.status_code = status_code
        self.payload = payload or {"task_id": "task-1", "filename": "doc.md"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status_code, json=self.payload)


@pytest.mark.asyncio
async def test_filter_ids_sent_as_repeated_form_field(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("hello")
    recorder = _Recorder(
        payload={"task_id": "task-1", "filename": "doc.md", "filter_ids": ["f1", "f2"]}
    )

    async with _client(recorder) as client:
        result = await client.documents.ingest(
            file_path=doc, filter_ids=["f1", "f2"], wait=False
        )

    request = recorder.requests[0]
    assert request.url.path == "/api/v1/documents/ingest"
    assert _form_values(request, "filter_ids") == ["f1", "f2"]
    assert b'filename="doc.md"' in request.read()
    assert isinstance(result, IngestResponse)
    assert result.filter_ids == ["f1", "f2"]


@pytest.mark.asyncio
async def test_filter_ids_sent_with_file_object():
    recorder = _Recorder()

    async with _client(recorder) as client:
        await client.documents.ingest(
            file=io.BytesIO(b"hello"),
            filename="doc.md",
            filter_ids=["f1"],
            wait=False,
        )

    assert _form_values(recorder.requests[0], "filter_ids") == ["f1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_ids", [None, []])
async def test_no_filter_ids_field_when_none_given(filter_ids):
    recorder = _Recorder()

    async with _client(recorder) as client:
        result = await client.documents.ingest(
            file=io.BytesIO(b"hello"),
            filename="doc.md",
            filter_ids=filter_ids,
            wait=False,
        )

    assert b'name="filter_ids"' not in recorder.requests[0].read()
    assert result.filter_ids == []


@pytest.mark.asyncio
async def test_wait_rejects_a_completed_task_whose_filters_were_not_applied():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "task_id": "task-1",
                "status": "completed",
                "filters_applied": False,
                "files": {},
            },
        )

    async with _client(handler) as client:
        with pytest.raises(OpenRAGError, match="filters were not applied"):
            await client.documents.wait_for_task(
                "task-1", poll_interval=0.01, timeout=1
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "error"), [(404, NotFoundError), (400, ValidationError)]
)
async def test_filter_rejection_raises(status_code, error):
    recorder = _Recorder(status_code=status_code, payload={"error": "rejected"})

    async with _client(recorder) as client:
        with pytest.raises(error):
            await client.documents.ingest(
                file=io.BytesIO(b"hello"),
                filename="doc.md",
                filter_ids=["missing"],
                wait=False,
            )
