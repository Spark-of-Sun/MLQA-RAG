"""Execute db/migrations/0029_org_settings_invites.sql (hand-written: the `admin_invite` join-code kind, the
email binding check for invites and the organization settings columns).

Revision ID: 0029_org_settings_invites
Revises: 0028_retention_destruction
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0029_org_settings_invites"
down_revision: str | None = "0028_retention_destruction"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
