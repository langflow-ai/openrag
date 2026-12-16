"""Public-interface tests against a stateful SharePoint REST transport."""

import asyncio
import base64
import io
import json
from contextlib import ExitStack, asynccontextmanager
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import httpx
import pytest
import requests
import sharepoint_onprem
from fastapi import FastAPI
from ldap3.core.exceptions import LDAPSocketOpenError
from requests_ntlm import HttpNtlmAuth
from sharepoint_onprem import SharePointOnPremConnector, _directory
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from api import plugin_connectors
from auth import permission_dependencies
from db.models import WorkspaceConfig
from dependencies import get_current_user, get_db_session, get_rbac_service
from session_manager import User
from utils.group_acl import canonical_group_role, canonical_user_principal

ORIGIN = "https://sharepoint.example.test"
SITE = "/sites/alpha"
LIBRARY = SITE + "/Docs"
NESTED = LIBRARY + "/team/nested"


def wide_folder(n):
    # Long names give IDs a realistic size (~200 B), as deep farm paths do.
    return f"{LIBRARY}/w-{'x' * 60}-{n:05d}"


def run(awaitable):
    return asyncio.run(awaitable)


def altered_file_id(file_id, *, library, path):
    decoded = json.loads(base64.urlsafe_b64decode(file_id + "=" * (-len(file_id) % 4)))
    decoded[3:] = [library, path]  # [kind, origin, site, library, path]
    return (
        base64.urlsafe_b64encode(json.dumps(decoded, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )


def role(name, low):
    # odata=verbose: an expanded collection and Edm.Int64 halves as strings.
    return {"results": [{"Name": name, "BasePermissions": {"High": "176", "Low": str(low)}}]}


READ = role("Read", 138612833)  # ViewListItems
EDIT = role("Edit", 1011030767)  # ViewListItems + EditListItems
FULL = role("Full Control", 4294967295)  # every right, ApproveItems included
LIMITED = role("Limited Access", 134418432)  # no ViewListItems
ALICE = {
    "Id": 12,
    "LoginName": "i:0#.w|corp\\alice",
    "Title": "Alice",
    "Email": "Alice@Corp.example",
    "PrincipalType": 1,
}
BOB = {
    "Id": 30,
    "LoginName": "i:0#.w|corp\\bob",
    "Title": "Bob",
    "Email": "bob@corp.example",
    "PrincipalType": 1,
}
FINANCE = {
    "Id": 15,
    "LoginName": "c:0+.w|s-1-5-21-1-2-3-1104",
    "Title": "CORP\\finance",
    "PrincipalType": 4,
}
ENGINEERING = {
    "Id": 31,
    "LoginName": "c:0+.w|s-1-5-21-1-2-3-1105",
    "Title": "CORP\\engineering",
    "PrincipalType": 4,
}
MEMBERS = {"Id": 7, "LoginName": "Alpha Members", "Title": "Alpha Members", "PrincipalType": 8}
OWNERS = {"Id": 3, "LoginName": "Alpha Owners", "Title": "Alpha Owners", "PrincipalType": 8}
LIMITED_USER = {
    "Id": 20,
    "LoginName": "i:0#.w|corp\\lim",
    "Title": "Limited",
    "Email": "lim@corp.example",
    "PrincipalType": 1,
}


def user_principal(login):
    return canonical_user_principal("spserver", ORIGIN, login.lower())


def group_role(login):
    return canonical_group_role("spserver", ORIGIN, login.lower())


def sharepoint_group_role(group_id, site=SITE):
    return canonical_group_role("spserver", ORIGIN, f"spgroup|{site}|{group_id}")


class SharePointServer:
    def __init__(self):
        self.calls = []
        self.count = 537
        self.next_origin = ORIGIN
        self.status = {}
        self.weird_path = None
        self.blocked_site = None
        self.file_modified = "2024-03-01T00:00:00Z"
        self.duplicate_folder = False
        self.ca_bundle = None
        self.library_visible = True
        self.sessions = []
        # Requested site path -> ServerRelativeUrl the web probe reports
        # (default: the path itself; None omits the field).
        self.web_urls = {}
        # Empty sibling folders under the library; every 500th holds one file.
        self.wide_folders = 0
        self.root_file = False
        # (endpoint, items) -> items, to inject malformed collection entries.
        self.mutate = None
        # Field overrides merged into file metadata responses.
        self.file_metadata = {}
        # "next": pages of 73 with __next; "none": honours $top, never sends
        # __next; "all": ignores $top and returns the whole collection.
        self.paging = "next"
        # Every file's effective role assignments (RoleAssignments on its item).
        self.role_assignments = [
            {"Member": MEMBERS, "RoleDefinitionBindings": EDIT},
            {"Member": OWNERS, "RoleDefinitionBindings": FULL},
            {"Member": ALICE, "RoleDefinitionBindings": READ},
            {"Member": FINANCE, "RoleDefinitionBindings": READ},
            {"Member": LIMITED_USER, "RoleDefinitionBindings": LIMITED},
        ]
        self.group_members = {7: [BOB, ENGINEERING], 3: []}
        self.draft_visibility = 0
        self.current_user = ALICE
        self.current_user_groups = [MEMBERS]
        # Called after serving file content, e.g. to save a new version mid-download.
        self.after_download = None
        # Login -> the low half of SP.BasePermissions GetUserEffectivePermissions reports.
        self.effective_low = {ALICE["LoginName"]: 138612833}

    def lists_calls(self):
        return sum("/_api/web/lists" in url for url in self.calls)

    def get(self, session, url, *, params, **options):
        assert isinstance(session.auth, HttpNtlmAuth)
        if session not in self.sessions:
            self.sessions.append(session)
        assert options == {
            "headers": {"Accept": "application/json;odata=verbose"},
            "timeout": (5, 20),
            "stream": True,
            "verify": self.ca_bundle or True,
            "allow_redirects": False,
        }
        prepared = requests.Request("GET", url, params=params).prepare().url
        self.calls.append(prepared)
        parts = urlsplit(prepared)
        assert f"{parts.scheme}://{parts.netloc}" == ORIGIN
        assert parts.path.startswith(SITE + "/_api/") or parts.path.startswith("/sites/beta/_api/")
        endpoint = unquote(parts.path.split("/_api/web", 1)[1]).removeprefix("/")
        query = parse_qs(parts.query)
        if self.blocked_site and parts.path.startswith(self.blocked_site + "/_api/"):
            return self.response(403, {})
        if self.status.get(endpoint) == "timeout":
            raise requests.exceptions.Timeout("secret password MUST NOT escape")
        if self.status.get(endpoint):
            return self.response(self.status[endpoint], {})
        if endpoint == "":
            site_path = parts.path.split("/_api/", 1)[0]
            web = {"Id": "site"}
            reported = self.web_urls.get(site_path, site_path or "/")
            if reported is not None:
                web["ServerRelativeUrl"] = reported
            return self.response(200, {"d": web})
        if endpoint == "lists":
            items = (
                [
                    {
                        "Title": "Documents",
                        "Hidden": False,
                        "RootFolder": {"ServerRelativeUrl": LIBRARY},
                    },
                    {
                        "Title": "Hidden",
                        "Hidden": True,
                        "RootFolder": {"ServerRelativeUrl": SITE + "/Hidden"},
                    },
                ]
                if parts.path.startswith(SITE) and self.library_visible
                else []
            )
        elif endpoint.startswith("GetFolderByServerRelativeUrl('"):
            folder, collection = endpoint.removeprefix("GetFolderByServerRelativeUrl('").split(
                "')/", 1
            )
            folder = folder.replace("''", "'")
            if folder == LIBRARY and collection == "Folders":
                # SharePoint lists the library's view pages/templates folder first.
                items = [
                    {"Name": "Forms", "ServerRelativeUrl": LIBRARY + "/Forms"},
                    {"Name": "team", "ServerRelativeUrl": LIBRARY + "/team"},
                ]
                if self.duplicate_folder:
                    items.append({"Name": "other", "ServerRelativeUrl": LIBRARY + "/other"})
                items += [
                    {"Name": wide_folder(n).rsplit("/", 1)[-1], "ServerRelativeUrl": wide_folder(n)}
                    for n in range(self.wide_folders)
                ]
            elif folder == LIBRARY and collection == "Files" and self.root_file:
                items = [{"Name": "root.txt", "ServerRelativeUrl": LIBRARY + "/root.txt"}]
            elif folder.startswith(LIBRARY + "/w-") and self.wide_folders:
                n = int(folder.rsplit("-", 1)[-1])
                items = (
                    [{"Name": f"wide-{n}.txt", "ServerRelativeUrl": f"{folder}/wide-{n}.txt"}]
                    if collection == "Files" and n % 500 == 0
                    else []
                )
            elif folder == LIBRARY + "/team" and collection == "Folders":
                items = [{"Name": "nested", "ServerRelativeUrl": NESTED}]
            elif folder == NESTED and collection == "Files":
                items = (
                    [
                        {
                            "Name": self.weird_path.rsplit("/", 1)[-1],
                            "ServerRelativeUrl": self.weird_path,
                        }
                    ]
                    if self.weird_path
                    else [
                        {
                            "Name": f"doc-{n}.txt",
                            "ServerRelativeUrl": f"{NESTED}/doc-{n}.txt",
                            "Length": 9,
                            "TimeLastModified": "2024-03-01T00:00:00Z",
                        }
                        for n in range(self.count)
                    ]
                )
            elif folder == LIBRARY + "/other" and collection == "Files" and self.duplicate_folder:
                items = [
                    {
                        "Name": "doc-0.txt",
                        "ServerRelativeUrl": LIBRARY + "/other/doc-0.txt",
                        "Length": 9,
                        "TimeLastModified": "2024-03-01T00:00:00Z",
                    }
                ]
            elif folder in (LIBRARY, LIBRARY + "/team", LIBRARY + "/other", NESTED):
                items = []
            else:
                return self.response(404, {})
        elif endpoint.startswith("GetFileByServerRelativeUrl('"):
            location = endpoint.removeprefix("GetFileByServerRelativeUrl('").split("')", 1)[0]
            if location == LIBRARY + "/other/doc-0.txt" and self.duplicate_folder:
                index = 0
            elif location.startswith(NESTED + "/doc-") and location.endswith(".txt"):
                try:
                    index = int(location.removeprefix(NESTED + "/doc-").removesuffix(".txt"))
                except ValueError:
                    return self.response(404, {})
            else:
                return self.response(404, {})
            if index >= self.count:
                return self.response(404, {})
            suffix = endpoint.split("')", 1)[1]
            if suffix == "/$value":
                if self.after_download:
                    self.after_download(self)
                return self.response(200, f"document {index}".encode())
            if suffix == "/ListItemAllFields/ParentList":
                return self.response(200, {"d": {"DraftVersionVisibility": self.draft_visibility}})
            if suffix == "/ListItemAllFields/GetUserEffectivePermissions(@user)":
                login = query["@user"][0].removeprefix("'").removesuffix("'").replace("''", "'")
                low = str(self.effective_low.get(login, 0))
                return self.response(
                    200, {"d": {"GetUserEffectivePermissions": {"High": "0", "Low": low}}}
                )
            if suffix == "/ListItemAllFields/RoleAssignments":
                items = list(self.role_assignments)
            elif suffix:
                return self.response(404, {})
            else:
                return self.response(
                    200,
                    {
                        "d": {
                            "Name": f"doc-{index}.txt",
                            "ServerRelativeUrl": location,
                            "Length": 9,
                            "TimeCreated": "2024-02-01T00:00:00Z",
                            "TimeLastModified": self.file_modified,
                            "ETag": '"version-1"',
                            "Level": 1,
                            "Author": {"__metadata": {"type": "SP.User"}, **ALICE},
                            **self.file_metadata,
                        }
                    },
                )
        elif endpoint.startswith("sitegroups/getbyid(") and endpoint.endswith(")/users"):
            group_id = int(endpoint.removeprefix("sitegroups/getbyid(").removesuffix(")/users"))
            if group_id not in self.group_members:
                return self.response(404, {})
            items = list(self.group_members[group_id])
        elif endpoint == "currentuser":
            return self.response(200, {"d": self.current_user})
        elif endpoint == "currentuser/groups":
            items = list(self.current_user_groups)
        else:
            return self.response(404, {})
        if self.mutate:
            items = self.mutate(endpoint, items)
        offset = int(query.get("$skiptoken", ["0"])[0])
        top = int(query.get("$top", ["200"])[0])
        if self.paging == "all":  # Ignores $top and returns the whole collection.
            size = len(items)
        elif self.paging == "none":  # Honours $top but never sends __next.
            size = top
        else:
            size = min(top, 73)  # Server pages independently of the UI.
        page = items[offset : offset + size]
        data = {"results": page}
        if self.paging == "next" and offset + size < len(items):
            q = {key: value[0] for key, value in query.items() if key != "$skiptoken"}
            q["$skiptoken"] = str(offset + size)
            data["__next"] = f"{self.next_origin}{parts.path}?{urlencode(q)}"
        return self.response(200, {"d": data})

    @staticmethod
    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        result.headers["Content-Length"] = str(len(content))
        result.raw = io.BytesIO(content)
        return result


@pytest.fixture
def connector(monkeypatch):
    server = SharePointServer()
    monkeypatch.setenv("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setattr(
        requests.Session, "get", lambda session, url, **kw: server.get(session, url, **kw)
    )
    adapter = SharePointOnPremConnector(
        {
            "root_url": ORIGIN,
            "username": "casey",
            "password": "dont-log-me",
            "domain": "CORP",
            "site_paths": "sites/alpha\nsites/beta",
            "user_id": "owner-123",
        }
    )
    return adapter, server


def navigate(adapter):
    sites = run(adapter.list_children(None, None, 1))
    assert sites["nodes"][0]["name"] == "alpha"
    assert run(adapter.list_children(None, sites["next_cursor"], 1))["nodes"][0]["name"] == "beta"
    site = sites["nodes"][0]
    library = run(adapter.list_children(site["id"]))["nodes"][0]
    folder = run(adapter.list_children(library["id"]))["nodes"][0]
    nested = run(adapter.list_children(folder["id"]))["nodes"][0]
    return library, nested


def test_navigation_inventory_and_download(connector):
    adapter, server = connector
    assert run(adapter.authenticate()) is True
    library, nested = navigate(adapter)
    assert library["name"] == "Documents"
    assert (
        len(run(adapter.list_children(run(adapter.list_children())["nodes"][0]["id"]))["nodes"])
        == 1
    )
    assert nested["parent_id"] is not None
    names = []
    cursor = None
    while True:
        page = run(adapter.list_children(nested["id"], cursor, 67))
        names.extend(node["name"] for node in page["nodes"])
        assert all(
            node["kind"] == "file" and node["parent_id"] == nested["id"] for node in page["nodes"]
        )
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(names) == len(set(names)) == 537
    inventory = []
    token = None
    while True:
        result = run(adapter.list_files(page_token=token, max_files=99))
        inventory.extend(result["files"])
        token = result["next_page_token"]
        if token is None:
            break
    assert len(inventory) == len({entry["id"] for entry in inventory})
    assert set(entry["name"] for entry in inventory) == set(names)
    selected = next(entry for entry in inventory if entry["name"] == "doc-536.txt")
    document = run(adapter.get_file_content(selected["id"]))
    assert document.content == b"document 536"
    assert document.acl.owner is None  # the host indexes the syncing user
    assert document.acl.allowed_users == [
        "bob@corp.example",
        "Alice@Corp.example",
        "alice@corp.example",
    ]
    assert document.modified_time.isoformat() == "2024-03-01T00:00:00+00:00"
    assert document.source_url == ORIGIN + NESTED + "/doc-536.txt"
    assert any(call.endswith("/$value") for call in server.calls)


def test_untrusted_ids_and_continuation_cannot_leave_configured_scope(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    page = run(adapter.list_children(nested["id"], None, 1))
    file_id = page["nodes"][0]["id"]
    with pytest.raises(ValueError, match="configured SharePoint"):
        run(
            adapter.get_file_content(
                altered_file_id(
                    file_id, library="/sites/other/Docs", path="/sites/other/Docs/secret.txt"
                )
            )
        )
    with pytest.raises(ValueError, match="configured SharePoint libraries"):
        run(
            adapter.get_file_content(
                altered_file_id(file_id, library=LIBRARY, path=SITE + "/AnotherLibrary/secret.txt")
            )
        )
    with pytest.raises(ValueError, match="picker cursor"):
        run(adapter.list_children(None, page["next_cursor"], 1))
    server.next_origin = "https://attacker.example"
    with pytest.raises(ValueError, match="approved origin"):
        run(adapter.list_children(nested["id"], None, 1))
    assert all(urlsplit(url).netloc == "sharepoint.example.test" for url in server.calls)


def test_download_not_found_denied_timeout_and_redirect_are_distinct(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    path = "GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')/$value"
    server.status[path] = 404
    with pytest.raises(FileNotFoundError):
        run(adapter.get_file_content(file_id))
    server.status[path] = 403
    with pytest.raises(PermissionError):
        run(adapter.get_file_content(file_id))
    server.status[path] = "timeout"
    with pytest.raises(TimeoutError, match="timed out") as error:
        run(adapter.get_file_content(file_id))
    assert "dont-log-me" not in str(error.value)
    server.status[path] = 302
    with pytest.raises(RuntimeError, match="HTTP 302"):
        run(adapter.get_file_content(file_id))


def test_authentication_failures_are_logged_for_the_operator(connector, monkeypatch, caplog):
    adapter, server = connector
    original = server.response

    def with_challenge(status, payload):
        result = original(status, payload)
        # Server-controlled: line breaks must not reach the log.
        result.headers["WWW-Authenticate"] = "NTLM\r\nInjected: header"
        return result

    server.response = with_challenge
    server.status[""] = 401
    with caplog.at_level("ERROR", logger="sharepoint_onprem"):
        assert run(adapter.authenticate()) is False
    denied = [r.getMessage() for r in caplog.records]
    assert any("HTTP 401" in m and "challenge: NTLM Injected: header" in m for m in denied)
    assert not any("\n" in m or "\r" in m for m in denied)

    server.status[""] = "timeout"
    with caplog.at_level("ERROR", logger="sharepoint_onprem"), pytest.raises(TimeoutError):
        run(adapter.authenticate())
    assert any(
        "timed out" in r.getMessage() and "5s connect, 20s read" in r.getMessage()
        for r in caplog.records
    )

    def refuse(session, url, **options):
        raise requests.exceptions.SSLError("secret password MUST NOT escape")

    monkeypatch.setattr(requests.Session, "get", refuse)
    with caplog.at_level("ERROR", logger="sharepoint_onprem"), pytest.raises(ConnectionError):
        run(adapter.authenticate())
    assert any("SSLError" in r.getMessage() for r in caplog.records)
    assert all(r.levelname == "ERROR" for r in caplog.records)
    assert "dont-log-me" not in caplog.text and "MUST NOT escape" not in caplog.text


def test_rejected_settings_are_logged_before_the_error_propagates(connector, monkeypatch, caplog):
    adapter, _ = connector
    monkeypatch.delenv("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS")
    with (
        caplog.at_level("ERROR", logger="sharepoint_onprem"),
        pytest.raises(ValueError, match="Operator"),
    ):
        run(adapter.authenticate())
    assert any(
        "settings were rejected" in r.getMessage() and "Operator must configure" in r.getMessage()
        for r in caplog.records
    )
    assert "dont-log-me" not in caplog.text


def test_operator_allowlist_and_response_limits(connector, monkeypatch):
    adapter, server = connector
    monkeypatch.delenv("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS")
    with pytest.raises(ValueError, match="Operator"):
        run(adapter.authenticate())
    monkeypatch.setenv("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS", ORIGIN)
    adapter = SharePointOnPremConnector(
        {**adapter.config, "root_url": "http://sharepoint.example.test"}
    )
    with pytest.raises(ValueError, match="HTTPS"):
        run(adapter.authenticate())
    adapter = SharePointOnPremConnector({**adapter.config, "root_url": ORIGIN})
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    original = server.response

    def oversized(status, payload):
        result = original(status, payload)
        if isinstance(payload, bytes):
            result.headers["Content-Length"] = str(60 * 1024 * 1024)
        return result

    server.response = oversized
    with pytest.raises(ValueError, match="size limit"):
        run(adapter.get_file_content(file_id))


def test_plain_http_root_site_requires_explicit_insecure_opt_in(monkeypatch):
    origin = "http://sharepoint.example.test"
    requested = []

    def get(session, url, *, params, **options):
        requested.append(urlsplit(url).path)
        if url == origin + "/_api/web/lists":
            library = {
                "Title": "Docs",
                "Hidden": False,
                "RootFolder": {"ServerRelativeUrl": "/Docs"},
            }
            payload = {"d": {"results": [library]}}
        else:
            payload = {"d": {"Id": "root", "ServerRelativeUrl": "/"}}
        return SharePointServer.response(200, payload)

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setenv("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS", origin)
    config = {"root_url": origin, "username": "u", "password": "p", "site_paths": "/"}
    with pytest.raises(ValueError, match="HTTPS"):
        run(SharePointOnPremConnector(config).authenticate())
    assert requested == []
    monkeypatch.setenv("OPENRAG_SHAREPOINT_ALLOW_INSECURE_HTTP", "true")
    adapter = SharePointOnPremConnector(config)
    assert run(adapter.authenticate()) is True
    site = run(adapter.list_children())["nodes"]
    assert [node["name"] for node in site] == ["Root site"]
    libraries = run(adapter.list_children(site[0]["id"]))["nodes"]
    assert [node["name"] for node in libraries] == ["Docs"]
    assert requested[0] == "/_api/web"


def test_explicit_operator_ca_bundle_is_used_without_environment_proxies(
    connector, monkeypatch, tmp_path
):
    adapter, server = connector
    ca_bundle = tmp_path / "sharepoint-ca.pem"
    ca_bundle.write_text("operator-provided PEM bundle")
    monkeypatch.setenv("OPENRAG_SHAREPOINT_CA_BUNDLE", str(ca_bundle))
    server.ca_bundle = str(ca_bundle)
    fresh = SharePointOnPremConnector(adapter.config)
    assert run(fresh.authenticate()) is True
    assert fresh._session().trust_env is False

    monkeypatch.setenv("OPENRAG_SHAREPOINT_CA_BUNDLE", "relative.pem")
    with pytest.raises(ValueError, match="absolute"):
        run(SharePointOnPremConnector(adapter.config).authenticate())
    monkeypatch.setenv("OPENRAG_SHAREPOINT_CA_BUNDLE", str(tmp_path))
    with pytest.raises(ValueError, match="regular file"):
        run(SharePointOnPremConnector(adapter.config).authenticate())


@pytest.mark.parametrize("unset", ["", "   "])
def test_blank_ca_bundle_means_unset_and_uses_default_trust(connector, monkeypatch, unset):
    # Compose and .env files commonly export an unset variable as empty.
    adapter, server = connector
    monkeypatch.setenv("OPENRAG_SHAREPOINT_CA_BUNDLE", unset)
    fresh = SharePointOnPremConnector(adapter.config)
    assert run(fresh.authenticate()) is True
    assert fresh._ca_bundle is None  # requests are verified with verify=True


def test_legacy_rest_refuses_ambiguous_resource_path_names(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    for name in ("budget#2024.txt", "percent%20literal.txt"):
        server.weird_path = NESTED + "/" + name
        with pytest.raises(ValueError, match="ResourcePath"):
            run(adapter.list_children(nested["id"]))
    for site in ("sites/alpha#external", "sites/alpha%25"):
        invalid = SharePointOnPremConnector({**adapter.config, "site_paths": site})
        with pytest.raises(ValueError, match="ResourcePath"):
            run(invalid.authenticate())


def first_file(adapter):
    _, nested = navigate(adapter)
    return run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]


def reader_names(acl):
    return {label["display_name"] for label in acl.allowed_principal_labels}


ASSIGNMENTS = (
    "GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')/ListItemAllFields/RoleAssignments"
)
MEMBERS_USERS = "sitegroups/getbyid(7)/users"
EVERY_READER = {
    "Alpha Members",
    "Bob",
    "CORP\\engineering",
    "Alpha Owners",
    "Alice",
    "CORP\\finance",
}


def test_download_records_who_sharepoint_lets_read_the_file(connector):
    adapter, server = connector
    acl = run(adapter.get_file_content(first_file(adapter))).acl
    # Users by e-mail as sent and lower-cased, SharePoint groups expanded to their
    # members, AD groups recorded; the Limited Access grant lets no one read.
    assert acl.allowed_users == ["bob@corp.example", "Alice@Corp.example", "alice@corp.example"]
    assert acl.allowed_groups == [
        sharepoint_group_role(7),
        group_role(ENGINEERING["LoginName"]),
        sharepoint_group_role(3),
        group_role(FINANCE["LoginName"]),
    ]
    assert acl.allowed_principals == [
        sharepoint_group_role(7),
        user_principal(BOB["LoginName"]),
        group_role(ENGINEERING["LoginName"]),
        sharepoint_group_role(3),
        user_principal(ALICE["LoginName"]),
        group_role(FINANCE["LoginName"]),
    ]
    assert reader_names(acl) == {"Alice", "Alpha Members", "Alpha Owners", "CORP\\finance"}
    assert acl.owner is None


def test_large_group_member_details_are_opt_in_without_changing_grants(connector, monkeypatch):
    monkeypatch.delenv("OPENRAG_SHAREPOINT_GROUP_MEMBER_DETAILS_ENABLED", raising=False)
    adapter, server = connector
    server.group_members[7].extend(
        {
            **BOB,
            "Id": 100 + i,
            "LoginName": f"i:0#.w|corp\\member{i}",
            "Title": f"Member {i}",
            "Email": f"member{i}@corp.example",
        }
        for i in range(1000)
    )
    server.role_assignments.append({"Member": BOB, "RoleDefinitionBindings": READ})
    file_id = first_file(adapter)
    default_acl = run(adapter.get_file_content(file_id)).acl
    monkeypatch.setenv("OPENRAG_SHAREPOINT_GROUP_MEMBER_DETAILS_ENABLED", "false")
    assert run(adapter.get_file_content(file_id)).acl == default_acl
    assert reader_names(default_acl) == {
        "Alice",
        "Alpha Members",
        "Alpha Owners",
        "Bob",
        "CORP\\finance",
    }
    assert all("via" not in label for label in default_acl.allowed_principal_labels)

    monkeypatch.setenv("OPENRAG_SHAREPOINT_GROUP_MEMBER_DETAILS_ENABLED", "true")
    enabled_acl = run(adapter.get_file_content(file_id)).acl
    assert "member999@corp.example" in default_acl.allowed_users
    assert enabled_acl.allowed_users == default_acl.allowed_users
    assert enabled_acl.allowed_groups == default_acl.allowed_groups
    assert enabled_acl.allowed_principals == default_acl.allowed_principals
    member_labels = {
        label["display_name"]
        for label in enabled_acl.allowed_principal_labels
        if sharepoint_group_role(7) in label.get("via", [])
    }
    assert member_labels == {"Bob", "CORP\\engineering", *(f"Member {i}" for i in range(1000))}


def test_labels_say_whether_access_is_direct_or_through_a_group(connector, monkeypatch):
    monkeypatch.setenv("OPENRAG_SHAREPOINT_GROUP_MEMBER_DETAILS_ENABLED", "true")
    adapter, server = connector
    # Bob is a member of Alpha Members and is also granted directly.
    server.role_assignments.append({"Member": BOB, "RoleDefinitionBindings": READ})
    acl = run(adapter.get_file_content(first_file(adapter))).acl
    labels = {label["display_name"]: label for label in acl.allowed_principal_labels}
    members = sharepoint_group_role(7)
    assert (labels["Bob"]["direct"], labels["Bob"]["via"]) == (True, [members])
    assert (labels["CORP\\engineering"]["direct"], labels["CORP\\engineering"]["via"]) == (
        False,
        [members],
    )
    assert labels["Alice"]["direct"] is True and "via" not in labels["Alice"]
    assert labels["Alpha Members"]["direct"] is True
    # Display metadata only: who can read is unchanged.
    assert "bob@corp.example" in acl.allowed_users


@pytest.mark.parametrize("login", ["i:0#.w|corp\\bob", "i:05.t|adfs|bob@corp.example"])
def test_user_without_email_is_listed_by_full_login(connector, login):
    # Stripped, the SAML account name would alias any OpenRAG user signing in as
    # bob@corp.example; the full claims login cannot match an OpenRAG identity.
    adapter, server = connector
    no_mail = {**BOB, "LoginName": login, "Email": ""}
    server.role_assignments = [{"Member": no_mail, "RoleDefinitionBindings": READ}]
    acl = run(adapter.get_file_content(first_file(adapter))).acl
    assert acl.allowed_users == [login]
    assert acl.allowed_principals == [user_principal(login)]


@pytest.mark.parametrize(
    ("visibility", "readers"),
    [
        (0, EVERY_READER),
        (1, {"Alpha Members", "Bob", "CORP\\engineering", "Alpha Owners"}),
        (2, {"Alpha Owners", "Alice"}),  # approvers and the item's author
    ],
)
def test_draft_version_is_readable_only_by_who_may_see_drafts(
    connector, monkeypatch, visibility, readers
):
    monkeypatch.setenv("OPENRAG_SHAREPOINT_GROUP_MEMBER_DETAILS_ENABLED", "true")
    adapter, server = connector
    server.file_metadata = {"Level": 2}
    server.draft_visibility = visibility
    assert reader_names(run(adapter.get_file_content(first_file(adapter))).acl) == readers


def test_draft_author_without_read_access_is_not_a_reader(connector):
    adapter, server = connector
    server.file_metadata = {"Level": 2}
    server.draft_visibility = 2
    server.effective_low = {}  # Alice still authored the file but lost access to it.
    assert reader_names(run(adapter.get_file_content(first_file(adapter))).acl) == {"Alpha Owners"}


@pytest.mark.parametrize(
    ("visibility", "right"),
    [(1, 0x4), (2, 0x10)],  # Edit Items, Approve Items without View Items
)
def test_draft_right_without_view_items_is_not_a_reader(connector, visibility, right):
    adapter, server = connector
    server.file_metadata = {"Level": 2}
    server.draft_visibility = visibility
    server.effective_low = {}
    server.role_assignments = [
        {"Member": BOB, "RoleDefinitionBindings": role("Custom", right)},
        # Rights split across two bindings of one assignment still count.
        {
            "Member": ALICE,
            "RoleDefinitionBindings": {
                "results": [
                    *role("Custom", right)["results"],
                    *READ["results"],
                ]
            },
        },
    ]
    assert reader_names(run(adapter.get_file_content(first_file(adapter))).acl) == {"Alice"}


def missing_bindings(server):
    server.role_assignments.append({"Member": ALICE})


def missing_level(server):
    server.file_metadata = {"Level": None}


def unknown_level(server):
    server.file_metadata = {"Level": 3}


def missing_login(server):
    server.role_assignments.append(
        {"Member": {"Id": 40, "PrincipalType": 1}, "RoleDefinitionBindings": READ}
    )


def unknown_draft_visibility(server):
    server.file_metadata = {"Level": 2}
    server.draft_visibility = 7


def denied(endpoint):
    return lambda server: server.status.update({endpoint: 403})


def missing(endpoint):
    return lambda server: server.status.update({endpoint: 404})


@pytest.mark.parametrize(
    "break_permissions",
    [
        denied(ASSIGNMENTS),
        missing(ASSIGNMENTS),
        missing(MEMBERS_USERS),
        missing_bindings,
        missing_login,
        missing_level,
        unknown_level,
        unknown_draft_visibility,
    ],
)
def test_unusable_permissions_leave_the_file_to_the_connection_owner(
    connector, caplog, break_permissions
):
    adapter, server = connector
    file_id = first_file(adapter)
    break_permissions(server)
    with caplog.at_level("ERROR"):
        document = run(adapter.get_file_content(file_id))
    # Indexed, and replaces earlier grants, with no SharePoint reader: only the
    # syncing OpenRAG user (the indexed owner) can find it. Never a deletion.
    assert document.content == b"document 0"
    assert (document.acl.allowed_users, document.acl.allowed_principals) == ([], [])
    assert document.acl.allowed_groups == []
    assert "Failed to read SharePoint permissions for a file" in caplog.text


def test_hidden_group_membership_drops_only_that_groups_members(connector, caplog):
    adapter, server = connector
    file_id = first_file(adapter)
    server.status[MEMBERS_USERS] = 403  # "Who can view membership": Group Members
    with caplog.at_level("ERROR", logger="sharepoint_onprem"):
        acl = run(adapter.get_file_content(file_id)).acl
        run(adapter.get_file_content(file_id))
    # Direct grants survive; the group is still recorded, so a member who
    # connects their own account matches it. Its members are not expanded.
    assert "alice@corp.example" in acl.allowed_users
    assert "bob@corp.example" not in acl.allowed_users
    assert sharepoint_group_role(7) in acl.allowed_groups
    assert sharepoint_group_role(7) in acl.allowed_principals
    assert "Failed to read SharePoint permissions for a file" not in caplog.text
    assert caplog.text.count("Cannot read the members of SharePoint group 7") == 1


@pytest.mark.parametrize("endpoint", [ASSIGNMENTS, MEMBERS_USERS])
def test_transient_permission_failure_fails_the_download(connector, endpoint):
    adapter, server = connector
    file_id = first_file(adapter)
    server.status[endpoint] = "timeout"
    with pytest.raises(TimeoutError):
        run(adapter.get_file_content(file_id))


def test_checked_out_file_fails_without_downloading_or_deleting(connector):
    adapter, server = connector
    file_id = first_file(adapter)
    server.file_metadata = {"Level": 255}
    # A RuntimeError (not FileNotFoundError) keeps the indexed version and its
    # grants: the file is neither re-indexed owner-only nor deleted.
    with pytest.raises(RuntimeError, match="checked out"):
        run(adapter.get_file_content(file_id))
    assert not any("/$value" in unquote(call) for call in server.calls)
    assert not any("/RoleAssignments" in unquote(call) for call in server.calls)


def test_file_checked_out_during_download_fails_without_deleting(connector):
    adapter, server = connector
    file_id = first_file(adapter)
    server.after_download = lambda server: server.file_metadata.update({"Level": 255})
    with pytest.raises(RuntimeError, match="changed during download"):
        run(adapter.get_file_content(file_id))


def test_version_saved_during_download_fails_without_deleting(connector):
    adapter, server = connector
    file_id = first_file(adapter)
    server.after_download = lambda server: server.file_metadata.update(
        {"ETag": '"version-2"', "Level": 2}
    )
    with pytest.raises(RuntimeError, match="changed during download"):
        run(adapter.get_file_content(file_id))


def test_role_assignments_and_group_members_follow_continuations(connector):
    adapter, server = connector
    people = [
        {
            "Id": 100 + n,
            "LoginName": f"i:0#.w|corp\\user{n}",
            "Title": f"User {n}",
            "Email": f"user{n}@corp.example",
            "PrincipalType": 1,
        }
        for n in range(160)
    ]
    server.role_assignments = [
        {"Member": person, "RoleDefinitionBindings": READ} for person in people[:80]
    ] + [{"Member": MEMBERS, "RoleDefinitionBindings": READ}]
    server.group_members = {7: people[80:]}
    acl = run(adapter.get_file_content(first_file(adapter))).acl
    assert acl.allowed_users == [f"user{n}@corp.example" for n in range(160)]
    continued = [unquote(call) for call in server.calls if "$skiptoken" in unquote(call)]
    assert any("RoleAssignments" in call for call in continued)
    assert any("sitegroups/getbyid(7)" in call for call in continued)


def test_group_member_removed_between_syncs_loses_access(connector):
    adapter, server = connector
    file_id = first_file(adapter)
    assert "bob@corp.example" in run(adapter.get_file_content(file_id)).acl.allowed_users
    server.group_members[7] = [ENGINEERING]  # Bob leaves Alpha Members.
    assert "bob@corp.example" not in run(adapter.get_file_content(file_id)).acl.allowed_users


def test_connected_user_matches_the_principals_recorded_at_ingest(connector):
    adapter, server = connector
    acl = run(adapter.get_file_content(first_file(adapter))).acl
    principals = run(adapter.get_current_user_principals())
    roles = run(adapter.get_current_user_group_roles())
    assert principals == [user_principal(ALICE["LoginName"])]
    # Groups per nominated site: SharePoint group IDs are site-collection scoped.
    assert roles == [sharepoint_group_role(7), sharepoint_group_role(7, "/sites/beta")]
    assert set(principals + roles) & set(acl.allowed_principals) == {
        user_principal(ALICE["LoginName"]),
        sharepoint_group_role(7),
    }
    before = len(server.calls)
    labels = run(adapter.get_current_user_principal_labels())
    assert {label["display_name"] for label in labels} == {"Alice", "Alpha Members"}
    assert len(server.calls) == before  # one lookup serves every hook


def test_ad_only_document_matches_connected_reader_and_revokes_without_reingest(
    connector, monkeypatch, tmp_path
):
    from types import SimpleNamespace

    adapter, server = connector
    server.role_assignments = [{"Member": ENGINEERING, "RoleDefinitionBindings": READ}]
    acl = run(adapter.get_file_content(first_file(adapter))).acl
    server.current_user = BOB
    password_file = tmp_path / "bind-password"
    password_file.write_text("fixture-password\n")
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}", poolclass=NullPool
    )
    make_session = async_sessionmaker(engine)

    async def prepare_database():
        async with engine.begin() as db:
            await db.run_sync(WorkspaceConfig.__table__.create)

    async def get_session():
        async with make_session() as session:
            yield session

    async def select_profile(profile):
        async with asynccontextmanager(get_session)() as session:
            return await adapter.save_directory_settings(session, profile, None)

    run(prepare_database())
    monkeypatch.setattr(_directory, "get_session", get_session)
    for name, value in {
        "ORIGIN": ORIGIN,
        "DOMAIN": "CORP",
        "HOST": "dc.corp.example",
        "BASE_DN": "DC=corp,DC=example",
        "BIND_DN": "CN=Reader,DC=corp,DC=example",
        "PASSWORD_FILE": str(password_file),
    }.items():
        monkeypatch.setenv(f"OPENRAG_SHAREPOINT_AD_{name}", value)

    class Directory:
        sid = bytes.fromhex("01050000000000051500000001000000020000000300000051040000")
        user_sid = bytes.fromhex("01050000000000051500000001000000020000000300000052040000")
        foreign_sid = bytes.fromhex("01050000000000051500000004000000050000000600000051040000")
        unavailable = False

        def __init__(self, server, **options):
            self.entries = []

        def __enter__(self):
            if self.unavailable:
                raise LDAPSocketOpenError("directory offline")
            return self

        def __exit__(self, *exc):
            return False

        def search(self, base, query, *, attributes=(), **options):
            if query == "(objectClass=*)":
                self.entries = [SimpleNamespace(entry_dn=base)]
                return True
            if "(sAMAccountName=bob)" not in query:
                self.entries = []
                return
            raw = {"objectSid": [self.user_sid]}
            if "tokenGroups" in attributes:
                raw["tokenGroups"] = (
                    [self.sid, self.foreign_sid] if self.sid else [self.foreign_sid]
                )
            self.entries = [
                SimpleNamespace(entry_dn="CN=Bob,DC=corp,DC=example", entry_raw_attributes=raw)
            ]

    monkeypatch.setattr(_directory, "Connection", Directory)

    def matching_roles():
        return set(run(adapter.get_current_user_group_roles())) & set(acl.allowed_principals)

    assert acl.allowed_users == []
    assert not matching_roles()
    approved = {"origin": ORIGIN, "domain": "CORP"}

    async def configure_from_admin_api():
        app = FastAPI()
        endpoint = "/connectors/{connector_type}/directory"
        app.add_api_route(endpoint, plugin_connectors.directory_settings)
        app.add_api_route(endpoint, plugin_connectors.save_directory_settings, methods=["PUT"])
        app.add_api_route(
            endpoint + "/test", plugin_connectors.test_directory_connection, methods=["POST"]
        )

        async def resolve_user_id(user):
            return user.user_id

        async def current_user():
            return User(user_id=role, email=f"{role}@example.test", name=role)

        async def permissions(user_id, *, role_override=None):
            return {"connectors:manage:access"} if user_id == "admin" else set()

        async def audit_denied(*args):
            pass

        app.dependency_overrides[get_current_user] = current_user
        app.dependency_overrides[get_db_session] = get_session
        app.dependency_overrides[get_rbac_service] = lambda: SimpleNamespace(
            get_user_permissions=permissions, audit_denied=audit_denied
        )
        monkeypatch.setattr(permission_dependencies, "_resolve_db_user_id", resolve_user_id)
        monkeypatch.setattr(
            plugin_connectors, "get_plugin_connector_class", lambda _: type(adapter)
        )
        monkeypatch.setenv("OPENRAG_RBAC_ENFORCE", "false")
        url = "/connectors/sharepoint_onprem/directory"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            role = "reader"
            assert (await client.get(url)).status_code == 403
            assert (await client.put(url, json={"profile": approved})).status_code == 403
            assert (await client.post(url + "/test")).status_code == 403
            role = "admin"
            assert (await client.get(url)).json() == {"profile": approved, "enabled": False}
            assert (await client.post(url + "/test")).json() == {"verified": True}
            assert (
                await client.put(
                    url, json={"profile": {**approved, "origin": "https://other.example"}}
                )
            ).status_code == 422
            assert (await client.put(url, json={"profile": approved})).json() == {
                "profile": approved,
                "enabled": True,
            }
            assert (await client.get(url)).json() == {"profile": approved, "enabled": True}

    run(configure_from_admin_api())
    assert matching_roles() == {group_role(ENGINEERING["LoginName"])}
    assert group_role("c:0+.w|s-1-5-21-4-5-6-1105") not in run(
        adapter.get_current_user_group_roles()
    )

    Directory.unavailable = True
    assert not matching_roles()
    assert sharepoint_group_role(7) in run(adapter.get_current_user_group_roles())
    Directory.unavailable = False
    assert matching_roles()

    monkeypatch.setenv("OPENRAG_SHAREPOINT_AD_DOMAIN", "OTHER")
    assert not matching_roles()
    monkeypatch.setenv("OPENRAG_SHAREPOINT_AD_DOMAIN", "CORP")
    monkeypatch.setenv("OPENRAG_SHAREPOINT_AD_ORIGIN", "https://other.example")
    assert not matching_roles()
    monkeypatch.setenv("OPENRAG_SHAREPOINT_AD_ORIGIN", ORIGIN)

    run(select_profile(None))
    assert not matching_roles()
    run(select_profile(approved))
    assert matching_roles()

    Directory.sid = None
    assert not matching_roles()
    run(engine.dispose())


@pytest.mark.parametrize(
    ("blocked", "readable"),
    [("/sites/beta", SITE), (SITE, "/sites/beta")],
)
def test_site_refusing_the_connected_user_drops_only_that_sites_groups(
    connector, caplog, blocked, readable
):
    adapter, server = connector
    server.blocked_site = blocked
    with caplog.at_level("WARNING", logger="sharepoint_onprem"):
        principals = run(adapter.get_current_user_principals())
        roles = run(adapter.get_current_user_group_roles())
    # The user principal still comes from the site that answers.
    assert principals == [user_principal(ALICE["LoginName"])]
    assert roles == [sharepoint_group_role(7, readable)]
    assert "cannot read its groups on nominated site path" in caplog.text


def test_connected_user_refused_by_every_site_has_no_identity(connector):
    adapter, server = connector
    server.status.update({"currentuser": 403})
    with pytest.raises(PermissionError):
        run(adapter.get_current_user_principals())


def test_transient_identity_failure_is_raised_not_cached(connector):
    adapter, server = connector
    server.status["currentuser/groups"] = "timeout"
    with pytest.raises(TimeoutError):
        run(adapter.get_current_user_group_roles())
    server.status.clear()
    assert run(adapter.get_current_user_group_roles()) == [
        sharepoint_group_role(7),
        sharepoint_group_role(7, "/sites/beta"),
    ]


def test_authentication_checks_every_nominated_site(connector):
    adapter, server = connector
    server.blocked_site = "/sites/beta"
    assert run(adapter.authenticate()) is False
    assert adapter.is_authenticated is False
    assert any("/sites/beta/_api/web" in url for url in server.calls)


# Review r4540370401: SharePoint resolves URLs case-insensitively but scope
# checks are exact, so a casing mismatch would hide every library behind a
# successful Test. Authentication must reject it and log the server's path.


def test_site_path_casing_mismatch_fails_authentication_with_hint(connector, caplog):
    adapter, server = connector
    server.web_urls[SITE] = "/sites/Alpha"
    with caplog.at_level("ERROR", logger="sharepoint_onprem"):
        with pytest.raises(ValueError, match=r"casing.*'/sites/Alpha'"):
            run(adapter.authenticate())
    assert adapter.is_authenticated is False
    assert server.lists_calls() == 0  # rejected before any library listing
    messages = [record.getMessage() for record in caplog.records]
    assert any("'/sites/alpha'" in m and "'/sites/Alpha'" in m for m in messages)
    assert all(record.levelname == "ERROR" for record in caplog.records)
    assert not any("dont-log-me" in m for m in messages)

    # A failure is never cached: once the server agrees, the next probe passes.
    del server.web_urls[SITE]
    assert run(adapter.authenticate()) is True
    assert server.lists_calls() > 0


def test_nominated_non_site_path_is_rejected(connector, caplog):
    adapter, server = connector
    # A library or folder path resolves to its containing web.
    server.web_urls[SITE] = "/sites"
    with caplog.at_level("ERROR", logger="sharepoint_onprem"):
        with pytest.raises(ValueError, match="not a site URL"):
            run(adapter.authenticate())
    assert any("not a site URL" in record.getMessage() for record in caplog.records)
    assert server.lists_calls() == 0


def test_site_response_without_server_relative_url_fails_closed(connector):
    adapter, server = connector
    server.web_urls["/sites/beta"] = None
    with pytest.raises(ValueError, match="missing ServerRelativeUrl"):
        run(adapter.authenticate())
    assert adapter.is_authenticated is False


# Review r4540370415: the inventory token must not grow with library breadth.
# A breadth-first queue of folder IDs overflowed _MAX_TOKEN_BYTES at ~1-2k
# folders and failed every whole-library sync.


def full_inventory(adapter, max_files, tokens=None):
    inventory, token = [], None
    for _ in range(10_000):  # Host loops have no guard; a stuck cursor must fail here.
        result = run(adapter.list_files(page_token=token, max_files=max_files))
        inventory.extend(result["files"])
        token = result["next_page_token"]
        if tokens is not None and token is not None:
            tokens.append(token)
        if token is None:
            return inventory
    raise AssertionError("inventory did not terminate")


NESTED_DOCS = {f"doc-{n}.txt" for n in range(537)}


def test_inventory_token_stays_bounded_for_wide_libraries(connector):
    adapter, server = connector
    server.wide_folders = 2500
    server.root_file = True
    tokens = []
    inventory = full_inventory(adapter, None, tokens)
    assert tokens and max(len(token) for token in tokens) < 8 * 1024
    assert len(inventory) == len({entry["id"] for entry in inventory})
    expected = NESTED_DOCS | {"root.txt"} | {f"wide-{n}.txt" for n in range(0, 2500, 500)}
    assert {entry["name"] for entry in inventory} == expected


def test_inventory_resumes_mid_page_without_gaps_or_duplicates(connector):
    adapter, server = connector
    inventory = full_inventory(adapter, 7)
    assert len(inventory) == len({entry["id"] for entry in inventory}) == 537
    assert {entry["name"] for entry in inventory} == NESTED_DOCS


def test_inventory_request_budget_still_makes_progress(connector, monkeypatch):
    adapter, server = connector
    monkeypatch.setattr(sharepoint_onprem, "_MAX_INVENTORY_REQUESTS", 1)
    inventory = full_inventory(adapter, 1000)
    assert {entry["name"] for entry in inventory} == NESTED_DOCS


def test_inventory_depth_limit_fails_closed(connector, monkeypatch, caplog):
    adapter, server = connector
    # root + site + library fill three frames; the library's first folder exceeds it.
    monkeypatch.setattr(sharepoint_onprem, "_MAX_INVENTORY_DEPTH", 3)
    with caplog.at_level("ERROR", logger="sharepoint_onprem"):
        with pytest.raises(ValueError, match="depth"):
            run(adapter.list_files())
    assert any("nesting exceeds 3 levels" in record.getMessage() for record in caplog.records)


_ROOT = [None, None, 0]


@pytest.mark.parametrize(
    "state",
    [
        {"queue": [None], "cursor": None},  # the former breadth-first shape
        {"stack": []},
        {"stack": [["forged", None, 0]]},  # root frame must have no parent
        {"stack": [_ROOT, [None, None, 0]]},  # only the root frame may lack a parent
        {"stack": [[None, None, True]]},
        {"stack": [[None, None, -1]]},
        {"stack": [[None, None, 201]]},
        {"stack": [[None, "", 0]]},
        {"stack": [[None, None]]},
        {"stack": [_ROOT], "extra": 1},
        {"stack": [_ROOT] + [["x", None, 0]] * 64},  # deeper than _MAX_INVENTORY_DEPTH
        ["stack"],
    ],
)
def test_inventory_rejects_malformed_or_legacy_cursors(connector, state):
    adapter, server = connector
    with pytest.raises(ValueError, match="inventory cursor"):
        run(adapter.list_files(page_token=sharepoint_onprem._token(state)))
    assert server.calls == []  # rejected before any request


def test_inventory_cursor_cannot_name_an_out_of_scope_parent(connector):
    adapter, server = connector
    forged = sharepoint_onprem._token({"stack": [_ROOT, ["not-an-id", None, 0]]})
    with pytest.raises(ValueError, match="Invalid SharePoint identifier"):
        run(adapter.list_files(page_token=forged))
    with pytest.raises(ValueError, match="inventory cursor"):
        run(adapter.list_files(page_token="not-a-token"))


# Review r4556905909: a malformed server entry must surface as this module's
# ValueError, never as an AttributeError/TypeError from an unchecked lookup.

FILES = f"GetFolderByServerRelativeUrl('{NESTED}')/Files"


def append_to(target, *entries):
    def mutate(endpoint, items):
        return [*items, *entries] if endpoint == target else items

    return mutate


def test_non_object_collection_entries_fail_as_value_errors(connector, caplog):
    adapter, server = connector
    library, nested = navigate(adapter)
    server.count = 0  # Put the injected file entry on the first page.
    for target, call in (
        (f"GetFolderByServerRelativeUrl('{LIBRARY}')/Folders", lambda: library["id"]),
        (FILES, lambda: nested["id"]),
    ):
        server.mutate = append_to(target, "not-an-object")
        with caplog.at_level("ERROR", logger="sharepoint_onprem"):
            with pytest.raises(ValueError, match="Invalid SharePoint REST page"):
                run(adapter.list_children(call()))
    assert any("non-object entry" in record.getMessage() for record in caplog.records)

    server.mutate = append_to("lists", ["not", "an", "object"])
    fresh = SharePointOnPremConnector(adapter.config)
    with pytest.raises(ValueError, match="Invalid SharePoint REST page"):
        run(fresh.authenticate())


def test_library_root_folder_must_be_an_object_when_present(connector):
    adapter, server = connector
    server.mutate = append_to("lists", {"Title": "Odd", "Hidden": False, "RootFolder": None})
    with pytest.raises(ValueError, match="Invalid SharePoint REST response"):
        run(adapter.authenticate())

    # An absent RootFolder is still skipped, and a non-string Title falls back.
    server.mutate = append_to(
        "lists",
        {"Title": "No root", "Hidden": False},
        {"Title": 7, "Hidden": False, "RootFolder": {"ServerRelativeUrl": SITE + "/Extra"}},
    )
    fresh = SharePointOnPremConnector(adapter.config)
    assert run(fresh.authenticate()) is True
    site = run(fresh.list_children())["nodes"][0]
    assert [node["name"] for node in run(fresh.list_children(site["id"]))["nodes"]] == [
        "Documents",
        "Extra",
    ]


def odd_file(**fields):
    return {"Name": "odd.txt", "ServerRelativeUrl": NESTED + "/odd.txt", **fields}


@pytest.mark.parametrize("length", [{}, [9], "abc", "9.5", -1, "-1", True])
def test_invalid_file_length_is_a_value_error(connector, length):
    adapter, server = connector
    _, nested = navigate(adapter)
    server.count = 0
    server.mutate = append_to(FILES, odd_file(Length=length))
    with pytest.raises(ValueError, match="Invalid SharePoint REST response"):
        run(adapter.list_children(nested["id"]))


def test_verbose_string_lengths_and_non_string_fields_are_normalised(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    server.count = 0
    server.mutate = append_to(
        FILES,
        odd_file(Length="12345", TimeLastModified="2024-03-01T00:00:00Z"),
        {"Name": 42, "ServerRelativeUrl": NESTED + "/named.txt", "TimeLastModified": 5},
        {"Name": "null.txt", "ServerRelativeUrl": NESTED + "/null.txt", "Length": None},
    )
    nodes = {node["name"]: node for node in run(adapter.list_children(nested["id"]))["nodes"]}
    assert nodes["odd.txt"]["size"] == 12345  # odata=verbose sends Edm.Int64 as a string
    assert nodes["odd.txt"]["modified_time"] == "2024-03-01T00:00:00Z"
    assert "modified_time" not in nodes["named.txt"]  # name fell back to the path basename
    assert "size" not in nodes["null.txt"]  # a null Length is still skipped


def test_malformed_library_listing_never_signals_deletion(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    server.status["GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')"] = 404
    server.mutate = append_to("lists", "not-an-object")
    assert run(adapter.is_definitively_missing(file_id)) is False


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"Length": {}}, "Invalid SharePoint REST response"),
        ({"TimeLastModified": 123}, "modification time"),
        ({"TimeCreated": ["2024"]}, "modification time"),
    ],
)
def test_malformed_file_metadata_is_a_value_error(connector, override, match):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    server.file_metadata = override
    with pytest.raises(ValueError, match=match):
        run(adapter.get_file_content(file_id))


def test_non_string_file_metadata_fields_fall_back(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    server.file_metadata = {"Name": None, "ETag": 5}
    document = run(adapter.get_file_content(file_id))
    assert document.filename.startswith("doc-0--sp-")
    assert document.metadata["content_etag"] is None


def test_missing_library_inventory_cannot_signal_file_deletion(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    server.status["lists"] = 404
    # Cold scope: a new instance has no cached library listing.
    with pytest.raises(ConnectionError, match="scope unavailable"):
        run(SharePointOnPremConnector(adapter.config).get_file_content(file_id))
    # Warm scope: the cached listing may be stale, so a file 404 is re-checked
    # against a fresh listing, whose failure must not read as a deletion.
    server.status["GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')"] = 404
    with pytest.raises(ConnectionError, match="scope unavailable"):
        run(adapter.get_file_content(file_id))


def test_missing_remote_modified_time_uses_stable_fallback(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    server.file_modified = None
    first = run(adapter.get_file_content(file_id))
    second = run(adapter.get_file_content(file_id))
    assert first.modified_time == second.modified_time
    assert first.modified_time.isoformat() == "1970-01-01T00:00:00+00:00"


def test_same_basename_in_distinct_folders_keeps_picker_names_and_indexes_distinct(connector):
    adapter, server = connector
    server.duplicate_folder = True
    site = run(adapter.list_children())["nodes"][0]
    library = run(adapter.list_children(site["id"]))["nodes"][0]
    folders = run(adapter.list_children(library["id"]))["nodes"]
    other = next(folder for folder in folders if folder["name"] == "other")
    nested = run(
        adapter.list_children(next(folder for folder in folders if folder["name"] == "team")["id"])
    )["nodes"][0]
    first = run(adapter.list_children(nested["id"], page_size=1))["nodes"][0]
    second = run(adapter.list_children(other["id"]))["nodes"][0]
    assert first["name"] == second["name"] == "doc-0.txt"
    assert first["id"] != second["id"]
    documents = [run(adapter.get_file_content(node["id"])) for node in (first, second)]
    assert documents[0].id != documents[1].id
    assert documents[0].filename != documents[1].filename
    assert all(
        doc.filename.endswith(".txt") and doc.filename.startswith("doc-0") for doc in documents
    )


def test_declares_confirmed_deletion_so_host_consults_is_definitively_missing():
    # Without the flag the host treats absence from the listing as deletion.
    assert SharePointOnPremConnector.REQUIRES_CONFIRMED_DELETION is True


def test_definitive_file_missing_only_with_visible_site_and_library(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], page_size=1))["nodes"][0]["id"]
    assert run(adapter.is_definitively_missing(file_id)) is False
    server.count = 0
    assert run(adapter.is_definitively_missing(file_id)) is True
    server.count = 537
    server.status["lists"] = 404
    assert run(adapter.is_definitively_missing(file_id)) is False
    server.status.clear()
    server.library_visible = False
    assert run(adapter.is_definitively_missing(file_id)) is False
    server.library_visible = True
    reduced_scope = SharePointOnPremConnector({**adapter.config, "site_paths": "sites/beta"})
    assert run(reduced_scope.is_definitively_missing(file_id)) is False


# Review 1g: reuse sessions and library listings without trusting them for
# anything that could delete indexed content.


class _Clock:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(sharepoint_onprem.time, "monotonic", lambda: self.now)


def _first_file_id(adapter):
    _, nested = navigate(adapter)
    return run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]


def test_library_listing_is_reused_for_downloads_until_it_expires(connector, monkeypatch):
    adapter, server = connector
    clock = _Clock(monkeypatch)
    file_id = _first_file_id(adapter)
    before = server.lists_calls()
    for _ in range(3):
        run(adapter.get_file_content(file_id))
    assert server.lists_calls() == before
    clock.now += sharepoint_onprem._LIBRARY_CACHE_SECONDS + 1
    run(adapter.get_file_content(file_id))
    assert server.lists_calls() == before + 1


def test_not_found_under_a_cached_scope_is_rechecked_before_signalling_deletion(connector):
    adapter, server = connector
    file_id = _first_file_id(adapter)
    server.status["GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')"] = 404
    before = server.lists_calls()
    with pytest.raises(FileNotFoundError):
        run(adapter.get_file_content(file_id))
    assert server.lists_calls() == before + 1  # exactly one fresh scope check
    server.library_visible = False
    with pytest.raises(ValueError, match="configured SharePoint libraries"):
        run(adapter.get_file_content(file_id))


def test_library_missing_from_cached_listing_is_refetched_not_rejected(connector):
    adapter, server = connector
    file_id = _first_file_id(adapter)
    server.library_visible = False
    with pytest.raises(ValueError, match="configured SharePoint libraries"):
        run(SharePointOnPremConnector(adapter.config).get_file_content(file_id))
    fresh = SharePointOnPremConnector(adapter.config)
    with pytest.raises(ValueError):
        run(fresh.get_file_content(file_id))  # caches the listing without the library
    server.library_visible = True
    assert run(fresh.get_file_content(file_id)).content == b"document 0"


def test_deletion_check_never_uses_the_cached_scope(connector):
    adapter, server = connector
    file_id = _first_file_id(adapter)
    before = server.lists_calls()
    assert run(adapter.is_definitively_missing(file_id)) is False
    assert server.lists_calls() == before + 1


def test_one_ntlm_session_serves_sequential_calls_and_a_failed_one_is_discarded(connector):
    adapter, server = connector
    file_id = _first_file_id(adapter)
    run(adapter.get_file_content(file_id))
    run(adapter.get_file_content(file_id))
    assert len(server.sessions) == 1
    server.status["GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')/$value"] = "timeout"
    with pytest.raises(TimeoutError):
        run(adapter.get_file_content(file_id))
    server.status.clear()
    run(adapter.get_file_content(file_id))
    assert len(server.sessions) == 2


def test_session_pool_lends_distinct_sessions_caps_idle_and_expires(connector, monkeypatch):
    adapter, server = connector
    clock = _Clock(monkeypatch)
    adapter._settings()
    with ExitStack() as stack:
        borrowed = [
            stack.enter_context(adapter._borrow_session())
            for _ in range(sharepoint_onprem._MAX_IDLE_SESSIONS + 2)
        ]
        assert len({id(session) for session in borrowed}) == len(borrowed)
    assert len(adapter._idle_sessions) == sharepoint_onprem._MAX_IDLE_SESSIONS
    with adapter._borrow_session() as reused:
        assert any(reused is session for session in borrowed)
    clock.now += sharepoint_onprem._SESSION_IDLE_SECONDS + 1
    with adapter._borrow_session() as replacement:
        assert all(replacement is not session for session in borrowed)
    assert len(adapter._idle_sessions) == 1


def test_successful_authentication_is_cached_but_a_failure_is_not(connector, monkeypatch):
    adapter, server = connector
    clock = _Clock(monkeypatch)
    assert run(adapter.authenticate()) is True
    probed = len(server.calls)
    assert run(adapter.authenticate()) is True
    assert len(server.calls) == probed  # status checks no longer fan out to the farm
    clock.now += sharepoint_onprem._AUTH_CACHE_SECONDS + 1
    assert run(adapter.authenticate()) is True
    assert len(server.calls) > probed

    failing = SharePointOnPremConnector(adapter.config)
    server.blocked_site = "/sites/beta"
    assert run(failing.authenticate()) is False
    server.blocked_site = None
    attempts = len(server.calls)
    assert run(failing.authenticate()) is True
    assert len(server.calls) > attempts


# Review pullrequestreview-5834310406-3: identical paths on two approved servers
# must never share an ID, or one server's 404 could delete the other's chunks.

FOREIGN_ORIGIN = "https://other.example.test"
SECOND_ORIGIN = "https://second.example.test"


def _with_origin(identifier, origin):
    decoded = sharepoint_onprem._untoken(identifier)
    decoded[1] = origin
    return sharepoint_onprem._token(decoded)


def test_ids_are_bound_to_the_approved_origin(connector):
    adapter, server = connector
    library, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    for identifier in (library["id"], nested["id"], file_id):
        assert sharepoint_onprem._untoken(identifier)[1] == ORIGIN
    before = len(server.calls)
    foreign_file = _with_origin(file_id, FOREIGN_ORIGIN)
    with pytest.raises(ValueError, match="configured SharePoint server"):
        run(adapter.get_file_content(foreign_file))
    assert run(adapter.is_definitively_missing(foreign_file)) is False
    with pytest.raises(ValueError, match="configured SharePoint server"):
        run(adapter.list_children(_with_origin(nested["id"], FOREIGN_ORIGIN)))
    # Layouts minted before the origin was added: rejected, never a deletion.
    legacy_file = sharepoint_onprem._token(["f", SITE, LIBRARY, NESTED + "/doc-0.txt"])
    with pytest.raises(ValueError, match="configured SharePoint server"):
        run(adapter.get_file_content(legacy_file))
    assert run(adapter.is_definitively_missing(legacy_file)) is False
    with pytest.raises(ValueError, match="Invalid SharePoint identifier"):
        run(adapter.list_children(sharepoint_onprem._token(["s", SITE])))
    assert len(server.calls) == before  # rejected before any request


def test_root_url_switch_cannot_reuse_another_servers_ids(connector, monkeypatch):
    adapter, server = connector
    file_id = _first_file_id(adapter)
    monkeypatch.setenv("OPENRAG_SHAREPOINT_ALLOWED_ORIGINS", f"{ORIGIN},{SECOND_ORIGIN}")
    switched = SharePointOnPremConnector({**adapter.config, "root_url": SECOND_ORIGIN})
    before = len(server.calls)
    # The fake server asserts ORIGIN on every request, so a leak fails loudly.
    with pytest.raises(ValueError, match="configured SharePoint server"):
        run(switched.get_file_content(file_id))
    assert run(switched.is_definitively_missing(file_id)) is False
    assert len(server.calls) == before
    first_sites = run(adapter.list_children())["nodes"]
    second_sites = run(switched.list_children())["nodes"]
    for first, second in zip(first_sites, second_sites, strict=True):
        assert first["name"] == second["name"]
        assert first["id"] != second["id"]
        assert switched.filename_for_index(first["id"], "doc.txt") != switched.filename_for_index(
            second["id"], "doc.txt"
        )


# Review r4556905926: whether SharePoint Server sends __next for SP.Folder
# Folders/Files collections is unverified. A server that honours $top without a
# continuation must fail the listing, not silently truncate the folder.


def test_full_page_without_continuation_fails_instead_of_truncating(connector, caplog):
    adapter, server = connector
    _, nested = navigate(adapter)
    server.paging = "none"
    with caplog.at_level("ERROR", logger="sharepoint_onprem"):
        with pytest.raises(ValueError, match="did not provide a continuation"):
            full_inventory(adapter, 1000)
        with pytest.raises(ValueError, match="did not provide a continuation"):
            run(adapter.list_children(nested["id"]))
    assert any(
        "Failed to list SharePoint Files" in record.getMessage()
        and "without a continuation link" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("count", [0, 5, 199, 200])
def test_collection_ending_on_a_page_boundary_is_not_a_false_failure(connector, count):
    adapter, server = connector
    server.paging = "none"
    server.count = count
    names = {entry["name"] for entry in full_inventory(adapter, 1000)}
    assert names == {f"doc-{n}.txt" for n in range(count)}


def test_picker_page_boundary_without_continuation(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    server.paging = "none"
    server.count = 100  # Exactly the default picker page size.
    page = run(adapter.list_children(nested["id"]))
    assert len(page["nodes"]) == 100 and page["next_cursor"] is None
    server.count = 101
    with pytest.raises(ValueError, match="did not provide a continuation"):
        run(adapter.list_children(nested["id"]))


def test_server_ignoring_top_fails_loudly(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    server.paging = "all"
    with pytest.raises(ValueError, match="exceeds requested size"):
        run(adapter.list_children(nested["id"]))


def test_deletion_check_unaffected_without_continuations(connector):
    adapter, server = connector
    _, nested = navigate(adapter)
    file_id = run(adapter.list_children(nested["id"], None, 1))["nodes"][0]["id"]
    server.paging = "none"
    assert run(adapter.is_definitively_missing(file_id)) is False
    server.status["GetFileByServerRelativeUrl('" + NESTED + "/doc-0.txt')"] = 404
    assert run(adapter.is_definitively_missing(file_id)) is True
