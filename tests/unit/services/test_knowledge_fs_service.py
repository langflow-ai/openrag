"""find, grep and read over indexed text.

``FakeOpenSearch`` evaluates the handful of query clauses the service sends, so
these tests check which files and lines come back rather than the query JSON.
"""

import re
from typing import Any

import pytest

from services import knowledge_fs_service as fs
from services.knowledge_fs_service import KnowledgeFsError, KnowledgeFsService

SCOPE = "a" * 24
OTHER_SCOPE = "b" * 24


def chunk(filename: str, document_id: str, position: str, text: str, **fields: Any) -> dict:
    scope = fields.pop("scope", SCOPE)
    chunk_id = f"{scope}_{document_id}_{position}" if scope else f"{document_id}_{position}"
    return {
        "_id": fields.pop("_id", chunk_id),
        "_source": {
            "filename": filename,
            "document_id": document_id,
            "text": text,
            "page": 1,
            "indexed_time": "2026-01-01T00:00:00Z",
            **fields,
        },
    }


class FakeOpenSearch:
    def __init__(self, chunks: list[dict]):
        self.chunks = chunks
        self.bodies: list[dict] = []

    def _matches(self, clause: dict, source: dict) -> bool:
        kind, body = next(iter(clause.items()))
        if kind == "bool":
            return (
                all(self._matches(c, source) for c in body.get("filter", []))
                and not any(self._matches(c, source) for c in body.get("must_not", []))
                and (
                    not body.get("should") or any(self._matches(c, source) for c in body["should"])
                )
            )
        name, spec = next(iter(body.items()))
        value = spec["value"] if isinstance(spec, dict) else spec
        if name == "text":
            words = re.findall(r"[a-z0-9]+(?:['._][a-z0-9]+)*", source["text"].lower())
            # The standard analyzer cuts tokens longer than 255 characters.
            tokens = [word[i : i + 255] for word in words for i in range(0, len(word), 255)]
            test = {
                "term": lambda t: t == value,
                "prefix": lambda t: t.startswith(value),
                "wildcard": lambda t: value.strip("*") in t,
                "regexp": lambda t: re.fullmatch(value, t) is not None,
            }[kind]
            return any(test(token) for token in tokens)
        actual = source.get(name)
        if kind == "regexp":
            return re.fullmatch(value, actual or "", re.IGNORECASE) is not None
        if kind == "terms":
            return actual in value
        assert kind == "term", kind
        return actual == value

    async def search(self, *, index: str, body: dict, params: dict) -> dict:
        assert params == {"allow_partial_search_results": "false"}
        self.bodies.append(body)
        hits = [c for c in self.chunks if self._matches(body["query"], c["_source"])]
        if "aggs" not in body:
            return {"hits": {"hits": hits[: body["size"]]}}
        composite = body["aggs"]["files"]["composite"]
        keys = sorted({(h["_source"]["filename"], h["_source"]["document_id"]) for h in hits})
        if "after" in composite:
            after = composite["after"]
            keys = [k for k in keys if k > (after["filename"], after["document_id"])]
        buckets = []
        for key in keys[: composite["size"]]:
            source = next(
                h["_source"]
                for h in hits
                if (h["_source"]["filename"], h["_source"]["document_id"]) == key
            )
            buckets.append(
                {
                    "key": {"filename": key[0], "document_id": key[1]},
                    "file": {"hits": {"hits": [{"_source": source}]}},
                }
            )
        return {"aggregations": {"files": {"buckets": buckets}}}


class SessionManager:
    def __init__(self, client: FakeOpenSearch):
        self.client = client
        self.calls: list[tuple] = []

    def get_user_opensearch_client(self, user_id, jwt_token):
        self.calls.append((user_id, jwt_token))
        return self.client


def make(chunks: list[dict]) -> KnowledgeFsService:
    return KnowledgeFsService(SessionManager(FakeOpenSearch(chunks)))


USER: dict[str, Any] = {"user_id": "u1", "jwt_token": "jwt"}


# --- find -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("glob", "expected"),
    [
        ("*retention*", ["hr/old/retention.md", "regulations/Records-Retention.md"]),
        ("regulations/*", ["regulations/Records-Retention.md"]),
        ("regulations/", ["regulations/Records-Retention.md", "regulations/eu/gdpr.pdf"]),
        ("regulations/**/*.pdf", ["regulations/eu/gdpr.pdf"]),
        ("**/*retention*", ["hr/old/retention.md", "regulations/Records-Retention.md"]),
        ("/regulations/eu/????.pdf", ["regulations/eu/gdpr.pdf"]),
        ("a+b (v1.0).txt", ["a+b (v1.0).txt"]),
        ("a+b (v1?0).txt", ["a+b (v1.0).txt"]),
        ("a+b (v1x0).txt", []),
    ],
)
@pytest.mark.asyncio
async def test_find_globs(glob, expected):
    names = [
        "regulations/Records-Retention.md",
        "regulations/eu/gdpr.pdf",
        "hr/old/retention.md",
        "a+b (v1.0).txt",
    ]
    service = make([chunk(name, f"d{i}", "0", "x") for i, name in enumerate(names)])
    result = await service.find(**USER, pattern=glob)
    assert [f["filename"] for f in result["files"]] == expected
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_find_pages_with_cursor_and_uses_the_callers_client():
    service = make([chunk(f"f{i}.txt", f"d{i}", "0", "x") for i in range(5)])
    seen, cursor = [], None
    for _ in range(3):
        page = await service.find(**USER, pattern="*.txt", limit=2, cursor=cursor)
        seen += [f["filename"] for f in page["files"]]
        cursor = page["next_cursor"]
    assert seen == [f"f{i}.txt" for i in range(5)]
    assert cursor is None
    assert set(service.session_manager.calls) == {("u1", "jwt")}


@pytest.mark.asyncio
async def test_find_applies_filters_and_hides_website_manifests():
    service = make(
        [
            chunk("a.txt", "d1", "0", "x", mimetype="text/plain"),
            chunk("b.pdf", "d2", "0", "x", mimetype="application/pdf"),
            chunk("site", "d3", "0", "", record_kind="web_source"),
        ]
    )
    assert len((await service.find(**USER, pattern="*"))["files"]) == 2
    result = await service.find(**USER, pattern="*", filters={"document_types": ["text/plain"]})
    assert [f["filename"] for f in result["files"]] == ["a.txt"]


@pytest.mark.parametrize("glob", ["  ", "/", "*a" * 11, "a" * 257])
@pytest.mark.asyncio
async def test_find_rejects_unusable_globs(glob):
    with pytest.raises(KnowledgeFsError):
        await make([]).find(**USER, pattern=glob)


# --- rebuilding text --------------------------------------------------------


def test_chunks_are_ordered_numerically_and_across_langflow_batches():
    native = [chunk("f", "d_1", str(i), f"n{i}") for i in (10, 2, 0)]
    assert fs.build_indexed_text(native, "d_1").lines == ["n0", "n2", "n10"]
    batches = [chunk("f", "d_1", p, p) for p in ("1_0", "0_1", "0_0", "10_0", "2_0")]
    assert fs.build_indexed_text(batches, "d_1").lines == ["0_0", "0_1", "1_0", "2_0", "10_0"]


def test_overlap_from_character_windows_is_removed():
    from utils.document_processing import resplit_chunks_character_windows

    original = "\n".join(f"Clause {i}: records are retained for {i} years." for i in range(60))
    windows = resplit_chunks_character_windows([{"text": original, "page": 1}], 200, 40)
    hits = [
        chunk("f", "d", str(i), w["text"], chunk_size=200, chunk_overlap=40)
        for i, w in enumerate(windows)
    ]
    assert len(hits) > 10
    assert "\n".join(fs.build_indexed_text(hits, "d").lines) == original


@pytest.mark.parametrize("size", range(20, 32))
def test_crlf_split_between_windows_is_one_line_break(size):
    from utils.document_processing import resplit_chunks_character_windows

    original = "\r\n".join(f"Clause {i}" for i in range(30))
    windows = resplit_chunks_character_windows([{"text": original, "page": 1}], size, 5)
    hits = [
        chunk("f", "d", str(i), w["text"], chunk_size=size, chunk_overlap=5)
        for i, w in enumerate(windows)
    ]
    assert fs.build_indexed_text(hits, "d").lines == original.split("\r\n")


def test_overlap_from_the_langflow_splitter_is_removed():
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    original = "\n".join(f"Clause {i}: records are retained for {i} years." for i in range(60))
    splitter = RecursiveCharacterTextSplitter(chunk_size=200, chunk_overlap=60, separators=["\n"])
    parts = splitter.split_text(original)
    hits = [
        chunk("f", "d", f"{i // 4}_{i % 4}", part, chunk_size=200, chunk_overlap=60)
        for i, part in enumerate(parts)
    ]
    assert sum(map(len, parts)) > len(original)
    assert "\n".join(fs.build_indexed_text(hits, "d").lines) == original


def test_same_text_in_a_page_and_its_table_is_kept_twice():
    notice = "Records must be kept for seven years."
    hits = [chunk("f", "d", str(i), notice, chunk_size=1000, chunk_overlap=200) for i in range(2)]
    assert fs.build_indexed_text(hits, "d").lines == [notice, notice]


def test_repeated_text_is_kept_when_it_is_not_overlap():
    line = "The same sentence appears twice."
    without_overlap = [chunk("f", "d", str(i), line) for i in range(2)]
    assert fs.build_indexed_text(without_overlap, "d").lines == [line, line]
    across_pages = [chunk("f", "d", str(i), line, page=i + 1, chunk_overlap=99) for i in range(2)]
    text = fs.build_indexed_text(across_pages, "d")
    assert (text.lines, text.pages) == ([line, line], [1, 2])


def test_only_the_newest_visible_copy_is_used():
    hits = [
        chunk("f", "d", "0", "old"),
        chunk("f", "d", "0", "new", scope=OTHER_SCOPE, indexed_time="2026-06-01T00:00:00Z"),
    ]
    assert fs.build_indexed_text(hits, "d").lines == ["new"]


def test_unknown_chunk_ids_are_reported_as_unverified_order():
    text = fs.build_indexed_text([chunk("f", "d", "0", "x", _id="random-id")], "d")
    assert text.lines == ["x"]
    assert text.ordered is False


# --- grep -------------------------------------------------------------------


def policy_service() -> KnowledgeFsService:
    return make(
        [
            chunk("hr/records.md", "d1", "0", "Intro\nThe Retention Period may be extended.\nEnd"),
            chunk("hr/records.md", "d1", "1", "Another retention period applies.", page=2),
            chunk("regs/law.md", "d2", "0", "Employee data: retention period is 7 years."),
            chunk("regs/other.md", "d3", "0", "Nothing relevant here."),
        ]
    )


@pytest.mark.asyncio
async def test_grep_reports_line_column_and_page_that_read_agrees_with():
    service = policy_service()
    result = await service.grep(**USER, pattern="retention period")
    found = [(m["filename"], m["line"], m["column"], m["page"]) for m in result["matches"]]
    assert found == [("hr/records.md", 4, 9, 2), ("regs/law.md", 1, 16, 1)]
    assert result["next_cursor"] is None
    assert result["content_source"] == "indexed_text"
    read = await service.read(**USER, filename="hr/records.md", start_line=4, end_line=4)
    assert read["content"] == result["matches"][0]["text"]


@pytest.mark.asyncio
async def test_grep_ignore_case_path_context_and_regex():
    service = policy_service()
    result = await service.grep(
        **USER, pattern="RETENTION PERIOD", ignore_case=True, path="hr/", context=1
    )
    assert [m["line"] for m in result["matches"]] == [2, 4]
    assert result["matches"][0]["before"] == ["Intro"]
    assert result["matches"][0]["after"] == ["End"]
    result = await service.grep(**USER, pattern=r"\d+ years?", is_regex=True)
    assert [m["filename"] for m in result["matches"]] == ["regs/law.md"]
    # Without regex the same characters are literal text.
    assert (await service.grep(**USER, pattern=r"\d+ years?"))["matches"] == []


@pytest.mark.parametrize("max_matches", [1, 2, 3, 7])
@pytest.mark.parametrize("max_files", [1, 2, 50])
@pytest.mark.asyncio
async def test_grep_cursor_returns_every_match_exactly_once(max_matches, max_files):
    service = make(
        [
            chunk(f"f{f}.txt", f"d{f}", "0", "\n".join(["hit", "miss"] * f), page=1)
            for f in range(1, 8)
        ]
    )
    seen, cursor = [], None
    for _ in range(100):
        page = await service.grep(
            **USER, pattern="hit", max_matches=max_matches, max_files=max_files, cursor=cursor
        )
        assert len(page["matches"]) <= max_matches
        seen += [(m["filename"], m["line"]) for m in page["matches"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [(f"f{f}.txt", 2 * i + 1) for f in range(1, 8) for i in range(f)]


@pytest.mark.asyncio
async def test_grep_output_budget_stops_with_a_cursor(monkeypatch):
    monkeypatch.setattr(fs, "MAX_GREP_OUTPUT_CHARS", 12)
    service = make([chunk("f.txt", "d", "0", "hit aaaa\nhit bbbb\nhit cccc")])
    first = await service.grep(**USER, pattern="hit")
    assert [m["line"] for m in first["matches"]] == [1]
    second = await service.grep(**USER, pattern="hit", cursor=first["next_cursor"])
    assert [m["line"] for m in second["matches"]] == [2]


@pytest.mark.asyncio
async def test_grep_time_budget_stops_with_a_cursor(monkeypatch):
    monkeypatch.setattr(fs, "GREP_TIME_BUDGET_SECONDS", 0)
    service = make([chunk(f"f{i}.txt", f"d{i}", "0", "hit") for i in range(8)])
    first = await service.grep(**USER, pattern="hit")
    assert len(first["matches"]) == fs.GREP_BATCH_FILES
    rest = await service.grep(**USER, pattern="hit", cursor=first["next_cursor"])
    assert len(rest["matches"]) == 3
    assert rest["next_cursor"] is None


@pytest.mark.asyncio
async def test_grep_reports_files_that_are_too_large(monkeypatch):
    monkeypatch.setattr(fs, "MAX_FILE_CHUNKS", 1)
    service = make(
        [
            chunk("big.txt", "d1", "0", "hit"),
            chunk("big.txt", "d1", "1", "hit"),
            chunk("ok.txt", "d2", "0", "hit"),
        ]
    )
    result = await service.grep(**USER, pattern="hit")
    assert [m["filename"] for m in result["matches"]] == ["ok.txt"]
    assert result["skipped_files"] == [
        {"filename": "big.txt", "document_id": "d1", "reason": "too_large"}
    ]
    with pytest.raises(KnowledgeFsError) as error:
        await service.read(**USER, filename="big.txt")
    assert error.value.status_code == 413


@pytest.mark.asyncio
async def test_grep_stops_a_catastrophic_regex(monkeypatch):
    monkeypatch.setattr(fs, "REGEX_TIMEOUT_SECONDS", 0.05)
    service = make([chunk("f.txt", "d", "0", "a" * 5000 + "!")])
    with pytest.raises(KnowledgeFsError, match="too long to match"):
        await service.grep(**USER, pattern=r"(a|a)*(a|aa)+$", is_regex=True)


@pytest.mark.parametrize(
    "pattern",
    [
        "(?:ab){1000000}",
        "a{1000000,}",
        "(?:(?:(?:ab){100}){100}){100}",
        "(?x)(?:ab){ 1000000 }",
        "(?x)(?:ab){1 000 000}",
        "(?x:(?:ab){1\t000\u00a0000,})",
        "(?#[)a{1000000}",
    ],
)
@pytest.mark.asyncio
async def test_grep_rejects_regexes_that_expand_too_far(pattern, monkeypatch):
    monkeypatch.setattr(fs.regex, "compile", lambda *_: pytest.fail("compiled"))
    with pytest.raises(KnowledgeFsError, match="repeats too much"):
        await make([]).grep(**USER, pattern=pattern, is_regex=True)


@pytest.mark.parametrize("repeat", ["{0,1000000}", "{,1000000}", "{ 2 , 1 000 000 }"])
def test_upper_repeat_bounds_do_not_count_towards_regex_size(repeat):
    assert fs._regex_size(f"(?x)a{repeat}") < 100


@pytest.mark.asyncio
async def test_ordinary_repeats_and_literal_braces_are_accepted():
    uuid = "123e4567-e89b-12d3-a456-426614174000"
    service = make([chunk("f.txt", "d", "0", uuid + " x{1000000}")])
    pattern = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    assert len((await service.grep(**USER, pattern=pattern, is_regex=True))["matches"]) == 1
    assert len((await service.grep(**USER, pattern="x{1000000}"))["matches"]) == 1


@pytest.mark.parametrize(
    "options",
    [
        {"pattern": ""},
        {"pattern": "a\nb"},
        {"pattern": "x" * 513},
        {"pattern": "(", "is_regex": True},
        {"pattern": "a", "cursor": "not a cursor"},
        {"pattern": "a", "cursor": "e30="},
        {"pattern": "a", "path": "/"},
    ],
)
@pytest.mark.asyncio
async def test_grep_rejects_bad_requests(options):
    with pytest.raises(KnowledgeFsError) as error:
        await make([]).grep(**USER, **options)
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_grep_time_limit_covers_all_lines_of_a_file(monkeypatch):
    monkeypatch.setattr(fs, "REGEX_TIMEOUT_SECONDS", 0)
    service = make([chunk("f.txt", "d", "0", "miss\n" * 10)])
    with pytest.raises(KnowledgeFsError, match="too long to match"):
        await service.grep(**USER, pattern="hit", is_regex=True)


@pytest.mark.asyncio
async def test_grep_clips_long_lines_around_the_match():
    service = make([chunk("f.txt", "d", "0", "x" * 3000 + " needle " + "y" * 3000)])
    match = (await service.grep(**USER, pattern="needle"))["matches"][0]
    assert "needle" in match["text"]
    assert len(match["text"]) <= fs.MAX_LINE_CHARS + 2


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("for seven years", {"term": {"text": {"value": "seven"}}}),
        ("Retention Period", {"prefix": {"text": {"value": "period"}}}),
        ("§ 12", None),
        ("日本語", None),
        ("naïve", None),
    ],
)
def test_literal_prefilter(literal, expected):
    assert fs.literal_prefilter(literal) == expected


@pytest.mark.parametrize("literal", ["ention per", "don't", "3.14", "v1.2 rel", "foo_bar", "a, b"])
@pytest.mark.asyncio
async def test_prefilter_never_hides_a_match(literal):
    service = make(
        [chunk("f.txt", "d", "0", "retention period don't 3.14 v1.2 release foo_bar a, b")]
    )
    assert len((await service.grep(**USER, pattern=literal))["matches"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("padding", [249, 254, 255, 600])
@pytest.mark.parametrize("literal", ["needle", "needle here"])
async def test_prefilter_allows_for_tokens_the_analyzer_splits(padding, literal):
    service = make(
        [
            chunk("f.txt", "d", "0", "a" * padding + "needle here"),
            chunk("other.txt", "d2", "0", "unrelated"),
        ]
    )
    by_literal = await service.grep(**USER, pattern=literal)
    by_regex = await service.grep(**USER, pattern=literal, is_regex=True)
    assert len(by_literal["matches"]) == 1
    assert by_literal["files_scanned"] == 1  # unrelated files are still ruled out
    assert by_literal["matches"] == by_regex["matches"]


# --- read -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_range_and_continuation(monkeypatch):
    monkeypatch.setattr(fs, "MAX_READ_LINES", 3)
    service = make([chunk("f.txt", "d", "0", "\n".join(f"line {i}" for i in range(1, 8)))])
    first = await service.read(**USER, filename="f.txt", start_line=2)
    assert first["content"] == "line 2\nline 3\nline 4"
    assert (first["end_line"], first["next_start_line"], first["total_lines"]) == (4, 5, 7)
    rest = await service.read(**USER, filename="f.txt", start_line=5)
    assert (rest["end_line"], rest["next_start_line"]) == (7, None)
    exact = await service.read(**USER, document_id="d", start_line=2, end_line=3)
    assert exact["next_start_line"] is None
    with pytest.raises(KnowledgeFsError, match="past the end"):
        await service.read(**USER, filename="f.txt", start_line=8)


@pytest.mark.asyncio
async def test_read_output_limit_always_makes_progress(monkeypatch):
    monkeypatch.setattr(fs, "MAX_READ_OUTPUT_CHARS", 10)
    service = make([chunk("f.txt", "d", "0", "x" * 25 + "\nshort\nlast one")])
    first = await service.read(**USER, filename="f.txt")
    assert (first["content"], first["line_truncated"]) == ("x" * 10, True)
    second = await service.read(**USER, filename="f.txt", start_line=first["next_start_line"])
    assert (second["content"], second["line_truncated"]) == ("short", False)


@pytest.mark.asyncio
async def test_read_missing_and_ambiguous_files():
    service = make([chunk("same.txt", d, "0", d) for d in ("d1", "d2")])
    with pytest.raises(KnowledgeFsError) as missing:
        await service.read(**USER, filename="nope.txt")
    assert missing.value.status_code == 404
    with pytest.raises(KnowledgeFsError) as ambiguous:
        await service.read(**USER, filename="same.txt")
    assert ambiguous.value.status_code == 409
    assert [c["document_id"] for c in ambiguous.value.details["candidates"]] == ["d1", "d2"]
    result = await service.read(**USER, filename="same.txt", document_id="d2")
    assert result["content"] == "d2"


@pytest.mark.asyncio
async def test_missing_index_is_an_empty_knowledge_base():
    from opensearchpy.exceptions import NotFoundError

    class NoIndex:
        async def search(self, **_):
            raise NotFoundError(404, "index_not_found_exception", {})

    service = KnowledgeFsService(SessionManager(NoIndex()))
    assert (await service.find(**USER, pattern="*"))["files"] == []
    assert (await service.grep(**USER, pattern="x"))["matches"] == []
