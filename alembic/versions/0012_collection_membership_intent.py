"""Durable record of knowledge-filter membership an ingest owes its files.

Revision ID: 0012_collection_membership_intent
Revises: 0011_failed_ingestion
"""

import sqlalchemy as sa

from alembic import op

revision = "0012_collection_membership_intent"
down_revision = "0011_failed_ingestion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "collection_membership_intent",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("file_key", sa.String(1100), nullable=False),
        sa.Column("filter_ids", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("connector_type", sa.String(64), nullable=True),
        sa.Column("connector_file_id", sa.String(1100), nullable=True),
        sa.Column("document_id", sa.String(1100), nullable=True),
        sa.Column("ingest_run_id", sa.String(1200), nullable=True),
        sa.Column("filename", sa.String(512), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("task_id", "file_key", name="uq_membership_intent_task_file"),
    )
    op.create_index(
        "ix_collection_membership_intent_user_id", "collection_membership_intent", ["user_id"]
    )
    op.create_index(
        "ix_collection_membership_intent_task_id", "collection_membership_intent", ["task_id"]
    )
    op.create_index(
        "ix_collection_membership_intent_state", "collection_membership_intent", ["state"]
    )
    op.create_index(
        "ix_collection_membership_intent_updated_at",
        "collection_membership_intent",
        ["updated_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_collection_membership_intent_updated_at", table_name="collection_membership_intent"
    )
    op.drop_index(
        "ix_collection_membership_intent_state", table_name="collection_membership_intent"
    )
    op.drop_index(
        "ix_collection_membership_intent_task_id", table_name="collection_membership_intent"
    )
    op.drop_index(
        "ix_collection_membership_intent_user_id", table_name="collection_membership_intent"
    )
    op.drop_table("collection_membership_intent")
