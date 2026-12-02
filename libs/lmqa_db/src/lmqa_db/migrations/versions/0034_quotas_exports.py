"""Execute db/migrations/0034_quotas_exports.sql (hand-written: per-tenant quota columns and personal exports,
task 23.6).

Revision ID: 0034_quotas_exports
Revises: 0033_document_controls
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0034_quotas_exports"
down_revision: str | None = "0033_document_controls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
