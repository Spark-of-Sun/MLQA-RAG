"""Execute db/migrations/0032_membership_transitions.sql (hand-written: the membership status history read by the
admin drawer, task 23.4).

Revision ID: 0032_membership_transitions
Revises: 0031_account_authenticators
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0032_membership_transitions"
down_revision: str | None = "0031_account_authenticators"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
