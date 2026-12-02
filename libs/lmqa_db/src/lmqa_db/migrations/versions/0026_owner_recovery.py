"""Execute db/migrations/0026_owner_recovery.sql (passkeys still to enroll, owner recovery state reasons).

Revision ID: 0026_owner_recovery
Revises: 0025_operator_plane
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0026_owner_recovery"
down_revision: str | None = "0025_operator_plane"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
