"""The "what may this user replace?" clause is one definition.

Sync selection (``api.connectors._sync_scope_filter``) and the replace-delete
(``TaskProcessor.delete_document_by_filename``) must agree on it. When they
didn't, a sync picked up another user's document, the delete matched nothing,
and the file was skipped as a duplicate with its stale content left in place
(gh-123552).
"""

from utils.opensearch_queries import (
    build_owned_filename_query,
    build_owned_filter,
    build_owner_or_shared_filter,
    build_replace_filename_query,
    build_replaceable_scope_filter,
)

OWNERLESS = {"bool": {"must_not": {"exists": {"field": "owner"}}}}


def test_without_the_permission_only_the_users_own_documents_are_in_scope():
    assert build_replaceable_scope_filter("alice", allow_anonymous_delete=False) == {
        "term": {"owner": "alice"}
    }


def test_with_the_permission_ownerless_documents_join_the_scope():
    assert build_replaceable_scope_filter("alice", allow_anonymous_delete=True) == {
        "bool": {
            "should": [{"term": {"owner": "alice"}}, OWNERLESS],
            "minimum_should_match": 1,
        }
    }


def test_scope_matches_the_replace_delete_queries():
    """Same clauses the replace-delete filters on, so the two cannot drift."""
    owned = build_owned_filename_query("report.pdf", "alice")["bool"]["filter"]
    replace = build_replace_filename_query("report.pdf", "alice")["bool"]["filter"]

    assert build_replaceable_scope_filter("alice", allow_anonymous_delete=False) in owned
    assert build_replaceable_scope_filter("alice", allow_anonymous_delete=True) in replace
    assert build_owned_filter("alice") in owned
    assert build_owner_or_shared_filter("alice") in replace
