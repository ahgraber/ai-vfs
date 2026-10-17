"""add search_text_artifacts table

Revision ID: 0002_search_text_artifacts
Revises: 0001_initial_schema
Create Date: 2026-06-09

Adds the content-addressed ``search_text_artifacts`` table, which holds the decoded text that native text
search indexes.

``search_text_artifacts`` stores decoded file content, so the metadata database holds content at the
sensitivity of the blob store.
Protect it accordingly.

On PostgreSQL, the upgrade runs ``CREATE EXTENSION IF NOT EXISTS pg_trgm``, so the migrating role must be
allowed to create extensions.
It then builds a GIN index with ``gin_trgm_ops`` on ``raw_text`` for the ``LIKE '%literal%'`` prefilter of
regex queries.
The table is new, so the index build does not block writes.
Full-text ranking computes ``to_tsvector()`` at query time; the table has no stored tsvector column.

On SQLite, the migration creates no full-text index.
``SQLiteMetadataStore.initialize()`` creates the FTS5 virtual tables, because ``tokenize='trigram'`` needs
SQLite 3.34 or later and creating them here would break older environments that use the migration only for
schema setup.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0002_search_text_artifacts"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "search_text_artifacts",
        sa.Column("provider_key", sa.Text, nullable=False),
        sa.Column("params_hash", sa.Text, nullable=False),
        sa.Column("content_hash", sa.Text, nullable=False),
        sa.Column("raw_text", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint("provider_key", "params_hash", "content_hash"),
    )
    op.create_index("idx_sta_content_hash", "search_text_artifacts", ["content_hash"])
    op.create_index("idx_sta_params_hash", "search_text_artifacts", ["params_hash"])

    # Postgres-only: enable pg_trgm and create a GIN index for accelerated regex queries.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        bind.execute(sa.text("CREATE INDEX idx_sta_trgm ON search_text_artifacts USING gin(raw_text gin_trgm_ops)"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("DROP INDEX IF EXISTS idx_sta_trgm"))
    op.drop_index("idx_sta_params_hash", table_name="search_text_artifacts")
    op.drop_index("idx_sta_content_hash", table_name="search_text_artifacts")
    op.drop_table("search_text_artifacts")
