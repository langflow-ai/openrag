"""Chunk ``metadata`` values are mapped as keywords so filters can match them.

OpenSearch would otherwise guess each ``metadata.<key>`` type from the first
value it sees: strings become analyzed text, and a later value of another
type (a date, then free text) fails to index.
"""

import pytest

SCALAR_TYPES = {"string", "long", "double", "boolean", "date"}


def _metadata_templates(templates: list[dict]) -> dict[str, dict]:
    """Return the dynamic templates that target ``metadata.*``, by name."""
    found = {}
    for entry in templates:
        ((name, spec),) = entry.items()
        if spec.get("path_match") == "metadata.*":
            found[name] = spec
    return found


def _assert_maps_every_scalar_to_keyword(templates: list[dict]) -> None:
    metadata_templates = _metadata_templates(templates)
    assert {spec["match_mapping_type"] for spec in metadata_templates.values()} == SCALAR_TYPES
    for spec in metadata_templates.values():
        assert spec["mapping"]["type"] == "keyword"
        # Keyword terms over Lucene's 32766-byte limit fail the whole document,
        # so long values are kept in _source but not indexed.
        assert spec["mapping"]["ignore_above"] > 0


def test_index_body_maps_metadata_scalars_as_keywords() -> None:
    from config.settings import INDEX_BODY

    mappings = INDEX_BODY["mappings"]
    assert mappings["properties"]["metadata"] == {"type": "object"}
    _assert_maps_every_scalar_to_keyword(mappings["dynamic_templates"])


@pytest.mark.asyncio
async def test_create_index_body_maps_metadata_scalars_as_keywords() -> None:
    from utils.embeddings import create_index_body

    body = await create_index_body("text-embedding-3-small", 1536)

    mappings = body["mappings"]
    assert mappings["properties"]["metadata"] == {"type": "object"}
    _assert_maps_every_scalar_to_keyword(mappings["dynamic_templates"])


class _Indices:
    def __init__(self, dynamic_templates: list[dict] | None):
        self._dynamic_templates = dynamic_templates
        self.put_mapping_calls: list[dict] = []

    async def get_mapping(self, index):
        mappings: dict = {"properties": {"metadata": {"type": "object"}}}
        if self._dynamic_templates is not None:
            mappings["dynamic_templates"] = self._dynamic_templates
        return {index: {"mappings": mappings}}

    async def put_mapping(self, **kwargs):
        self.put_mapping_calls.append(kwargs)


class _Client:
    def __init__(self, dynamic_templates: list[dict] | None = None):
        self.indices = _Indices(dynamic_templates)


@pytest.mark.asyncio
async def test_existing_index_without_templates_gets_metadata_templates() -> None:
    from config.settings import METADATA_DYNAMIC_TEMPLATES
    from utils.opensearch_init import _ensure_dynamic_templates

    client = _Client()
    await _ensure_dynamic_templates(client, "documents", METADATA_DYNAMIC_TEMPLATES)

    assert client.indices.put_mapping_calls == [
        {"index": "documents", "body": {"dynamic_templates": METADATA_DYNAMIC_TEMPLATES}}
    ]


@pytest.mark.asyncio
async def test_existing_dynamic_templates_are_kept_when_adding_metadata_templates() -> None:
    """put_mapping replaces the whole dynamic_templates list, so merge by name.

    OpenSearch applies the first matching template, so the metadata templates
    go first: an existing rule that also matches metadata.* can't override them.
    """
    from config.settings import METADATA_DYNAMIC_TEMPLATES
    from utils.opensearch_init import _ensure_dynamic_templates

    other = {"other_strings": {"match": "zzz_*", "mapping": {"type": "keyword"}}}
    client = _Client([other])
    await _ensure_dynamic_templates(client, "documents", METADATA_DYNAMIC_TEMPLATES)

    assert client.indices.put_mapping_calls == [
        {
            "index": "documents",
            "body": {"dynamic_templates": [*METADATA_DYNAMIC_TEMPLATES, other]},
        }
    ]


@pytest.mark.asyncio
async def test_existing_index_with_metadata_templates_is_left_alone() -> None:
    from config.settings import METADATA_DYNAMIC_TEMPLATES
    from utils.opensearch_init import _ensure_dynamic_templates

    client = _Client(list(METADATA_DYNAMIC_TEMPLATES))
    await _ensure_dynamic_templates(client, "documents", METADATA_DYNAMIC_TEMPLATES)

    assert client.indices.put_mapping_calls == []


class _AliasedIndices(_Indices):
    """get_mapping on an alias answers under the concrete index names."""

    def __init__(self, responses: dict[str, list[dict]]):
        super().__init__(None)
        self._responses = responses

    async def get_mapping(self, index):
        return {
            name: {"mappings": {"dynamic_templates": templates}}
            for name, templates in self._responses.items()
        }


@pytest.mark.asyncio
async def test_alias_reads_templates_from_its_concrete_index() -> None:
    """Missing the concrete index's templates would drop them on put_mapping."""
    from config.settings import METADATA_DYNAMIC_TEMPLATES
    from utils.opensearch_init import _ensure_dynamic_templates

    other = {"other_strings": {"match": "zzz_*", "mapping": {"type": "keyword"}}}
    client = _Client()
    client.indices = _AliasedIndices({"documents_v2": [other]})
    await _ensure_dynamic_templates(client, "documents", METADATA_DYNAMIC_TEMPLATES)

    assert client.indices.put_mapping_calls == [
        {
            "index": "documents",
            "body": {"dynamic_templates": [*METADATA_DYNAMIC_TEMPLATES, other]},
        }
    ]


@pytest.mark.asyncio
async def test_alias_over_several_indexes_is_skipped() -> None:
    from config.settings import METADATA_DYNAMIC_TEMPLATES
    from utils.opensearch_init import _ensure_dynamic_templates

    client = _Client()
    client.indices = _AliasedIndices({"documents_a": [], "documents_b": []})
    await _ensure_dynamic_templates(client, "documents", METADATA_DYNAMIC_TEMPLATES)

    assert client.indices.put_mapping_calls == []
