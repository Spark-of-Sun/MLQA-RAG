"""Execute db/migrations/0031_account_authenticators.sql (hand-written: authenticator counts synced read-only from
the Auth0 Management API, task 23.3).

Revision ID: 0031_account_authenticators
Revises: 0030_co_owner
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0031_account_authenticators"
down_revision: str | None = "0030_co_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
