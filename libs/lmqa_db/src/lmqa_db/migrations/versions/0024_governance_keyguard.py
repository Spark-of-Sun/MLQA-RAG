"""Execute db/migrations/0024_governance_keyguard.sql (governance key-stage kinds, approver roles, KeyGuard triggers).

Revision ID: 0024_governance_keyguard
Revises: 0023_upload_failure
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0024_governance_keyguard"
down_revision: str | None = "0023_upload_failure"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
