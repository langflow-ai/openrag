from pathlib import Path

from src.services.file_service import FileService


def test_file_service_query_omits_application_acl_filter():
    query = FileService()._build_filter_query(
        user_id="user-123",
        connector_type="google_drive",
        mimetype="application/pdf",
        owner="owner@example.com",
        search="roadmap",
    )

    filters = query["bool"]["filter"]

    assert filters == [
        {"term": {"connector_type": "google_drive"}},
        {"term": {"mimetype": "application/pdf"}},
        {"term": {"owner": "owner@example.com"}},
    ]
    assert query["bool"]["must"] == [
        {
            "bool": {
                "should": [
                    {
                        "wildcard": {
                            "filename": {
                                "value": "*roadmap*",
                                "case_insensitive": True,
                            }
                        }
                    },
                    {
                        "prefix": {
                            "filename": {
                                "value": "roadmap",
                                "case_insensitive": True,
                            }
                        }
                    },
                ],
                "minimum_should_match": 1,
            }
        }
    ]


def test_file_service_v2_data_sources_single_emits_term():
    from src.services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        data_sources=["report.pdf"],
    )
    assert {"term": {"filename": "report.pdf"}} in query["bool"]["filter"]


def test_file_service_v2_data_sources_multi_emits_terms():
    from src.services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        data_sources=["report.pdf", "roadmap.docx"],
    )
    assert {"terms": {"filename": ["report.pdf", "roadmap.docx"]}} in query["bool"]["filter"]


def test_file_service_v2_multi_connector_and_data_sources():
    from src.services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        connector_type=["google_drive", "confluence"],
        data_sources=["doc1.pdf", "doc2.pdf"],
    )
    filters = query["bool"]["filter"]
    assert {"terms": {"connector_type": ["google_drive", "confluence"]}} in filters
    assert {"terms": {"filename": ["doc1.pdf", "doc2.pdf"]}} in filters


def test_file_service_v2_data_sources_wildcard_sentinel_produces_no_filter():
    from src.services.file_service_v2 import FileServiceV2

    # ["*"] means "all files" — must not emit a filename term
    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        data_sources=["*"],
    )
    filters = query["bool"]["filter"]
    assert not any(
        "filename" in list(c.get("term", {})) or "filename" in list(c.get("terms", {}))
        for c in filters
    )


def test_file_service_v2_data_sources_mixed_wildcard_strips_sentinel():
    from src.services.file_service_v2 import FileServiceV2

    # ["*", "report.pdf"] — strip "*", keep "report.pdf"
    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        data_sources=["*", "report.pdf"],
    )
    assert {"term": {"filename": "report.pdf"}} in query["bool"]["filter"]


def test_file_service_v2_hides_failed_url_source_projections():
    from src.services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query(user_id="user-123")

    assert {
        "bool": {
            "filter": [
                FileServiceV2._exact_metadata_filter("record_kind", "web_source"),
                FileServiceV2._exact_metadata_filter("status", "failed"),
            ]
        }
    } in query["bool"]["must_not"]


def test_file_service_v2_uses_url_source_manifest_chunk_count():
    from src.services.file_service_v2 import FileServiceV2

    service = FileServiceV2()
    buckets = [
        {
            "key": {"filename": "Website docs"},
            "chunk_count": {"value": 1},
            "file_metadata": {
                "hits": {
                    "hits": [
                        {
                            "_source": {
                                "filename": "Website docs",
                                "document_id": "web-source:source-1",
                                "record_kind": "web_source",
                                "chunk_count": 42,
                            }
                        }
                    ]
                }
            },
        }
    ]

    files = service._buckets_to_files(buckets)

    assert files[0]["chunk_count"] == 42


def test_file_service_v2_requests_url_source_chunk_count_in_table_queries():
    from src.services.file_service_v2 import FileServiceV2

    service = FileServiceV2()
    query = service._build_filter_query(user_id="user-123")

    composite_fields = service._build_composite_aggregation(
        query=query,
        page_size=25,
        sort_field="filename",
        sort_order="asc",
        after_key=None,
    )["aggs"]["files"]["aggs"]["file_metadata"]["top_hits"]["_source"]
    terms_fields = service._build_terms_aggregation_for_chunk_count(
        query=query,
        page_size=25,
        offset=0,
        sort_order="asc",
    )["aggs"]["files"]["aggs"]["file_metadata"]["top_hits"]["_source"]

    assert "chunk_count" in composite_fields
    assert "chunk_count" in terms_fields


def test_file_service_v2_sorts_url_sources_by_their_aggregate_chunk_count():
    from src.services.file_service_v2 import FileServiceV2

    aggregation = FileServiceV2()._build_terms_aggregation_for_chunk_count(
        query={"match_all": {}}, page_size=25, offset=0, sort_order="desc"
    )
    files = aggregation["aggs"]["files"]
    script = files["aggs"]["sort_chunk_count"]["sum"]["script"]["source"]

    assert files["terms"]["order"] == {"sort_chunk_count": "desc"}
    assert "record_kind" in script
    assert "chunk_count" in script


def test_file_service_v2_groups_sources_by_document_id_not_display_name():
    from src.services.file_service_v2 import FileServiceV2

    service = FileServiceV2()
    query = service._build_filter_query(user_id="user-123")

    composite_sources = service._build_composite_aggregation(
        query=query,
        page_size=25,
        sort_field="filename",
        sort_order="asc",
        after_key=None,
    )["aggs"]["files"]["composite"]["sources"]
    terms = service._build_terms_aggregation_for_chunk_count(
        query=query,
        page_size=25,
        offset=0,
        sort_order="asc",
    )["aggs"]["files"]["terms"]

    assert composite_sources[-1]["document_id_tiebreak"]["terms"]["field"] == "document_id"
    # Buckets are (filename, document_id) pairs, so the display name alone never
    # merges two documents and identical content under two names stays two rows.
    assert "doc['document_id']" in terms["script"]["source"]
    assert "doc['filename']" in terms["script"]["source"]


def test_service_query_paths_do_not_apply_document_visibility_filters():
    repo_root = Path(__file__).resolve().parents[2]
    helper_name = "build" + "_acl_filter"
    query_path_files = [
        repo_root / "src/services/file_service.py",
        repo_root / "src/services/search_service.py",
    ]

    for source_file in query_path_files:
        source = source_file.read_text()
        assert helper_name not in source


def test_file_service_v2_id_scopes_emit_term_and_terms():
    from src.services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        document_ids=["d1"],
        web_source_ids=["w1", "w2"],
    )
    filters = query["bool"]["filter"]
    assert {"term": {"document_id": "d1"}} in filters
    assert {"terms": {"web_source_id": ["w1", "w2"]}} in filters


def test_file_service_v2_id_scopes_ignore_wildcard_and_empty():
    from src.services.file_service_v2 import FileServiceV2

    query = FileServiceV2()._build_filter_query(
        user_id="user-123",
        document_ids=["*"],
        web_source_ids=[],
    )
    assert not any(
        "document_id" in str(clause) or "web_source_id" in str(clause)
        for clause in query["bool"]["filter"]
    )
