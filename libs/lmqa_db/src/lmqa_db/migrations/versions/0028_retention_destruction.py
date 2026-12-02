"""Execute db/migrations/0028_retention_destruction.sql (hand-written: KeyGuard's recorded deletion window, the R6
finalize path and the organization purge marker).

Revision ID: 0028_retention_destruction
Revises: 0027_governance_veto
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0028_retention_destruction"
down_revision: str | None = "0027_governance_veto"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
