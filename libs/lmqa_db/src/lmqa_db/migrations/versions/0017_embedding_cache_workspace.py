"""Execute db/migrations/0017_embedding_cache_workspace.sql (the file is the source of truth; see its header).

Revision ID: 0017_embedding_cache_workspace
Revises: 0016_chunk_model
"""

from __future__ import annotations

from alembic import op

from lmqa_db.migrations import sql_file

revision = "0017_embedding_cache_workspace"
down_revision: str | None = "0016_chunk_model"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sql_file(revision))


def downgrade() -> None:
    raise NotImplementedError("forward-only: restore from backup (blueprint 18)")
