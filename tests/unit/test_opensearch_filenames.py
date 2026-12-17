"""Shared filename-existence executor (utils/opensearch_filenames).

All duplicate-detection altitudes (UI pre-check endpoint, connector duplicate
classifier, processor backstop) go through these two functions, so their
query semantics cannot drift apart.
"""

from unittest.mock import AsyncMock

import pytest

from utils.opensearch_filenames import (
    FILENAME_LOOKUP_BATCH_SIZE,
    IncompleteFilenameLookupError,
    filename_exists,
    find_existing_filenames,
)


def _agg_response(*filenames: str) -> dict:
    return {
        "aggregations": {"filenames": {"buckets": [{"key": f, "doc_count": 1} for f in filenames]}}
    }


@pytest.mark.asyncio
async def test_find_existing_filenames_uses_terms_aggregation():
    client = AsyncMock()
    client.search.return_value = _agg_response("a.pdf")

    result = await find_existing_filenames(["a.pdf", "b.pdf"], client, "docs")

    assert result == {"a.pdf"}
    body = client.search.await_args.kwargs["body"]
    # Aggregation, not hits: exact results regardless of per-file chunk counts.
    assert body["size"] == 0
    assert set(body["query"]["terms"]["filename"]) == {"a.pdf", "b.pdf"}
    assert "aggs" in body


@pytest.mark.asyncio
async def test_find_existing_filenames_dedupes_and_drops_empty():
    client = AsyncMock()
    client.search.return_value = _agg_response()

    await find_existing_filenames(["a.pdf", "a.pdf", "", None], client, "docs")

    assert client.search.await_args.kwargs["body"]["query"]["terms"]["filename"] == ["a.pdf"]


@pytest.mark.asyncio
async def test_find_existing_filenames_empty_input_short_circuits():
    client = AsyncMock()
    assert await find_existing_filenames([], client, "docs") == set()
    client.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_filename_exists_expands_aliases():
    client = AsyncMock()
    client.search.return_value = _agg_response("report.md")

    assert await filename_exists("report.txt", client, "docs") is True
    queried = set(client.search.await_args.kwargs["body"]["query"]["terms"]["filename"])
    assert {"report.txt", "report.md"}.issubset(queried)


@pytest.mark.asyncio
async def test_filename_exists_false_when_no_alias_indexed():
    client = AsyncMock()
    client.search.return_value = _agg_response()
    assert await filename_exists("report.pdf", client, "docs") is False


@pytest.mark.asyncio
async def test_filename_exists_blank_input_short_circuits():
    client = AsyncMock()
    assert await filename_exists("", client, "docs") is False
    client.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_find_existing_filenames_batches_large_candidate_sets():
    """A whole-container duplicate check can ask about more filenames than
    OpenSearch accepts in one terms query (index.max_terms_count, 65_536 by
    default), so candidates go out in batches and the results are unioned.
    """
    client = AsyncMock()
    candidates = [f"file-{i:05d}.pdf" for i in range(FILENAME_LOOKUP_BATCH_SIZE * 2 + 1)]

    async def search(*, index, body, **_params):
        asked = body["query"]["terms"]["filename"]
        assert len(asked) <= FILENAME_LOOKUP_BATCH_SIZE
        # One hit per batch, so the union has to come from every call.
        return _agg_response(asked[0])

    client.search = AsyncMock(side_effect=search)

    result = await find_existing_filenames(candidates, client, "docs")

    assert client.search.await_count == 3
    assert result == {"file-00000.pdf", "file-01024.pdf", "file-02048.pdf"}


@pytest.mark.asyncio
async def test_find_existing_filenames_disallows_partial_results():
    """Shards that fail must fail the lookup, not shrink its answer."""
    client = AsyncMock()
    client.search.return_value = _agg_response()

    await find_existing_filenames(["a.pdf"], client, "docs")

    assert client.search.await_args.kwargs["allow_partial_search_results"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "envelope",
    [
        {"_shards": {"total": 2, "successful": 1, "failed": 1}},
        {"timed_out": True, "_shards": {"total": 2, "successful": 2, "failed": 0}},
    ],
    ids=["failed_shard", "timed_out"],
)
async def test_find_existing_filenames_rejects_incomplete_response(envelope):
    """gh-123552 review: an empty answer from only some shards is not evidence
    that a filename is absent. The shard holding another user's report.pdf can
    be the one that failed; reading its silence as "absent" let the re-check
    after a zero-delete replace ingest a same-named duplicate."""
    client = AsyncMock()
    client.search.return_value = {**_agg_response(), **envelope}

    with pytest.raises(IncompleteFilenameLookupError):
        await find_existing_filenames(["report.pdf"], client, "docs")


_COMPLETE_SHARDS = {"timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _COMPLETE_SHARDS,
        {**_COMPLETE_SHARDS, "aggregations": {}},
        {**_COMPLETE_SHARDS, "aggregations": None},
        {**_COMPLETE_SHARDS, "aggregations": {"filenames": {}}},
        {**_COMPLETE_SHARDS, "aggregations": {"filenames": {"buckets": None}}},
        {**_COMPLETE_SHARDS, "aggregations": {"filenames": "unexpected"}},
    ],
    ids=[
        "no_aggregations",
        "empty_aggregations",
        "null_aggregations",
        "no_buckets",
        "null_buckets",
        "malformed_aggregation",
    ],
)
async def test_find_existing_filenames_rejects_response_without_the_aggregation(response):
    """gh-123552 review (r4936174454): a response that reports every shard but
    carries no ``filenames`` buckets says nothing about the filename. Read as
    an empty answer, it would let the re-check after a zero-delete replace
    ingest a same-named duplicate, so it fails like a partial result."""
    client = AsyncMock()
    client.search.return_value = response

    with pytest.raises(IncompleteFilenameLookupError, match="missing_aggregation=True"):
        await find_existing_filenames(["report.pdf"], client, "docs")


@pytest.mark.asyncio
async def test_incomplete_lookup_error_keeps_matches_when_a_later_batch_lacks_the_aggregation():
    """Earlier complete batches' matches still travel on the error."""
    candidates = [f"file-{i:05d}.pdf" for i in range(FILENAME_LOOKUP_BATCH_SIZE + 1)]
    client = AsyncMock()
    client.search.side_effect = [_agg_response("file-00000.pdf"), _COMPLETE_SHARDS]

    with pytest.raises(IncompleteFilenameLookupError) as excinfo:
        await find_existing_filenames(candidates, client, "docs")

    assert excinfo.value.found == frozenset({"file-00000.pdf"})


@pytest.mark.asyncio
async def test_find_existing_filenames_accepts_complete_empty_response():
    client = AsyncMock()
    client.search.return_value = {
        **_agg_response(),
        "timed_out": False,
        "_shards": {"total": 2, "successful": 2, "failed": 0},
    }

    assert await find_existing_filenames(["report.pdf"], client, "docs") == set()


_TIMED_OUT = {"timed_out": True, "_shards": {"total": 2, "successful": 2, "failed": 0}}
_FAILED_SHARD = {"_shards": {"total": 2, "successful": 1, "failed": 1}}


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", [_TIMED_OUT, _FAILED_SHARD], ids=["timed_out", "failed_shard"])
async def test_incomplete_lookup_error_carries_confirmed_matches(envelope):
    """r4938157165: the buckets a responding shard
    returned are real matches. The error keeps them instead of dropping them."""
    client = AsyncMock()
    client.search.return_value = {**_agg_response("report.pdf"), **envelope}

    with pytest.raises(IncompleteFilenameLookupError) as excinfo:
        await find_existing_filenames(["report.pdf", "other.pdf"], client, "docs")

    assert excinfo.value.found == frozenset({"report.pdf"})


@pytest.mark.asyncio
async def test_incomplete_lookup_error_keeps_matches_from_earlier_batches():
    """A later batch that comes back incomplete still reports what the earlier,
    complete batches confirmed."""
    candidates = [f"file-{i:05d}.pdf" for i in range(FILENAME_LOOKUP_BATCH_SIZE + 1)]
    client = AsyncMock()
    client.search.side_effect = [
        _agg_response("file-00000.pdf"),
        {**_agg_response(), **_TIMED_OUT},
    ]

    with pytest.raises(IncompleteFilenameLookupError) as excinfo:
        await find_existing_filenames(candidates, client, "docs")

    assert excinfo.value.found == frozenset({"file-00000.pdf"})


@pytest.mark.asyncio
@pytest.mark.parametrize("envelope", [_TIMED_OUT, _FAILED_SHARD], ids=["timed_out", "failed_shard"])
async def test_filename_exists_true_on_incomplete_lookup_with_a_match(envelope):
    """r4938157165: a timed-out lookup whose responding shards hold the name
    must keep the duplicate path, not read as "absent"."""
    client = AsyncMock()
    client.search.return_value = {**_agg_response("report.pdf"), **envelope}

    assert await filename_exists("report.pdf", client, "docs") is True


@pytest.mark.asyncio
async def test_filename_exists_raises_on_incomplete_lookup_without_a_match():
    """No match from a partial answer is not evidence of absence: the caller's
    inconclusive-answer policy decides."""
    client = AsyncMock()
    client.search.return_value = {**_agg_response(), **_TIMED_OUT}

    with pytest.raises(IncompleteFilenameLookupError):
        await filename_exists("report.pdf", client, "docs")
