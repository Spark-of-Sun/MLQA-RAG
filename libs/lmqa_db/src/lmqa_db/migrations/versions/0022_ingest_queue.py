"""Execute db/migrations/0022_ingest_queue.sql (the file is the source of truth; see its header).

Revision ID: 0022_ingest_queue
Revises: 0021_document_lifecycle
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0022_ingest_queue"
down_revision: str | None = "0021_document_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
