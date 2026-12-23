"""Remember filter removals so a checkpoint cannot restore them.

Revision ID: 0013_membership_removed
Revises: 0012_membership_intent
"""

import sqlalchemy as sa

from alembic import op

revision = "0013_membership_removed"
down_revision = "0012_membership_intent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "collection_membership_intent",
        sa.Column(
            "removed_filter_ids",
            sa.Text(),
            nullable=False,
            server_default="[]",
        ),
    )


def downgrade() -> None:
    op.drop_column("collection_membership_intent", "removed_filter_ids")
