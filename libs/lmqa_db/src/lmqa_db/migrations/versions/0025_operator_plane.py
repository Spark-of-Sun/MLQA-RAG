"""Execute db/migrations/0025_operator_plane.sql (operator roles, device certificates, JIT approval times, holds).

Revision ID: 0025_operator_plane
Revises: 0024_governance_keyguard
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0025_operator_plane"
down_revision: str | None = "0024_governance_keyguard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
