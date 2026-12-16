"""Shared filename-existence checks against the documents index.

Duplicate-filename decisions happen at several altitudes — the UI pre-check
endpoints, the API sync pre-filters, and the per-file processor backstop.
They must share one query semantic or the layers can disagree about what
counts as a duplicate. Every caller goes through this module: one terms
aggregation over exact ``filename`` keywords, with alias expansion via
``get_filename_aliases`` where a single logical filename is being checked.

The aggregation matters: collecting filenames from search *hits* undercounts
when a many-chunk document crowds other matches out of the hits window.
"""

from collections.abc import Iterable

from utils.file_utils import get_filename_aliases
from utils.logging_config import get_logger
from utils.opensearch_queries import build_existing_filenames_agg_body

logger = get_logger(__name__)

# OpenSearch rejects a terms query carrying more than `index.max_terms_count`
# values (default 65_536). Whole-container duplicate checks feed this function
# one candidate per remote blob — times the alias expansion — so a large bucket
# can exceed that on its own. Candidates go out in batches instead.
FILENAME_LOOKUP_BATCH_SIZE = 1024


class IncompleteFilenameLookupError(RuntimeError):
    """A filename lookup came back without a complete answer.

    Either not every shard answered (a timeout or failed shards), or the
    response carries no ``filenames`` aggregation to read. Its buckets cover at
    most the shards that replied, so "not found" in it is not evidence that a
    filename is absent: treat it like any other failed lookup.

    "Found" in it *is* evidence, though: a shard that replied holds chunks under
    that name. ``found`` carries those names (plus any from earlier, complete
    batches), so a caller asking about one logical filename can still act on a
    match. It is never the complete set, so a caller that reads absence from
    the result must not use it.
    """

    def __init__(self, message: str, *, found: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.found: frozenset[str] = frozenset(found)


def _filename_buckets(response: dict) -> list | None:
    """The ``filenames`` aggregation's buckets, or None when the response has
    none to read. An absent aggregation is not an empty one: a search that
    reports every shard can still come back without it (a proxy, a client shim
    or a changed query), and reading that as "no buckets" would answer
    "absent" without having asked."""
    aggregations = response.get("aggregations")
    aggregation = aggregations.get("filenames") if isinstance(aggregations, dict) else None
    buckets = aggregation.get("buckets") if isinstance(aggregation, dict) else None
    return buckets if isinstance(buckets, list) else None


def _raise_if_incomplete(response: dict, found: set[str], *, missing_aggregation: bool) -> None:
    shards = response.get("_shards") or {}
    if response.get("timed_out") or shards.get("failed", 0) > 0 or missing_aggregation:
        raise IncompleteFilenameLookupError(
            f"Filename lookup was incomplete (timed_out={bool(response.get('timed_out'))}, "
            f"failed_shards={shards.get('failed', 0)}, total_shards={shards.get('total')}, "
            f"missing_aggregation={missing_aggregation}, confirmed_matches={len(found)})",
            found=found,
        )


async def find_existing_filenames(
    candidates: Iterable[str],
    opensearch_client,
    index: str,
) -> set[str]:
    """Return the subset of exact candidate filenames that have at least one
    indexed chunk visible to this client.

    Callers own alias expansion (pass every variant that should count) and
    error handling — OpenSearch exceptions propagate.

    A partial result raises ``IncompleteFilenameLookupError`` instead of
    returning the shards that did answer: a missing shard can hold the very
    filename asked about, and callers act on "absent" (the re-check after a
    replace that deleted nothing would ingest a same-named duplicate). The
    request disallows partial results, and the response is checked as well in
    case a cluster setting or a timeout still lets one through. A response
    without the ``filenames`` aggregation raises the same way. The names the
    responding shards did confirm travel on the error's ``found``.
    """
    unique = sorted({c for c in candidates if c})
    if not unique:
        return set()
    found: set[str] = set()
    for start in range(0, len(unique), FILENAME_LOOKUP_BATCH_SIZE):
        batch = unique[start : start + FILENAME_LOOKUP_BATCH_SIZE]
        response = await opensearch_client.search(
            index=index,
            body=build_existing_filenames_agg_body(batch),
            allow_partial_search_results=False,
        )
        # Read the buckets before the completeness check: a partial response's
        # positives are still real, and the error hands them on.
        buckets = _filename_buckets(response)
        if buckets is not None:
            found.update(
                bucket["key"]
                for bucket in buckets
                if isinstance(bucket, dict) and bucket.get("key")
            )
        _raise_if_incomplete(response, found, missing_aggregation=buckets is None)
    return found


async def filename_exists(
    filename: str,
    opensearch_client,
    index: str,
) -> bool:
    """True when this filename — or any of its ingestion aliases — has indexed
    chunks visible to this client.

    An incomplete lookup that still confirmed one of the aliases answers True:
    the shards that replied hold the name, so whatever the silent ones hold
    cannot make it absent. An incomplete lookup with no match raises
    ``IncompleteFilenameLookupError`` like any other failure, and the caller
    decides what an inconclusive answer means.
    """
    aliases = get_filename_aliases(filename)
    if not aliases:
        return False
    try:
        return bool(await find_existing_filenames(aliases, opensearch_client, index))
    except IncompleteFilenameLookupError as error:
        if not error.found:
            raise
        logger.warning(
            "Filename lookup was incomplete but a responding shard confirmed a match; "
            "treating the filename as existing",
            filename=filename,
            matches=sorted(error.found),
            error=str(error),
        )
        return True
