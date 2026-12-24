"""Record whether a membership row's ingest finished before labeling.

Revision ID: 0014_membership_ingest_complete
Revises: 0013_membership_removed
"""

import sqlalchemy as sa

from alembic import op

revision = "0014_membership_ingest_complete"
down_revision = "0013_membership_removed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "collection_membership_intent",
        sa.Column(
            "ingest_complete",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("collection_membership_intent", "ingest_complete")
