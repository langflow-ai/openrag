import asyncio
import copy
import json
import os
import re
import unicodedata
from collections import Counter
from itertools import pairwise
from typing import Any

from auth_context import get_auth_context
from config.embedding_constants import get_declared_default_embedding_model
from config.settings import clients, get_embedding_model, get_index_name, get_openrag_config
from observability.spans import Span, trace_root, trace_span
from services.llm_gateway import LlmGatewayError
from services.llm_gateway import embeddings as gateway_embeddings
from services.search_cache import (
    QUERY_EMBEDDING_CACHE,
    SPACES_CACHE,
    SUGGEST_CACHE,
    fingerprint,
    normalize_embedding_text,
    normalize_query,
)
from services.search_suggest import (
    build_preview,
    escape_wildcard,
    extract_candidates,
    normalize_suggest_query,
)
from utils.container_utils import transform_localhost_url
from utils.embedding_fields import (
    INDEXED_EMBEDDING_ROUTE_PREFIX,
    EmbeddingSpace,
    build_embedding_space_aggregation,
    embedding_space_after_keys,
    embedding_spaces_from_aggregation,
    get_embedding_field_name,
    get_embedding_space_id,
)
from utils.logging_config import get_logger
from utils.opensearch_queries import (
    build_date_range_query,
    build_exact_filtered_knn_query,
    supports_inner_knn_filter,
)

logger = get_logger(__name__)

MAX_EMBED_RETRIES = 3
EMBED_RETRY_INITIAL_DELAY = 1.0
EMBED_RETRY_MAX_DELAY = 8.0
EMBEDDING_SPACE_PAGE_SIZE = 100

_SEARCH_FILTER_FIELDS = {
    "data_sources": "filename",
    "document_types": "mimetype",
    "owners": "owner",
    "connector_types": "connector_type",
    "document_ids": "document_id",
    "web_source_ids": "web_source_id",
    # Collection membership written by services.collection_membership.
    "labels": "labels",
}
_MAPPING_COMPATIBLE_FILTER_FIELDS = {"web_source_id"}
_CHUNK_SEARCH_EXCLUDED_RECORD_KINDS = {"web_source", "web_page_manifest"}
_SAMPLE_DATA_EXCLUSION = {"bool": {"must_not": [{"term": {"is_sample_data": "true"}}]}}

# Which clauses of the hybrid query run. ``vector`` and ``keyword`` are for
# diagnosing ranking (which half finds or loses a document); each keeps the boost
# it has inside hybrid search, so its scores are that half of the hybrid score.
SEARCH_MODES = ("hybrid", "vector", "keyword")


# Variable used to store the active instance for the tool wrapper
_global_search_service = None


def _build_search_filter_clauses(filters: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Translate public search filters into OpenSearch clauses in one place."""
    clauses: list[dict[str, Any]] = []
    for filter_key, values in (filters or {}).items():
        if not isinstance(values, list):
            continue
        field_name = _SEARCH_FILTER_FIELDS.get(filter_key, filter_key)
        if not values:
            clauses.append({"term": {field_name: "__IMPOSSIBLE_VALUE__"}})
        elif field_name in _MAPPING_COMPATIBLE_FILTER_FIELDS:
            terms_query = (
                {"term": {field_name: values[0]}}
                if len(values) == 1
                else {"terms": {field_name: values}}
            )
            keyword_field = f"{field_name}.keyword"
            keyword_query = (
                {"term": {keyword_field: values[0]}}
                if len(values) == 1
                else {"terms": {keyword_field: values}}
            )
            clauses.append(
                {
                    "bool": {
                        "should": [terms_query, keyword_query],
                        "minimum_should_match": 1,
                    }
                }
            )
        elif len(values) == 1:
            clauses.append({"term": {field_name: values[0]}})
        else:
            clauses.append({"terms": {field_name: values}})
    date_clause = build_date_range_query(
        "indexed_time",
        gte=(filters or {}).get("created_after") or None,
        lte=(filters or {}).get("created_before") or None,
    )
    if date_clause is not None:
        clauses.append(date_clause)
    return clauses


async def _get_vector_field_definitions(opensearch_client: Any) -> dict[str, Any] | None:
    """Mapping properties of the documents index, or None when they cannot be read."""
    try:
        mapping = await opensearch_client.indices.get_mapping(index=get_index_name())
    except Exception as e:
        logger.warning("Could not read index mapping for kNN engine detection", error=str(e))
        return None
    properties: dict[str, Any] = {}
    for index_info in mapping.values():
        props = index_info.get("mappings", {}).get("properties", {})
        if isinstance(props, dict):
            properties.update(props)
    return properties


def _add_result_mode_filter(
    filter_clauses: list[dict[str, Any]], result_mode: str
) -> list[dict[str, Any]]:
    """Keep metadata-only website records out of normal chunk retrieval.

    URL sources and their durable page manifests share the document index with
    searchable website-page chunks. They intentionally contain no body text or
    embedding, so returning them from ordinary search or RAG creates empty
    context. The Knowledge view has its own result mode and projection paths,
    while ``chunks`` includes real ``web_page`` chunks as usual.
    """
    if result_mode != "chunks":
        return filter_clauses
    return [
        *filter_clauses,
        {
            "bool": {
                "must_not": [
                    {"terms": {"record_kind": sorted(_CHUNK_SEARCH_EXCLUDED_RECORD_KINDS)}}
                ]
            }
        },
    ]


def _is_word_char(char: str) -> bool:
    """Return True for letters, digits and the combining marks that belong to them."""
    return char.isalnum() or unicodedata.category(char).startswith("M")


def _is_exact_token_query(query: str) -> bool:
    """Return True for code/token-like queries (identifiers, versions, SKUs)
    that warrant exact-file narrowing; ordinary prose returns False.

    Accented or non-Latin letters and sentence punctuation are prose, so they
    do not count as a token signal on their own.
    """
    query = query.strip()
    if not query or len(query) < 3:
        return False

    if any(char.isalpha() for char in query) and re.search(r"\d", query):
        return True

    if len(query.split()) > 1:
        return False

    # A single word with an underscore, or joined by identifier punctuation:
    # chunk_overlap, src/main.py, 01.118.83. Queries have no length limit, so this
    # splits instead of matching one pattern that could backtrack.
    if "_" in query:
        return True
    segments = re.split(r"[\-./:#@+\\]+", query)
    return any(
        left and right and _is_word_char(left[-1]) and _is_word_char(right[0])
        for left, right in pairwise(segments)
    )


def _build_file_facet_aggregations(size_overrides: dict[str, int] | None = None) -> dict[str, Any]:
    size_overrides = size_overrides or {}
    facet_fields = {
        "data_sources": "filename",
        "document_types": "mimetype",
        "owners": "owner",
        "connector_types": "connector_type",
        "embedding_models": "embedding_model",
    }

    aggregations: dict[str, Any] = {}
    for facet_name, field_name in facet_fields.items():
        agg: dict[str, Any] = {
            "terms": {
                "field": field_name,
                "size": size_overrides.get(facet_name, 1000),
            },
        }
        if facet_name == "owners":
            agg["aggs"] = {
                "files": {"cardinality": {"field": "filename"}},
                "owner_metadata": {
                    "top_hits": {
                        "size": 1,
                        "_source": {
                            "includes": ["owner_name", "owner_email", "owner"],
                        },
                    }
                },
            }
        elif facet_name != "data_sources":
            agg["aggs"] = {"files": {"cardinality": {"field": "filename"}}}
        aggregations[facet_name] = agg
    return aggregations


def _normalize_file_facet_aggregations(aggregations: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(aggregations)
    for facet_name in (
        "data_sources",
        "document_types",
        "owners",
        "connector_types",
        "embedding_models",
    ):
        facet = aggregations.get(facet_name)
        if not isinstance(facet, dict):
            normalized[facet_name] = {"buckets": []}
            continue

        raw_buckets = facet.get("buckets", [])
        buckets = raw_buckets if isinstance(raw_buckets, list) else []
        normalized_buckets: list[dict[str, Any]] = []
        for bucket in buckets:
            if not isinstance(bucket, dict) or not bucket.get("key"):
                continue

            normalized_bucket = {"key": bucket.get("key")}
            if facet_name == "owners":
                owner_hits = bucket.get("owner_metadata", {}).get("hits", {}).get("hits", [])
                owner_source = owner_hits[0].get("_source", {}) if owner_hits else {}
                normalized_bucket["label"] = (
                    owner_source.get("owner_name")
                    or owner_source.get("owner_email")
                    or bucket.get("key")
                )

            if facet_name != "data_sources":
                normalized_bucket["doc_count"] = bucket.get("files", {}).get(
                    "value", bucket.get("doc_count", 0)
                )

            normalized_buckets.append(normalized_bucket)

        normalized[facet_name] = {
            **facet,
            "buckets": normalized_buckets,
        }
    return normalized


def _apply_exact_match_file_filter(
    query: str,
    chunks: list[dict[str, Any]],
    aggregations: dict[str, Any],
    *,
    is_wildcard_match_all: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """If a token-like query appears verbatim in a subset of files, prefer those files.

    This avoids broad semantic spillover for unique lookups. Narrowing only
    applies to token-like queries (see _is_exact_token_query); multi-word prose
    searches keep their full hybrid-ranked results. When no file contains the
    query verbatim, the ranked results are returned untouched — hits must never
    be discarded just because the query looks token-like (e.g. "chunk_overlap",
    "v1.2", "SKU-1234").
    """
    normalized_query = query.strip().lower()
    if (
        not normalized_query
        or is_wildcard_match_all
        or len(normalized_query) < 4
        or not _is_exact_token_query(normalized_query)
    ):
        return chunks, aggregations

    exact_files = {
        filename
        for chunk in chunks
        for filename in [chunk.get("filename")]
        if isinstance(filename, str)
        and (
            normalized_query in filename.lower()
            or (
                isinstance(chunk.get("text"), str)
                and normalized_query in chunk.get("text", "").lower()
            )
        )
    }
    if not exact_files:
        return chunks, aggregations

    # Filter to only chunks from files with exact matches
    chunks = [chunk for chunk in chunks if chunk.get("filename") in exact_files]

    def _build_terms_agg(field: str, label_field: str | None = None) -> dict[str, Any]:
        file_counts: Counter[Any] = Counter()
        labels_by_value: dict[str, str] = {}
        for chunk in chunks:
            value = chunk.get(field)
            filename = chunk.get("filename")
            if not isinstance(value, str) or not value:
                continue
            if not isinstance(filename, str) or not filename:
                continue
            file_counts[(value, filename)] += 1
            if label_field and value not in labels_by_value:
                label = chunk.get(label_field)
                if isinstance(label, str) and label:
                    labels_by_value[value] = label

        counts = Counter(value for value, _filename in file_counts)
        return {
            "doc_count_error_upper_bound": 0,
            "sum_other_doc_count": 0,
            "buckets": [
                {
                    "key": key,
                    "doc_count": count,
                    **({"label": labels_by_value.get(key, key)} if label_field else {}),
                }
                for key, count in counts.most_common()
            ],
        }

    # Keep aggregations consistent with the post-filtered result set.
    aggregations = {
        **aggregations,
        "data_sources": _build_terms_agg("filename"),
        "document_types": _build_terms_agg("mimetype"),
        "owners": _build_terms_agg("owner", label_field="owner_name"),
        "connector_types": _build_terms_agg("connector_type"),
        "embedding_models": _build_terms_agg("embedding_model"),
    }
    return chunks, aggregations


SUGGEST_HIT_LIMIT = 30
SUGGEST_MAX_SUGGESTIONS = 4
SUGGEST_MAX_FILES = 5
SUGGEST_PREVIEW_FILES = 3

_SUGGEST_LIST_FILTER_KEYS = tuple(_SEARCH_FILTER_FIELDS)
_SUGGEST_DATE_FILTER_KEYS = ("created_after", "created_before")


def _filters_to_clauses(filters: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate frontend filters into OpenSearch filter clauses.

    Only keys supported by normal search are forwarded (an allowlist) so a
    caller cannot target arbitrary index fields through the suggest endpoint.
    """
    supported: dict[str, Any] = {}
    for key in _SUGGEST_LIST_FILTER_KEYS:
        values = filters.get(key)
        if isinstance(values, list):
            supported[key] = [v for v in values if isinstance(v, str)]
    for key in _SUGGEST_DATE_FILTER_KEYS:
        value = filters.get(key)
        if isinstance(value, str):
            supported[key] = value
    return _build_search_filter_clauses(supported)


def _group_suggest_files(
    chunks: list[dict[str, Any]], query: str, *, allow_semantic: bool
) -> list[dict[str, Any]]:
    """Collapse ranked chunks into per-file rows; preview only the top few."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for chunk in chunks:
        filename = chunk.get("filename")
        if isinstance(filename, str) and filename:
            grouped.setdefault(filename, []).append(chunk)

    files: list[dict[str, Any]] = []
    for rank, (filename, file_chunks) in enumerate(grouped.items()):
        if rank >= SUGGEST_MAX_FILES:
            break
        preview = None
        if rank < SUGGEST_PREVIEW_FILES:
            candidates = (
                build_preview(
                    c.get("text"), c.get("highlights"), query, allow_semantic=allow_semantic
                )
                for c in file_chunks
            )
            previews = [p for p in candidates if p]
            # A literal keyword match explains the hit better than a guess.
            preview = next((p for p in previews if p["kind"] == "keyword"), None) or (
                previews[0] if previews else None
            )
        files.append(
            {
                "filename": filename,
                "mimetype": file_chunks[0].get("mimetype"),
                "connector_type": file_chunks[0].get("connector_type"),
                "preview": preview,
            }
        )
    return files


def _record_search_response(span: Span, response: dict[str, Any]) -> None:
    """What a search returned, for its trace: counts, scores and ids, never text."""
    results = response.get("results") or []
    span.set(
        **{
            "search.hit_count": len(results),
            "search.top_scores": [
                round(r["score"], 4) for r in results[:5] if isinstance(r.get("score"), int | float)
            ],
            "search.chunk_ids": [r["chunk_id"] for r in results[:10] if r.get("chunk_id")],
            "search.degraded": True if response.get("warnings") else None,
            "search.error": response.get("error"),
        }
    )


def register_search_service(service: "SearchService") -> None:
    """
    Explicitly register the active search service for the module-level tool wrappers.
    This prevents stale instance risks and test interference.
    """
    global _global_search_service
    _global_search_service = service


async def search_tool(query: str, embedding_model: str = None) -> dict[str, Any]:
    """
    Use this tool to search for documents relevant to the query.

    Args:
        query (str): query string to search the corpus
        embedding_model (str): Optional override for embedding model.
                              If not provided, uses the current embedding
                              model from configuration.

    Returns:
        dict (str, Any): {"results": [chunks]} on success
    """
    if not _global_search_service:
        logger.error("SearchService tool called before initialization")
        return {"results": [], "error": "Search service not available"}
    return await _global_search_service.search_tool(query, embedding_model=embedding_model)


async def raw_search_tool(query: str | dict[str, Any]) -> dict[str, Any]:
    """Run a raw OpenSearch DSL query using the caller's access-controlled client."""
    if not _global_search_service:
        logger.error("Raw search tool called before initialization")
        return {"hits": {"hits": []}, "error": "Search service not available"}
    return await _global_search_service.raw_search_tool(query)


class SearchService:
    def __init__(self, session_manager=None, models_service=None):
        self.session_manager = session_manager
        self.models_service = models_service
        self._configure_provider_env()

    def _configure_provider_env(self):
        """Set provider env vars once at init time."""
        try:
            config = get_openrag_config()
            if config.providers.ollama.endpoint:
                fixed = transform_localhost_url(config.providers.ollama.endpoint)
                # Use setdefault to avoid clobbering existing env vars if they were
                # set explicitly via shell, but ensures we have a working default.
                os.environ.setdefault("OLLAMA_API_BASE", fixed)
                os.environ.setdefault("OLLAMA_BASE_URL", fixed)
        except Exception as e:
            logger.warning("[SEARCH] Could not configure Ollama endpoint from config", error=str(e))

    async def _discover_embedding_spaces(
        self, opensearch_client, filter_clauses: list[dict[str, Any]]
    ) -> list[EmbeddingSpace]:
        """List the embedding spaces present in the (filtered) corpus."""
        available_spaces: list[EmbeddingSpace] = []
        seen_spaces: set[str] = set()
        for legacy in (False, True):
            after = None
            while True:
                agg_query = {
                    "size": 0,
                    "aggs": build_embedding_space_aggregation(
                        size=EMBEDDING_SPACE_PAGE_SIZE,
                        qualified_after=None if legacy else after,
                        legacy_after=after if legacy else None,
                        include_qualified=not legacy,
                        include_legacy=legacy,
                    ),
                }
                bool_query: dict[str, Any] = {}
                if filter_clauses:
                    bool_query["filter"] = filter_clauses
                if legacy:
                    bool_query["must_not"] = [{"exists": {"field": "embedding_space_id"}}]
                if bool_query:
                    agg_query["query"] = {"bool": bool_query}

                agg_result = await opensearch_client.search(
                    index=get_index_name(), body=agg_query, params={"terminate_after": 0}
                )
                for space in embedding_spaces_from_aggregation(agg_result):
                    if space.space_id not in seen_spaces:
                        seen_spaces.add(space.space_id)
                        available_spaces.append(space)

                qualified_after, legacy_after = embedding_space_after_keys(agg_result)
                next_after = legacy_after if legacy else qualified_after
                if not next_after or next_after == after:
                    break
                after = next_after
        return available_spaces

    async def search_tool(
        self, query: str, embedding_model: str = None, *, source: str = "agent_tool"
    ) -> dict[str, Any]:
        """
        Use this tool to search for documents relevant to the query.

        Args:
            query (str): query string to search the corpus
            embedding_model (str): Optional override for embedding model.
                                  If not provided, uses the current embedding
                                  model from configuration.
            source (str): Who is searching, for the trace: ``agent_tool``,
                          ``api`` or ``suggest`` (see ``search``).

        Returns:
            dict (str, Any): {"results": [chunks]} on success
        """
        from auth_context import get_score_threshold, get_search_filters, get_search_limit

        # Strategy: Use provided model, or default to the configured embedding
        # model. This assumes documents are embedded with that model by default.
        # Future enhancement: Could auto-detect available models in corpus.
        embedding_model = (
            embedding_model
            or get_embedding_model()
            or get_declared_default_embedding_model(
                get_openrag_config().knowledge.embedding_provider
            )
        )
        filters = get_search_filters() or {}
        # One trace per search; a no-op while tracing is off. Filter values are
        # filenames and owners, so only how many of each is recorded.
        with trace_root(
            "search",
            user_id=get_auth_context()[0],
            tags=[f"search_source:{source}"],
            attributes={
                "search.source": source,
                "search.k": get_search_limit(),
                "search.score_threshold": get_score_threshold(),
                "search.query_chars": len(query) if isinstance(query, str) else None,
                "search.wildcard": isinstance(query, str) and query.strip() == "*",
                "search.filters": json.dumps(
                    {
                        key: len(values)
                        for key, values in filters.items()
                        if isinstance(values, list)
                    }
                )
                if filters
                else None,
                "embedding_model": embedding_model,
            },
        ) as search_trace:
            search_trace.set_content(**{"search.query": query})
            response = await self._search(query, embedding_model)
            _record_search_response(search_trace, response)
            return response

    async def raw_search_tool(self, query: str | dict[str, Any]) -> dict[str, Any]:
        """Execute the flow's raw OpenSearch tool without semantic retrieval."""
        from auth_context import get_search_filters
        from utils.langflow_utils import fence_untrusted_text

        if isinstance(query, dict):
            body = copy.deepcopy(query)
        elif isinstance(query, str):
            try:
                body = json.loads(query)
            except json.JSONDecodeError:
                body = {
                    "query": {
                        "multi_match": {
                            "query": query,
                            "fields": ["text^2", "filename^1.5"],
                            "type": "best_fields",
                            "fuzziness": "AUTO",
                        }
                    }
                }
        else:
            raise TypeError("raw_search query must be an OpenSearch DSL object or string")
        if not isinstance(body, dict):
            raise ValueError("raw_search query must decode to an OpenSearch DSL object")

        filters = _build_search_filter_clauses(get_search_filters() or {})
        if filters:
            original_query = body.get("query", {"match_all": {}})
            body["query"] = {"bool": {"must": [original_query], "filter": filters}}

        user_id, jwt_token = get_auth_context()
        client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)
        response = await client.search(
            index=get_index_name(), body=body, params={"terminate_after": 0}
        )
        for hit in response.get("hits", {}).get("hits", []):
            source = hit.get("_source") if isinstance(hit, dict) else None
            if isinstance(source, dict) and isinstance(source.get("text"), str):
                source["text"] = fence_untrusted_text(source["text"])
        return response

    async def _search(self, query: str, embedding_model: str) -> dict[str, Any]:
        """The search itself; ``search_tool`` wraps it in its trace."""
        embedding_field_name = get_embedding_field_name(embedding_model)

        logger.info(
            "[SEARCH] Query started",
            embedding_model=embedding_model,
            embedding_field=embedding_field_name,
            query_preview=query[:50] if query else None,
        )

        # Get authentication context from the current async context
        user_id, jwt_token = get_auth_context()
        # Get search filters, limit, and score threshold from context
        from auth_context import (
            get_exclude_sample_data,
            get_score_threshold,
            get_search_filters,
            get_search_limit,
            get_search_mode,
            get_search_result_mode,
        )

        filters = get_search_filters() or {}
        search_mode = get_search_mode()
        limit = get_search_limit()
        score_threshold = get_score_threshold()
        result_mode = get_search_result_mode()
        # Detect wildcard request ("*") to return global facets/stats without semantic search
        is_wildcard_match_all = isinstance(query, str) and query.strip() == "*"

        # Get available embedding models from corpus
        query_embeddings = {}
        available_spaces: list[EmbeddingSpace] = []
        failed_models: list = []

        opensearch_client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)

        if not is_wildcard_match_all and search_mode != "keyword":
            # Build filter clauses first so we can use them in model detection
            filter_clauses = _add_result_mode_filter(
                _build_search_filter_clauses(filters), result_mode
            )
            if get_exclude_sample_data():
                filter_clauses.append(_SAMPLE_DATA_EXCLUSION)

            try:
                # Space discovery is several aggregation round-trips and the
                # answer changes only when documents are (re)indexed, so reuse
                # it briefly. Keyed per user because the client is per-user.
                available_spaces = list(
                    await SPACES_CACHE.get_or_compute(
                        (user_id, fingerprint(filter_clauses)),
                        lambda: self._discover_embedding_spaces(opensearch_client, filter_clauses),
                        cacheable=bool,
                    )
                )

                if not available_spaces:
                    # Fallback to configured model if no documents indexed yet
                    provider = get_openrag_config().knowledge.embedding_provider or "openai"
                    if embedding_model:
                        space_id = get_embedding_space_id(provider, embedding_model)
                        available_spaces = [
                            EmbeddingSpace(
                                space_id=space_id,
                                route_model=f"{INDEXED_EMBEDDING_ROUTE_PREFIX}{space_id}",
                                field_identity=space_id,
                            )
                        ]

                logger.info(
                    "Detected embedding spaces in corpus",
                    available_spaces=[space.space_id for space in available_spaces],
                    with_filters=len(filter_clauses) > 0,
                )
            except Exception as e:
                logger.warning(
                    "Failed to detect embedding spaces, using configured model", error=str(e)
                )
                provider = get_openrag_config().knowledge.embedding_provider or "openai"
                if embedding_model:
                    space_id = get_embedding_space_id(provider, embedding_model)
                    available_spaces = [
                        EmbeddingSpace(
                            space_id=space_id,
                            route_model=f"{INDEXED_EMBEDDING_ROUTE_PREFIX}{space_id}",
                            field_identity=space_id,
                        )
                    ]

            # Parallelize embedding generation for all models
            async def _embed_uncached(space: EmbeddingSpace) -> list[float]:
                """Generate one query vector through its exact gateway route."""
                delay = EMBED_RETRY_INITIAL_DELAY
                attempts = 0
                last_exception = None

                while attempts < MAX_EMBED_RETRIES:
                    attempts += 1
                    try:
                        # Use the same credential-aware gateway as Langflow.
                        # Provider-qualified and legacy routes are resolved in
                        # one place and upstream credentials never leave OpenRAG.
                        # A query, so it must not queue behind bulk ingestion.
                        resp = await gateway_embeddings(
                            {"model": space.route_model, "input": [query]},
                            interactive=True,
                        )
                        data = resp.get("data", [])
                        embedding = data[0].get("embedding") if data else None
                        if embedding is None:
                            raise RuntimeError("Embedding provider returned no vector")
                        return embedding
                    except LlmGatewayError:
                        # Configuration/provenance errors are deterministic;
                        # skip this space immediately and retain keyword search.
                        raise
                    except Exception as e:
                        last_exception = e
                        if attempts >= MAX_EMBED_RETRIES:
                            logger.error(
                                "Failed to embed with model after retries",
                                model=space.space_id,
                                attempts=attempts,
                                error=str(e),
                            )
                            raise RuntimeError(
                                f"Failed to embed with model {space.space_id}"
                            ) from e

                        logger.warning(
                            "Retrying embedding generation",
                            model=space.space_id,
                            attempt=attempts,
                            max_attempts=MAX_EMBED_RETRIES,
                            error=str(e),
                        )
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, EMBED_RETRY_MAX_DELAY)

                # Should not reach here, but guard in case
                raise RuntimeError(
                    f"Failed to embed with model {space.space_id}"
                ) from last_exception

            async def embed_with_space(
                space: EmbeddingSpace,
            ) -> tuple[EmbeddingSpace, list[float]]:
                """Embed through the shared cache: retyped queries cost nothing,
                and concurrent identical requests share one provider call."""
                embedding = await QUERY_EMBEDDING_CACHE.get_or_compute(
                    (space.route_model, normalize_embedding_text(query)),
                    lambda: _embed_uncached(space),
                )
                return space, embedding

            # Run all embeddings in parallel, tolerating per-model failures so
            # one broken model (e.g. provider credentials removed after ingest)
            # doesn't take down the entire search. If all models fail we fall
            # back to keyword-only search below.
            with trace_span(
                "search.embed",
                spaces=len(available_spaces),
                space_ids=[space.space_id for space in available_spaces],
            ) as embed_span:
                embedding_results = await asyncio.gather(
                    *[embed_with_space(space) for space in available_spaces],
                    return_exceptions=True,
                )

                for space, result in zip(available_spaces, embedding_results, strict=False):
                    if isinstance(result, BaseException):
                        failed_models.append(space.space_id)
                        logger.warning(
                            "Skipping model with failed embedding; continuing with others",
                            model=space.space_id,
                            error=str(result),
                        )
                        continue
                    if isinstance(result, tuple) and result[1] is not None:
                        successful_space, embedding = result
                        query_embeddings[successful_space.field_identity] = embedding
                embed_span.set(succeeded=len(query_embeddings), failed=len(failed_models))

            logger.info(
                "Generated query embeddings",
                models=list(query_embeddings.keys()),
                failed_models=failed_models,
                query_preview=query[:50],
            )
        else:
            # Wildcard or keyword-only query - no embedding needed
            filter_clauses = _add_result_mode_filter(
                _build_search_filter_clauses(filters), result_mode
            )
            if get_exclude_sample_data():
                filter_clauses.append(_SAMPLE_DATA_EXCLUSION)

        # Build query body
        if is_wildcard_match_all:
            # Match all documents; still allow filters to narrow scope
            if filter_clauses:
                query_block: dict[str, Any] = {"bool": {"filter": filter_clauses}}
            else:
                query_block = {"match_all": {}}
        else:
            # Build multi-model KNN queries (only for models that successfully
            # produced query embeddings)
            knn_queries = []
            vector_fields = (
                await _get_vector_field_definitions(clients.opensearch or opensearch_client)
                if filter_clauses and query_embeddings
                else None
            )
            for field_identity, embedding_vector in query_embeddings.items():
                field_name = get_embedding_field_name(field_identity)
                knn_clause: dict[str, Any] = {
                    "vector": embedding_vector,
                    "k": 50,
                    "num_candidates": 1000,
                }
                # A filter must apply before neighbours are chosen, or only the
                # global top-k is post-filtered. Engines with native filtering
                # take it inside the kNN clause; nmslib rejects that, so it scores
                # the filtered documents exactly. Unknown mappings keep the
                # native clause (the engine and metric cannot be guessed).
                if filter_clauses:
                    field_def = (vector_fields or {}).get(field_name)
                    if vector_fields is None or supports_inner_knn_filter(field_def):
                        knn_clause["filter"] = {"bool": {"filter": filter_clauses}}
                    else:
                        knn_queries.append(
                            build_exact_filtered_knn_query(
                                field_name, field_def, embedding_vector, filter_clauses
                            )
                        )
                        continue
                knn_queries.append({"knn": {field_name: knn_clause}})

            # KNN clauses naturally apply only to documents carrying their
            # vector field. Keep all other documents eligible for keyword
            # matching, including unresolved legacy provider spaces.
            all_filters = list(filter_clauses)

            logger.debug(
                "Building hybrid query with filters",
                user_filters_count=len(filter_clauses),
                total_filters_count=len(all_filters),
                filter_types=[type(f).__name__ for f in all_filters],
                knn_queries_count=len(knn_queries),
            )

            # Hybrid search (semantic + keyword) when embeddings are available;
            # keyword-only fallback when none succeeded. When falling back, bump
            # the multi_match boost so keyword scoring isn't artificially damped.
            if search_mode == "vector" and not knn_queries:
                # Falling back to keywords would hide what this mode diagnoses.
                return {
                    "results": [],
                    "warnings": [
                        {
                            "code": "vector_search_unavailable",
                            "models": failed_models,
                            "semantic_search_available": False,
                            "message": (
                                "Vector-only search returned nothing: no query embedding "
                                "could be generated for the indexed embedding models."
                            ),
                        }
                    ],
                }
            should_clauses: list[dict[str, Any]] = []
            if knn_queries:
                should_clauses.append(
                    {
                        "dis_max": {
                            "tie_breaker": 0.0,  # Take only the best match, no blending
                            "boost": 0.7,  # 70% weight for semantic search
                            "queries": knn_queries,
                        }
                    }
                )
            keyword_clauses: list[dict[str, Any]] = [
                {
                    "multi_match": {
                        "query": query,
                        "fields": ["text^2", "filename^1.5"],
                        "type": "best_fields",
                        "operator": "or",
                        "fuzziness": "AUTO:4,7",
                        # Keyword-only mode keeps its hybrid share, so its
                        # scores stay comparable with the hybrid score.
                        "boost": 0.3 if knn_queries or search_mode == "keyword" else 1.0,
                    }
                },
                {
                    # Prefix fallback for partial input (e.g. "vita" -> "vitamin").
                    # Avoid bool_prefix here because our current mappings are:
                    # - text: standard "text" (not search_as_you_type / edge-ngram)
                    # - filename: "keyword"
                    # match_phrase_prefix with a bounded expansion is safer.
                    "match_phrase_prefix": {
                        "text": {
                            "query": query,
                            "max_expansions": 50,
                            "boost": 0.25,
                        }
                    }
                },
            ]
            if search_mode != "vector":
                should_clauses.extend(keyword_clauses)

            query_block = {
                "bool": {
                    "should": should_clauses,
                    "minimum_should_match": 1,
                    "filter": all_filters,
                }
            }

            # Apply the threshold to the hybrid score itself. A top-level
            # min_score also counts the constant-score clause OpenSearch DLS
            # adds to every user-scoped search, which lifts every visible hit
            # over the threshold and turns the filter off.
            if score_threshold > 0:
                query_block = {
                    "function_score": {"query": query_block, "min_score": score_threshold}
                }

        search_body: dict[str, Any] = {
            "query": query_block,
            "aggs": _build_file_facet_aggregations(),
            "_source": [
                "filename",
                "mimetype",
                "page",
                "text",
                "source_url",
                "owner",
                "owner_name",
                "owner_email",
                "file_size",
                "connector_type",
                "embedding_model",  # Include embedding model in results
                "embedding_provider",
                "embedding_space_id",
                "embedding_dimensions",
                "parser",
                "chunk_size",
                "chunk_overlap",
                "allowed_users",
                "allowed_groups",
                "allowed_principals",
                "allowed_principal_labels",
                "indexed_time",
                "document_id",
                "web_source_id",
                "web_page_id",
                "web_page_depth",
                "web_child_count",
                "chunk_count",
                "canonical_url",
                "status",
                "error",
            ],
            "size": limit,
        }

        # Request keyword highlights from OpenSearch for non-wildcard queries.
        # Highlights mark the exact query terms inside the returned text so
        # callers can render them without a second pass over the chunk text.
        # Skipped for wildcard/match_all queries where there is nothing to highlight.
        if not is_wildcard_match_all:
            search_body["highlight"] = {
                "type": "unified",
                "fields": {
                    "text": {
                        "fragment_size": 200,
                        "number_of_fragments": 3,
                        "pre_tags": ["<mark>"],
                        "post_tags": ["</mark>"],
                    }
                },
                "require_field_match": False,
            }

        # Prepare fallback search body without num_candidates for clusters that don't support it.
        # Only relevant when we actually dispatched KNN queries.
        fallback_search_body: dict[str, Any] | None = None
        if not is_wildcard_match_all and query_embeddings:
            try:
                fallback_search_body = copy.deepcopy(search_body)
                hybrid_query = fallback_search_body["query"]
                hybrid_query = hybrid_query.get("function_score", {}).get("query", hybrid_query)
                knn_query_blocks = hybrid_query["bool"]["should"][0]["dis_max"]["queries"]
                for query_candidate in knn_query_blocks:
                    knn_section = query_candidate.get("knn")
                    if isinstance(knn_section, dict):
                        for params in knn_section.values():
                            if isinstance(params, dict):
                                params.pop("num_candidates", None)
            except (KeyError, IndexError, AttributeError, TypeError):
                fallback_search_body = None

        # Authentication required - ACL filter is applied at the application layer above
        logger.debug(
            "search_service authentication info",
            user_id=user_id,
            has_jwt_token=jwt_token is not None,
        )
        if not user_id:
            logger.warning("[SEARCH] user_id missing, rejecting search request")
            return {"results": [], "error": "Authentication required"}

        # Get user's OpenSearch client with JWT for OIDC auth through session manager
        opensearch_client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)

        from opensearchpy.exceptions import RequestError

        from utils.opensearch_utils import (
            DISK_SPACE_ERROR_MESSAGE,
            OpenSearchDiskSpaceError,
            is_disk_space_error,
        )

        search_params = {"terminate_after": 0}

        with trace_span("search.query", knn_fields=len(query_embeddings), size=limit) as query_span:
            try:
                index_name = get_index_name()
                logger.info(f"Sending query to index '{index_name}'..")
                results = await opensearch_client.search(
                    index=index_name, body=search_body, params=search_params
                )
            except RequestError as e:
                error_message = str(e)
                if is_disk_space_error(e):
                    logger.error(
                        "OpenSearch query blocked by disk space constraint",
                        error=error_message,
                    )
                    raise OpenSearchDiskSpaceError(DISK_SPACE_ERROR_MESSAGE) from e
                if (
                    fallback_search_body is not None
                    and "unknown field [num_candidates]" in error_message.lower()
                ):
                    logger.warning(
                        "OpenSearch cluster does not support num_candidates; retrying without it"
                    )
                    query_span.set(retried_without_num_candidates=True)
                    try:
                        results = await opensearch_client.search(
                            index=get_index_name(),
                            body=fallback_search_body,
                            params=search_params,
                        )
                    except RequestError as retry_error:
                        if is_disk_space_error(retry_error):
                            logger.error(
                                "OpenSearch retry blocked by disk space constraint",
                                error=str(retry_error),
                            )
                            raise OpenSearchDiskSpaceError(
                                DISK_SPACE_ERROR_MESSAGE
                            ) from retry_error
                        logger.error(
                            "OpenSearch retry without num_candidates failed",
                            error=str(retry_error),
                            search_body=fallback_search_body,
                        )
                        raise
                else:
                    logger.error(
                        "OpenSearch query failed", error=error_message, search_body=search_body
                    )
                    raise
            except OpenSearchDiskSpaceError:
                raise
            except Exception as e:
                if is_disk_space_error(e):
                    logger.error(
                        "OpenSearch query blocked by disk space constraint",
                        error=str(e),
                    )
                    raise OpenSearchDiskSpaceError(DISK_SPACE_ERROR_MESSAGE) from e
                logger.error("OpenSearch query failed", error=str(e), search_body=search_body)
                # Re-raise the exception so the API returns the error to frontend
                raise
            query_span.set(hits=len(results["hits"]["hits"]), took_ms=results.get("took"))

        # Transform results (keep for backward compatibility)
        chunks = []
        for hit in results["hits"]["hits"]:
            source = hit.get("_source", {})
            # OpenSearch returns highlight fragments as lists of strings.
            # Flatten to a single list; absent when the field had no keyword match
            # (e.g. pure KNN hit) or when this was a wildcard query.
            raw_highlights: list[str] = hit.get("highlight", {}).get("text") or []
            chunks.append(
                {
                    "filename": source.get("filename"),
                    "mimetype": source.get("mimetype"),
                    "page": source.get("page"),
                    "text": source.get("text"),
                    "highlights": raw_highlights,
                    "score": hit.get("_score"),
                    "source_url": source.get("source_url"),
                    "owner": source.get("owner"),
                    "owner_name": source.get("owner_name"),
                    "owner_email": source.get("owner_email"),
                    "file_size": source.get("file_size"),
                    "connector_type": source.get("connector_type"),
                    "embedding_model": source.get("embedding_model"),  # Include in results
                    "embedding_provider": source.get("embedding_provider"),
                    "embedding_space_id": source.get("embedding_space_id"),
                    "embedding_dimensions": source.get("embedding_dimensions"),
                    "parser": source.get("parser"),
                    "chunk_size": source.get("chunk_size"),
                    "chunk_overlap": source.get("chunk_overlap"),
                    "chunk_id": hit.get("_id"),
                    "id": hit.get("_id"),
                    # ACL fields (may be missing for some documents)
                    "allowed_users": source.get("allowed_users", []),
                    "allowed_groups": source.get("allowed_groups", []),
                    "allowed_principals": source.get("allowed_principals", []),
                    "allowed_principal_labels": source.get("allowed_principal_labels", []),
                    "indexed_time": source.get("indexed_time"),
                    "document_id": source.get("document_id"),
                    "web_source_id": source.get("web_source_id"),
                    "web_page_id": source.get("web_page_id"),
                    "web_page_depth": source.get("web_page_depth"),
                    "web_child_count": source.get("web_child_count"),
                    "chunk_count": source.get("chunk_count"),
                    "canonical_url": source.get("canonical_url"),
                    "status": source.get("status"),
                    "error": source.get("error"),
                }
            )

        # If query text appears verbatim in one subset of files, prefer those files
        # to avoid broad semantic spillover for unique lookups. The diagnostic modes
        # skip this: dropping a file they found would make that file look like a miss.
        aggregations = _normalize_file_facet_aggregations(results.get("aggregations", {}))
        if search_mode == "hybrid":
            chunks, aggregations = _apply_exact_match_file_filter(
                query,
                chunks,
                aggregations,
                is_wildcard_match_all=is_wildcard_match_all,
            )

        # Return both transformed results and aggregations. Surface degraded
        # semantic-search signals so the UI can show a non-fatal warning
        # instead of treating partial-embedding failure as a hard error.
        response: dict[str, Any] = {
            "results": chunks,
            "aggregations": aggregations,
            "total": len(chunks),
        }
        if failed_models:
            response["warnings"] = [
                {
                    "code": "embedding_unavailable",
                    "models": failed_models,
                    "semantic_search_available": bool(query_embeddings),
                    "message": (
                        "Some documents were embedded with models that are "
                        "no longer reachable (provider removed or misconfigured). "
                        "Results shown use keyword matching only for those models."
                        if not query_embeddings
                        else "Semantic search is degraded for some embedding models."
                    ),
                }
            ]
        return response

    async def search(
        self,
        query: str,
        user_id: str = None,
        jwt_token: str = None,
        filters: dict[str, Any] = None,
        limit: int = 10,
        score_threshold: float = 0,
        embedding_model: str = None,
        result_mode: str = "chunks",
        *,
        source: str = "api",
        exclude_sample_data: bool = False,
        search_mode: str = "hybrid",
    ) -> dict[str, Any]:
        """Public search method for API endpoints

        Args:
            embedding_model: Embedding model to use for search (defaults to the
                currently configured embedding model)
            source: Trace tag distinguishing who is searching (see ``search_tool``)
            exclude_sample_data: Leave out the bundled sample documents
                (``is_sample_data``), as the nudges flow does when no filter is set
            search_mode: ``hybrid`` (default), or ``vector`` / ``keyword`` to run
                only that half of the hybrid query (see ``SEARCH_MODES``)
        """
        if search_mode not in SEARCH_MODES:
            raise ValueError(f"search_mode must be one of {', '.join(SEARCH_MODES)}")
        # Set auth context if provided (for direct API calls)
        from config.settings import is_no_auth_mode

        if user_id and (jwt_token or is_no_auth_mode()):
            from auth_context import set_auth_context

            set_auth_context(user_id, jwt_token)

        from auth_context import (
            get_exclude_sample_data,
            get_search_mode,
            set_exclude_sample_data,
            set_score_threshold,
            set_search_filters,
            set_search_limit,
            set_search_mode,
            set_search_result_mode,
        )

        # Context variables survive within a task. Reset filters for every
        # search so an unfiltered call cannot inherit a prior request's scope.
        set_search_filters(filters or {})
        set_search_limit(limit)
        set_score_threshold(score_threshold)
        set_search_result_mode(result_mode)
        # Restore the sample-data flag afterwards: search_tool() does not reset
        # it, so a later direct call in this task would otherwise inherit it.
        previous_exclude_sample_data = get_exclude_sample_data()
        set_exclude_sample_data(exclude_sample_data)
        # Restored the same way, so an agent tool search later in this task
        # never runs in a diagnostic mode.
        previous_search_mode = get_search_mode()
        set_search_mode(search_mode)
        try:
            return await self.search_tool(query, embedding_model=embedding_model, source=source)
        finally:
            set_exclude_sample_data(previous_exclude_sample_data)
            set_search_mode(previous_search_mode)

    # ------------------------------------------------------------------
    # Search-as-you-type suggestions
    # ------------------------------------------------------------------

    async def suggest(
        self,
        query: str,
        user_id: str,
        jwt_token: str | None = None,
        filters: dict[str, Any] | None = None,
        semantic: bool = False,
        score_threshold: float = 0,
    ) -> dict[str, Any]:
        """Return query completions, matching files and one-line previews.

        ``semantic=False`` is the cheap keyword phase meant to run on every
        (debounced) keystroke. ``semantic=True`` additionally runs the hybrid
        search (query embedding + KNN) and merges its hits in. Results are
        cached per user, and a cached semantic payload also answers keyword
        requests because it is a superset.
        """
        cleaned = normalize_suggest_query(query)
        if not cleaned or not user_id:
            return {"phase": "semantic" if semantic else "keyword", "query": cleaned,
                    "suggestions": [], "files": []}  # fmt: skip

        filters = filters or {}
        # Semantic hits depend on the score threshold, so it is part of the key.
        base_key = (user_id, normalize_query(cleaned), fingerprint(filters), score_threshold)
        if not semantic:
            upgraded = SUGGEST_CACHE.get((*base_key, True))
            if upgraded is not None:
                return upgraded

        def _cacheable(payload: dict[str, Any]) -> bool:
            # Never pin a degraded (provider warning) or failed response.
            return not payload.get("warnings") and not payload.get("error")

        return await SUGGEST_CACHE.get_or_compute(
            (*base_key, semantic),
            lambda: self._compute_suggestions(
                cleaned, user_id, jwt_token, filters, semantic, score_threshold
            ),
            cacheable=_cacheable,
        )

    async def _compute_suggestions(
        self,
        query: str,
        user_id: str,
        jwt_token: str | None,
        filters: dict[str, Any],
        semantic: bool,
        score_threshold: float,
    ) -> dict[str, Any]:
        opensearch_client = self.session_manager.get_user_opensearch_client(user_id, jwt_token)
        filter_clauses = _filters_to_clauses(filters)

        warnings: list[dict[str, Any]] = []
        chunks: list[dict[str, Any]]

        if semantic:
            # The separate keyword query cannot honor the hybrid score threshold, so
            # it is skipped when one is set to avoid resurrecting rejected files.
            keyword_task = self._suggest_keyword_chunks(
                opensearch_client, query, filter_clauses, skip=score_threshold > 0
            )
            hybrid_task = self.search(
                query,
                user_id=user_id,
                jwt_token=jwt_token,
                filters=filters,
                limit=SUGGEST_HIT_LIMIT,
                score_threshold=score_threshold,
                source="suggest",
            )
            keyword_chunks, hybrid = await asyncio.gather(keyword_task, hybrid_task)
            if hybrid.get("error"):
                return {"error": hybrid["error"]}
            warnings = hybrid.get("warnings", [])
            # Ranked hybrid hits first, then keyword-only hits (e.g. partial
            # filename matches) that the hybrid query did not return.
            chunks = list(hybrid.get("results", []))
            seen_ids = {c.get("id") for c in chunks if c.get("id")}
            chunks.extend(c for c in keyword_chunks if c.get("id") not in seen_ids)
        else:
            chunks = await self._suggest_keyword_chunks(opensearch_client, query, filter_clauses)

        candidates = extract_candidates([c.get("text") or "" for c in chunks], query)
        suggestions = await self._count_suggestions(opensearch_client, candidates, filter_clauses)

        payload: dict[str, Any] = {
            "phase": "semantic" if semantic else "keyword",
            "query": query,
            "suggestions": suggestions,
            "files": _group_suggest_files(chunks, query, allow_semantic=semantic),
        }
        if warnings:
            payload["warnings"] = warnings
        return payload

    async def _suggest_keyword_chunks(
        self,
        opensearch_client,
        query: str,
        filter_clauses: list[dict[str, Any]],
        *,
        skip: bool = False,
    ) -> list[dict[str, Any]]:
        """Cheap lexical query: text (fuzzy + prefix) and partial filename."""
        if skip:
            return []
        body: dict[str, Any] = {
            "size": SUGGEST_HIT_LIMIT,
            "_source": ["filename", "mimetype", "text", "connector_type"],
            "query": {
                "bool": {
                    "should": [
                        {
                            "multi_match": {
                                "query": query,
                                "fields": ["text^2", "filename^1.5"],
                                "type": "best_fields",
                                "operator": "or",
                                "fuzziness": "AUTO:4,7",
                            }
                        },
                        {
                            "match_phrase_prefix": {
                                "text": {"query": query, "max_expansions": 50, "boost": 0.5}
                            }
                        },
                        {
                            "wildcard": {
                                "filename": {
                                    "value": f"*{escape_wildcard(query.lower())}*",
                                    "case_insensitive": True,
                                    "boost": 2.0,
                                }
                            }
                        },
                    ],
                    "minimum_should_match": 1,
                    "filter": filter_clauses,
                }
            },
            "highlight": {
                "type": "unified",
                "fields": {
                    "text": {
                        "fragment_size": 160,
                        "number_of_fragments": 1,
                        "pre_tags": ["<mark>"],
                        "post_tags": ["</mark>"],
                    }
                },
                "require_field_match": False,
            },
        }
        result = await opensearch_client.search(
            index=get_index_name(), body=body, params={"terminate_after": 0}
        )
        chunks = []
        for hit in result.get("hits", {}).get("hits", []):
            source = hit.get("_source", {})
            chunks.append(
                {
                    "id": hit.get("_id"),
                    "filename": source.get("filename"),
                    "mimetype": source.get("mimetype"),
                    "connector_type": source.get("connector_type"),
                    "text": source.get("text"),
                    "highlights": hit.get("highlight", {}).get("text") or [],
                }
            )
        return chunks

    async def _count_suggestions(
        self,
        opensearch_client,
        candidates: list[str],
        filter_clauses: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Attach "N files / M chunks" to each candidate in a single request."""
        if not candidates:
            return []
        body: dict[str, Any] = {
            "size": 0,
            "query": {"bool": {"filter": filter_clauses}} if filter_clauses else {"match_all": {}},
            "aggs": {
                "candidates": {
                    "filters": {
                        "filters": [
                            {
                                "match_phrase_prefix": {
                                    "text": {"query": candidate, "max_expansions": 50}
                                }
                            }
                            for candidate in candidates
                        ]
                    },
                    "aggs": {"files": {"cardinality": {"field": "filename"}}},
                }
            },
        }
        result = await opensearch_client.search(
            index=get_index_name(), body=body, params={"terminate_after": 0}
        )
        buckets = result.get("aggregations", {}).get("candidates", {}).get("buckets", [])
        suggestions = []
        for candidate, bucket in zip(candidates, buckets, strict=False):
            chunks = bucket.get("doc_count", 0)
            if chunks > 0:
                suggestions.append(
                    {
                        "text": candidate,
                        "files": bucket.get("files", {}).get("value", 0),
                        "chunks": chunks,
                    }
                )
        return suggestions[:SUGGEST_MAX_SUGGESTIONS]
