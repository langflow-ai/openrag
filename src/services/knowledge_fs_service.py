"""Read-only find, grep and read over indexed knowledge.

These operations look like filesystem commands but never touch a filesystem or
a shell: each one is a bounded OpenSearch query made with the caller's own
client, so document-level access rules apply exactly as they do to search.

OpenRAG does not keep uploaded originals, so ``grep`` and ``read`` work on the
*indexed text*: a file's chunks put back in order, with the configured chunk
overlap removed. Line numbers are stable for an indexed file and agree between
``grep`` and ``read``, but they are lines of the extracted text, not of the
original PDF or DOCX. ``IndexedText`` is the only thing that knows this, so raw
file storage could replace ``_load_text`` without changing the API.
"""

import asyncio
import base64
import binascii
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

import regex

from config.settings import get_index_name
from services.file_service_v2 import _is_index_not_found
from services.search_service import _add_result_mode_filter, _build_search_filter_clauses
from utils.logging_config import get_logger

logger = get_logger(__name__)

CONTENT_SOURCE = "indexed_text"

MAX_GLOB_LENGTH = 256
MAX_GLOB_WILDCARDS = 10
MAX_PATTERN_LENGTH = 512
# Pattern length times its repeat counts, which the regex compiler expands.
MAX_REGEX_SIZE = 500_000
MAX_FIND_RESULTS = 200
MAX_GREP_FILES = 200
MAX_GREP_MATCHES = 500
MAX_CONTEXT_LINES = 10
MAX_READ_LINES = 1000

# A file above either limit is reported as skipped (grep) or rejected (read).
MAX_FILE_CHUNKS = 5000
MAX_FILE_CHARS = 10_000_000
MAX_GREP_OUTPUT_CHARS = 200_000
MAX_READ_OUTPUT_CHARS = 100_000
MAX_LINE_CHARS = 500

GREP_BATCH_FILES = 5
GREP_TIME_BUDGET_SECONDS = 20.0
QUERY_TIMEOUT_SECONDS = 15.0
REGEX_TIMEOUT_SECONDS = 2.0

# Shorter coincidental matches between neighbouring chunks are kept as text.
MIN_OVERLAP_CHARS = 10

_FILE_SOURCE_FIELDS = [
    "mimetype",
    "file_size",
    "source_url",
    "owner",
    "connector_type",
    "indexed_time",
]
_LUCENE_SPECIAL = set('.?+*|{}[]()"\\#@&<>~^$-')
_CHUNK_SCOPE_RE = re.compile(r"^([0-9a-f]{24})_")
# The standard analyzer cuts tokens at 255 UTF-16 units, possibly in the middle of
# the searched word. That is at least 127 characters, so files with a token this
# long are always scanned.
_SPLIT_TOKEN_REGEX = ".{127,}"
_REPEAT_COUNT_RE = re.compile(r"\{(\d+)")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9]{3,200}")


class KnowledgeFsError(Exception):
    """A request that cannot be served, with the HTTP status that describes it."""

    def __init__(self, message: str, status_code: int = 400, **details: Any):
        super().__init__(message)
        self.status_code = status_code
        self.details = details


class FileTooLargeError(KnowledgeFsError):
    def __init__(self) -> None:
        super().__init__("File is too large to read line by line", status_code=413)


def glob_to_lucene_regex(pattern: str) -> str:
    """Translate a filename glob to an anchored Lucene regular expression.

    ``*`` and ``?`` stay inside one path segment and ``**`` crosses segments. A
    pattern without ``/`` matches the last segment at any depth, like
    ``find -name``. A trailing ``/`` means everything below that folder.
    """
    glob = pattern.strip().removeprefix("./").lstrip("/")
    if not glob:
        raise KnowledgeFsError("Path pattern is empty")
    if len(glob) > MAX_GLOB_LENGTH:
        raise KnowledgeFsError(f"Path pattern is longer than {MAX_GLOB_LENGTH} characters")
    if glob.endswith("/"):
        glob += "**"

    out = [] if "/" in glob else ["(.*/)?"]
    wildcards = 0
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            token, step = "(.*/)?", 3
        elif glob.startswith("**", i):
            token, step = ".*", 2
        elif glob[i] == "*":
            token, step = "[^/]*", 1
        elif glob[i] == "?":
            token, step = "[^/]", 1
        else:
            char = glob[i]
            out.append(f"\\{char}" if char in _LUCENE_SPECIAL else char)
            i += 1
            continue
        out.append(token)
        wildcards += 1
        i += step
    if wildcards > MAX_GLOB_WILDCARDS:
        raise KnowledgeFsError(f"Path pattern has more than {MAX_GLOB_WILDCARDS} wildcards")
    return "".join(out)


def _glob_clause(pattern: str) -> dict[str, Any]:
    return {
        "regexp": {"filename": {"value": glob_to_lucene_regex(pattern), "case_insensitive": True}}
    }


def _regex_size(pattern: str) -> int:
    """Upper bound on what compiling *pattern* expands to.

    Multiplies every repeat count as if all were nested. Working out the real
    nesting would need a full parser, and a mistake there would lift the limit.
    Upper bounds are left out because the compiler does not expand them.
    """
    # Verbose mode ignores whitespace even inside a count: ``{1 000}`` is 1000.
    compact = "".join(pattern.split())
    counts = (int(count) for count in _REPEAT_COUNT_RE.findall(compact))
    return len(pattern) * math.prod(max(count, 1) for count in counts)


def literal_prefilter(literal: str) -> dict[str, Any] | None:
    """A cheap query every file containing *literal* must satisfy, or None.

    One word of the literal is enough to rule files out without missing any. Its
    neighbours decide how it is matched: only a word with whitespace on both
    sides is known to be a complete indexed token.
    """
    words = list(_ASCII_WORD_RE.finditer(literal))
    # A run longer than the regex's limit is cut into pieces, which are not words.
    words = [
        w
        for w in words
        if not literal[w.end() : w.end() + 1].isalnum()
        and not literal[max(w.start() - 1, 0) : w.start()].isalnum()
    ]
    if not words:
        return None

    def closed(word: re.Match[str]) -> tuple[bool, bool]:
        return (
            literal[max(word.start() - 1, 0) : word.start()].isspace(),
            literal[word.end() : word.end() + 1].isspace(),
        )

    # Term and prefix lookups are much cheaper than a leading wildcard.
    word = max(words, key=lambda w: (closed(w)[0], closed(w)[1], len(w.group())))
    left, right = closed(word)
    value = word.group().lower()
    if left and right:
        return {"term": {"text": {"value": value}}}
    if left:
        return {"prefix": {"text": {"value": value}}}
    return {
        "bool": {
            "should": [
                {"wildcard": {"text": {"value": f"*{value}*"}}},
                {"regexp": {"text": {"value": _SPLIT_TOKEN_REGEX}}},
            ],
            "minimum_should_match": 1,
        }
    }


def _encode_cursor(after: dict[str, str] | None, line: int = 0) -> str:
    raw = json.dumps({"after": after, "line": line}, ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(cursor: str | None) -> tuple[dict[str, str] | None, int]:
    if not cursor:
        return None, 0
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        after, line = data["after"], data["line"]
        if after is not None:
            after = {key: after[key] for key in ("filename", "document_id")}
            if not all(isinstance(value, str) for value in after.values()):
                raise ValueError("cursor key is not text")
        if type(line) is not int or line < 0:
            raise ValueError("cursor line is not a position")
    except (binascii.Error, ValueError, KeyError, TypeError) as e:
        raise KnowledgeFsError("Invalid cursor") from e
    return after, line


@dataclass
class IndexedText:
    """A file's text rebuilt from its chunks, one entry per line."""

    lines: list[str] = field(default_factory=list)
    pages: list[int | None] = field(default_factory=list)
    ordered: bool = True


def _chunk_position(chunk_id: str, document_id: str) -> tuple[str, tuple[int, ...] | None]:
    """Split a chunk id into its ownership scope and its position in the file.

    Ids are ``{scope}_{document_id}_{n}``, or ``..._{batch}_{n}`` when Langflow
    ingested the file. Chunks indexed before scoping have no scope prefix.
    """
    scope_match = _CHUNK_SCOPE_RE.match(chunk_id)
    scope = ""
    rest = chunk_id
    if scope_match and chunk_id[scope_match.end() :].startswith(f"{document_id}_"):
        scope = scope_match.group(1)
        rest = chunk_id[scope_match.end() :]
    if not rest.startswith(f"{document_id}_"):
        return scope, None
    parts = rest[len(document_id) + 1 :].split("_")
    if not all(part.isascii() and part.isdigit() for part in parts):
        return scope, None
    return scope, tuple(int(part) for part in parts)


def _overlap_length(previous: str, current: str, configured: int, window: int | None = None) -> int:
    """Length of the text *current* repeats from the end of *previous*.

    *window* is the chunk size of native ingestion. It cuts fixed windows, so
    only a full one is followed by overlap, always of exactly the configured
    length; other neighbours are separate blocks, such as a page and its table.
    Langflow's splitter carries whole pieces over, up to the configured length.
    """
    if window is not None:
        cut = 0 < configured < len(current) and len(previous) == window
        return configured if cut and previous.endswith(current[:configured]) else 0
    longest = min(configured, len(previous), len(current))
    for length in range(longest, min(MIN_OVERLAP_CHARS, configured) - 1, -1):
        if length > 0 and previous.endswith(current[:length]):
            return length
    return 0


def build_indexed_text(hits: list[dict[str, Any]], document_id: str) -> IndexedText:
    """Put a file's chunks back in order and drop the overlap between them."""
    # The caller may see several copies of one file (their own and a shared
    # one). Mixing them would repeat every line, so keep the newest copy.
    copies: dict[str, list[tuple[tuple[int, ...] | None, dict[str, Any]]]] = {}
    for hit in hits:
        scope, position = _chunk_position(str(hit.get("_id", "")), document_id)
        copies.setdefault(scope, []).append((position, hit))
    if not copies:
        return IndexedText()

    def newest(scope: str) -> tuple[str, str]:
        times = [str(h["_source"].get("indexed_time") or "") for _, h in copies[scope]]
        return max(times), scope

    chunks = copies[max(copies, key=newest)]
    ordered = all(position is not None for position, _ in chunks)
    chunks.sort(
        key=lambda item: (
            item[1]["_source"].get("page") or 0,
            item[0] or (),
            str(item[1].get("_id", "")),
        )
    )

    result = IndexedText(ordered=ordered)
    previous_text = ""
    previous_page: int | None = None
    for position, hit in chunks:
        source = hit["_source"]
        text = str(source.get("text") or "")
        # Langflow chunk ids have a batch number as well, native ones do not.
        window = int(source.get("chunk_size") or 0) if len(position or ()) == 1 else None
        page = source.get("page") or None
        # Splitters never carry overlap from one page to the next.
        repeated = (
            _overlap_length(previous_text, text, int(source.get("chunk_overlap") or 0), window)
            if result.lines and ordered and page == previous_page
            else 0
        )
        rest = text[repeated:]
        if repeated and previous_text.endswith("\r"):
            rest = rest.removeprefix("\n")  # the cut fell inside a CRLF pair
        new_lines = rest.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if repeated:
            result.lines[-1] += new_lines.pop(0)
        result.lines.extend(new_lines)
        result.pages.extend([page] * len(new_lines))
        previous_text, previous_page = text, page
    return result


def _clip_line(line: str, start: int = 0) -> str:
    """Shorten a very long line to a window that includes position *start*."""
    if len(line) <= MAX_LINE_CHARS:
        return line
    begin = max(0, min(start - MAX_LINE_CHARS // 4, len(line) - MAX_LINE_CHARS))
    end = begin + MAX_LINE_CHARS
    return f"{'…' if begin else ''}{line[begin:end]}{'…' if end < len(line) else ''}"


def _find_matches(
    text: IndexedText, pattern: Any, *, after_line: int, limit: int, context: int
) -> list[dict[str, Any]]:
    """Scan lines after *after_line*. Runs in a worker thread."""
    deadline = time.monotonic() + REGEX_TIMEOUT_SECONDS
    matches: list[dict[str, Any]] = []
    for index in range(after_line, len(text.lines)):
        line = text.lines[index]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        # ``concurrent`` releases the GIL, so a slow pattern cannot stall the server.
        found = pattern.search(line, timeout=remaining, concurrent=True)
        if not found:
            continue
        match: dict[str, Any] = {
            "line": index + 1,
            "column": found.start() + 1,
            "page": text.pages[index],
            "text": _clip_line(line, found.start()),
        }
        if context:
            match["before"] = [_clip_line(x) for x in text.lines[max(0, index - context) : index]]
            match["after"] = [_clip_line(x) for x in text.lines[index + 1 : index + 1 + context]]
        matches.append(match)
        if len(matches) >= limit:
            break
    return matches


def _output_size(match: dict[str, Any]) -> int:
    return sum(len(x) for x in [match["text"], *match.get("before", []), *match.get("after", [])])


class KnowledgeFsService:
    """Deterministic, bounded file navigation over the documents index."""

    def __init__(self, session_manager: Any = None):
        self.session_manager = session_manager

    async def find(
        self,
        *,
        user_id: str,
        jwt_token: str | None,
        pattern: str,
        filters: dict[str, Any] | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """List files whose name matches a glob, in filename order."""
        after, _ = _decode_cursor(cursor)
        client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)
        clauses = [*_build_search_filter_clauses(filters), _glob_clause(pattern)]
        # One extra file tells a full last page from one with more to come.
        files = await self._list_files(client, clauses, size=limit + 1, after=after)
        more = len(files) > limit
        files = files[:limit]
        return {
            "files": files,
            "next_cursor": _encode_cursor(self._file_key(files[-1])) if more else None,
        }

    async def grep(
        self,
        *,
        user_id: str,
        jwt_token: str | None,
        pattern: str,
        path: str | None = None,
        is_regex: bool = False,
        ignore_case: bool = False,
        context: int = 0,
        filters: dict[str, Any] | None = None,
        max_matches: int = 100,
        max_files: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Return the lines that match *pattern*, in filename and line order.

        A request that reaches a limit returns ``next_cursor``; repeating it with
        that cursor continues exactly where it stopped, so nothing is dropped
        silently.
        """
        after, skip_lines = _decode_cursor(cursor)
        compiled = await asyncio.to_thread(self._compile, pattern, is_regex, ignore_case)
        clauses = _build_search_filter_clauses(filters)
        if path:
            clauses.append(_glob_clause(path))
        prefilter = None if is_regex else literal_prefilter(pattern)
        if prefilter:
            clauses.append(prefilter)

        client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)
        deadline = time.monotonic() + GREP_TIME_BUDGET_SECONDS
        matches: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        scanned = 0
        output_chars = 0

        def result(next_cursor: str | None) -> dict[str, Any]:
            return {
                "matches": matches,
                "files_scanned": scanned,
                "skipped_files": skipped,
                "next_cursor": next_cursor,
                "content_source": CONTENT_SOURCE,
            }

        while True:
            size = min(GREP_BATCH_FILES, max_files - scanned)
            files = await self._list_files(client, clauses, size=size, after=after)
            texts = await asyncio.gather(*(self._load_or_skip(client, f) for f in files))
            for file, text in zip(files, texts, strict=True):
                key = self._file_key(file)
                if text is None:
                    skipped.append({**key, "reason": "too_large"})
                else:
                    # Ask for one more than fits, to know whether this file has more.
                    found = await self._scan(
                        text,
                        compiled,
                        after_line=skip_lines,
                        limit=max_matches - len(matches) + 1,
                        context=context,
                    )
                    for match in found:
                        output_chars += _output_size(match)
                        if len(matches) >= max_matches or (
                            matches and output_chars > MAX_GREP_OUTPUT_CHARS
                        ):
                            return result(_encode_cursor(after, skip_lines))
                        matches.append({**key, **match})
                        skip_lines = match["line"]
                after, skip_lines = key, 0
                scanned += 1
            if len(files) < size:
                return result(None)
            if scanned >= max_files or time.monotonic() >= deadline:
                return result(_encode_cursor(after))

    async def read(
        self,
        *,
        user_id: str,
        jwt_token: str | None,
        filename: str | None = None,
        document_id: str | None = None,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        """Return a range of lines from one file."""
        clauses: list[dict[str, Any]] = []
        if filename:
            clauses.append({"term": {"filename": filename}})
        if document_id:
            clauses.append({"term": {"document_id": document_id}})
        if not clauses:
            raise KnowledgeFsError("Provide a filename or a document_id")

        client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)
        files = await self._list_files(client, clauses, size=10)
        if not files:
            raise KnowledgeFsError("File not found", status_code=404)
        if len(files) > 1:
            raise KnowledgeFsError(
                "More than one file matches; repeat with both filename and document_id",
                status_code=409,
                candidates=[self._file_key(file) for file in files],
            )

        file = files[0]
        text = await self._load_text(client, file)
        total = len(text.lines)
        if start_line > total:
            raise KnowledgeFsError(f"start_line is past the end of the file ({total} lines)")
        last = min(end_line or total, start_line + MAX_READ_LINES - 1, total)

        selected: list[str] = []
        size = 0
        line_truncated = False
        for line in text.lines[start_line - 1 : last]:
            if size + len(line) > MAX_READ_OUTPUT_CHARS:
                if not selected:  # one enormous line: return its start, then move on
                    selected.append(line[:MAX_READ_OUTPUT_CHARS])
                    line_truncated = True
                break
            selected.append(line)
            size += len(line) + 1
        end = start_line + len(selected) - 1
        wanted = min(end_line or total, total)
        return {
            **self._file_key(file),
            "mimetype": file["mimetype"],
            "source_url": file["source_url"],
            "content": "\n".join(selected),
            "start_line": start_line,
            "end_line": end,
            "total_lines": total,
            "start_page": text.pages[start_line - 1],
            "end_page": text.pages[end - 1],
            "next_start_line": end + 1 if end < wanted else None,
            "line_truncated": line_truncated,
            "order_verified": text.ordered,
            "content_source": CONTENT_SOURCE,
        }

    @staticmethod
    def _file_key(file: dict[str, Any]) -> dict[str, str]:
        return {"filename": file["filename"], "document_id": file["document_id"]}

    @staticmethod
    def _compile(pattern: str, is_regex: bool, ignore_case: bool) -> Any:
        if not pattern:
            raise KnowledgeFsError("Pattern is empty")
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise KnowledgeFsError(f"Pattern is longer than {MAX_PATTERN_LENGTH} characters")
        if "\n" in pattern or "\r" in pattern:
            raise KnowledgeFsError("Pattern must fit on one line; grep matches line by line")
        if is_regex and _regex_size(pattern) > MAX_REGEX_SIZE:
            raise KnowledgeFsError("Regular expression repeats too much; lower its {n} counts")
        flags = regex.IGNORECASE if ignore_case else 0
        try:
            return regex.compile(pattern if is_regex else regex.escape(pattern), flags)
        except (regex.error, OverflowError, RecursionError) as e:
            raise KnowledgeFsError(f"Invalid regular expression: {e}") from e

    @staticmethod
    async def _scan(text: IndexedText, pattern: Any, **options: Any) -> list[dict[str, Any]]:
        try:
            return await asyncio.to_thread(_find_matches, text, pattern, **options)
        except TimeoutError as e:
            raise KnowledgeFsError(
                "Pattern takes too long to match; simplify it or narrow path"
            ) from e

    @staticmethod
    async def _search(client: Any, body: dict[str, Any]) -> dict[str, Any]:
        """Run one query. Partial shard results would silently hide files, so fail instead."""
        try:
            async with asyncio.timeout(QUERY_TIMEOUT_SECONDS):
                return await client.search(
                    index=get_index_name(),
                    body=body,
                    params={"allow_partial_search_results": "false"},
                )
        except TimeoutError as e:
            raise KnowledgeFsError("The knowledge index took too long", status_code=504) from e
        except Exception as e:
            if _is_index_not_found(e):
                return {}
            raise

    async def _list_files(
        self,
        client: Any,
        clauses: list[dict[str, Any]],
        *,
        size: int,
        after: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        composite: dict[str, Any] = {
            "size": size,
            "sources": [
                {"filename": {"terms": {"field": "filename"}}},
                {"document_id": {"terms": {"field": "document_id"}}},
            ],
        }
        if after:
            composite["after"] = after
        response = await self._search(
            client,
            {
                "size": 0,
                "query": {"bool": {"filter": _add_result_mode_filter(clauses, "chunks")}},
                "aggs": {
                    "files": {
                        "composite": composite,
                        "aggs": {
                            "file": {
                                "top_hits": {
                                    "size": 1,
                                    "_source": _FILE_SOURCE_FIELDS,
                                    "sort": [{"indexed_time": {"order": "desc"}}],
                                }
                            }
                        },
                    }
                },
            },
        )
        files = []
        for bucket in response.get("aggregations", {}).get("files", {}).get("buckets", []):
            hits = bucket.get("file", {}).get("hits", {}).get("hits", [])
            source = hits[0].get("_source", {}) if hits else {}
            files.append(
                {**bucket["key"], **{name: source.get(name) for name in _FILE_SOURCE_FIELDS}}
            )
        return files

    async def _load_text(self, client: Any, file: dict[str, Any]) -> IndexedText:
        key = self._file_key(file)
        clauses = [{"term": {name: value}} for name, value in key.items()]
        response = await self._search(
            client,
            {
                "size": MAX_FILE_CHUNKS + 1,
                "query": {"bool": {"filter": _add_result_mode_filter(clauses, "chunks")}},
                "_source": ["text", "page", "chunk_size", "chunk_overlap", "indexed_time"],
            },
        )
        hits = response.get("hits", {}).get("hits", [])
        if (
            len(hits) > MAX_FILE_CHUNKS
            or sum(len(hit["_source"].get("text") or "") for hit in hits) > MAX_FILE_CHARS
        ):
            raise FileTooLargeError()
        if not hits:  # deleted between listing and loading
            raise KnowledgeFsError("File not found", status_code=404)
        return await asyncio.to_thread(build_indexed_text, hits, key["document_id"])

    async def _load_or_skip(self, client: Any, file: dict[str, Any]) -> IndexedText | None:
        try:
            return await self._load_text(client, file)
        except FileTooLargeError:
            return None
        except KnowledgeFsError as e:
            if e.status_code == 404:
                return IndexedText()
            raise
