"""add PostgreSQL path and full-text indexes

Revision ID: 0005_postgres_indexes
Revises: 0004_gc_and_index_tables
Create Date: 2026-09-19

On PostgreSQL, adds ``idx_files_ns_path_pattern`` (a ``text_pattern_ops`` index on ``files``
``(namespace_id, path)``) and ``idx_sta_fulltext_simple`` (a GIN index on
``to_tsvector('simple', raw_text)`` of ``search_text_artifacts``).
On SQLite, the migration does nothing.

The index builds are plain ``CREATE INDEX``, which blocks writes to the table until each build finishes.
On a large database, run the upgrade in a maintenance window.
Migration ``0006`` drops ``idx_files_ns_path_pattern``.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0005_postgres_indexes"
down_revision: str | None = "0004_gc_and_index_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.execute(sa.text("CREATE INDEX idx_files_ns_path_pattern ON files (namespace_id, path text_pattern_ops)"))
    bind.execute(
        sa.text(
            "CREATE INDEX idx_sta_fulltext_simple ON search_text_artifacts USING gin(to_tsvector('simple', raw_text))"
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_sta_fulltext_simple"))
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_files_ns_path_pattern"))
