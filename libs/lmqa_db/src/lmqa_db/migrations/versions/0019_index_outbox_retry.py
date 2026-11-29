"""Execute db/migrations/0019_index_outbox_retry.sql (the file is the source of truth; see its header).

Revision ID: 0019_index_outbox_retry
Revises: 0018_membership_remove
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0019_index_outbox_retry"
down_revision: str | None = "0018_membership_remove"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
