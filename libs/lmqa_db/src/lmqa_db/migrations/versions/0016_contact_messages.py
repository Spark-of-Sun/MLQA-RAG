"""Execute db/migrations/0016_contact_messages.sql: messages from the website's contact form.

Revision ID: 0016_contact_messages
Revises: 0015_audit_chains
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0016_contact_messages"
down_revision: str | None = "0015_audit_chains"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
