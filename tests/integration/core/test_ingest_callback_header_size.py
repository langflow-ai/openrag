"""The ingest token crosses real HTTP (Langflow -> backend callback) in the
``Authorization`` header. uvicorn's h11 parser rejects a request once more
than 16 KiB of an unfinished header block is buffered, which happens when the
request arrives over the network in segments (a request delivered in one read,
as loopback usually does, slips through). Documents shared with large
SharePoint groups must still reach the callback.

Runs a real uvicorn server with the backend's default HTTP stack and the real
callback route; only the index writer is replaced. Requests are written in
1 KiB segments to behave like the network. Needs no other services.
"""

import hashlib
import json
import socket
import threading
import time

import jwt
import pytest
import uvicorn
from fastapi import FastAPI

from api.langflow_ingest import ingest_langflow_chunks
from config.settings import INGEST_CALLBACK_PATH
from dependencies import get_document_index_writer, get_langflow_ingest_token_service
from services.document_index_writer import DocumentIndexContext
from services.langflow_ingest_token_service import LangflowIngestTokenService
from utils.group_acl import acl_principal_label

pytestmark = [pytest.mark.openrag_skip_app_onboard]

SECRET = "integration-test-secret-32-bytes!"
GROUP = "g:spserver:openrag-farm:3f2a9c1e:openrag-test-members"


def sharepoint_group_context(members: int) -> DocumentIndexContext:
    """A file shared with one SharePoint group, labelled the way the on-prem
    connector labels it. Logins are hashes, so they compress like real,
    unrelated account names rather than a numbered sequence."""
    labels = [
        acl_principal_label(
            GROUP,
            kind="group",
            provider="sharepoint_onprem",
            display_name="OpenRAG Test Members",
            external_id="OpenRAG Test Members",
            direct=True,
        )
    ]
    users, principals = [], []
    for i in range(members):
        login = hashlib.sha1(str(i).encode()).hexdigest()[:10]
        principal = f"u:spserver:openrag-farm:i:0#.w|corp\\{login}"
        email = f"{login}@corp.example.com"
        labels.append(
            acl_principal_label(
                principal,
                kind="user",
                provider="sharepoint_onprem",
                display_name=f"User {login}",
                email=email,
                external_id=f"i:0#.w|corp\\{login}",
                direct=False,
                via=[GROUP],
            )
        )
        users.append(email)
        principals.append(principal)
    return DocumentIndexContext(
        document_id="doc-large-group",
        filename="shared.docx",
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        embedding_model="text-embedding-3-small",
        owner="ingest-system",
        connector_type="sharepoint_onprem",
        allowed_users=users,
        allowed_groups=[GROUP],
        allowed_principals=[*principals, GROUP],
        allowed_principal_labels=labels,
        ingest_run_id="run-large-group",
    )


def uncompressed_token(service: LangflowIngestTokenService, context: DocumentIndexContext) -> str:
    """The token as minted before the context was compressed."""
    now = int(time.time())
    return jwt.encode(
        {
            "aud": service.audience,
            "scope": "ingest:chunks",
            "jti": f"legacy-{now}",
            "iat": now,
            "exp": now + 300,
            "ctx": service._context_to_payload(context),
        },
        SECRET,
        algorithm="HS256",
    )


class RecordingWriter:
    def __init__(self):
        self.contexts: list[DocumentIndexContext] = []

    async def index_chunks(self, context, chunks, *, final=False):
        self.contexts.append(context)
        return {"indexed_chunks": len(chunks), "document_id": context.document_id}


@pytest.fixture(scope="module")
def callback():
    service = LangflowIngestTokenService(secret=SECRET, ttl_seconds=300)
    writer = RecordingWriter()
    app = FastAPI()
    app.add_api_route(INGEST_CALLBACK_PATH, ingest_langflow_chunks, methods=["POST"])
    app.dependency_overrides[get_langflow_ingest_token_service] = lambda: service
    app.dependency_overrides[get_document_index_writer] = lambda: writer

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Same uvicorn defaults as src/main.py, so the same header limit applies.
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            pytest.fail("callback server did not start")
        time.sleep(0.05)
    yield port, service, writer
    server.should_exit = True
    thread.join(timeout=5)


def post_batch(port: int, token: str) -> int:
    """POST one batch in 1 KiB segments, as a network delivers it; return
    the response status."""
    body = json.dumps(
        {
            "ingest_run_id": "run-large-group",
            "final": False,
            "chunks": [{"id": "c0", "text": "hello", "vector": [0.1, 0.2]}],
        }
    ).encode()
    request = (
        f"POST {INGEST_CALLBACK_PATH} HTTP/1.1\r\n"
        "Host: backend\r\n"
        f"Authorization: Bearer {token}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode() + body
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for start in range(0, len(request), 1024):
            try:
                conn.sendall(request[start : start + 1024])
            except OSError:
                break  # the server already answered and closed
            time.sleep(0.002)
        status_line = conn.makefile("rb").readline()
    return int(status_line.split()[1])


@pytest.mark.parametrize("members", [42, 200])
def test_large_group_token_reaches_the_callback(callback, members):
    port, service, writer = callback
    context = sharepoint_group_context(members)

    assert post_batch(port, service.create_token(context)) == 200
    indexed = writer.contexts[-1]
    assert indexed.allowed_users == context.allowed_users
    assert indexed.allowed_principals == context.allowed_principals
    assert indexed.allowed_principal_labels == context.allowed_principal_labels


def test_uncompressed_token_for_a_42_member_group_is_rejected(callback):
    """Guards the test itself: without compression the same request breaks the
    server's header limit, so the cases above really cross it."""
    port, service, _ = callback

    assert post_batch(port, uncompressed_token(service, sharepoint_group_context(42))) == 400
