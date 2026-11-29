"""Execute db/migrations/0020_document_quarantine.sql (the file is the source of truth; see its header).

Revision ID: 0020_document_quarantine
Revises: 0019_index_outbox_retry
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0020_document_quarantine"
down_revision: str | None = "0019_index_outbox_retry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
