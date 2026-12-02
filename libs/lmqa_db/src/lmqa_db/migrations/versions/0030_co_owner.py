"""Execute db/migrations/0030_co_owner.sql (hand-written: email-bound co-owner invites and the one-co-owner rule,
task 23.2).

Revision ID: 0030_co_owner
Revises: 0029_org_settings_invites
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0030_co_owner"
down_revision: str | None = "0029_org_settings_invites"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
