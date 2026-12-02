"""Execute db/migrations/0033_document_controls.sql (hand-written: `human_corrected` document versions, task 23.5).

Revision ID: 0033_document_controls
Revises: 0032_membership_transitions
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0033_document_controls"
down_revision: str | None = "0032_membership_transitions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
