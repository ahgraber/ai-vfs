"""add PostgreSQL byte-order path indexes

Revision ID: 0006_byte_order_path_indexes
Revises: 0005_postgres_indexes
Create Date: 2026-09-25

Path order and path keysets compare with ``COLLATE "C"`` so paging is byte order whatever
the database's locale.  An index on the default collation cannot serve those comparisons,
so these indexes keep ordered listing and keyset seeks index-served.

A ``COLLATE "C"`` btree also serves ``LIKE 'prefix%'`` as an index range, so the
``text_pattern_ops`` index from ``0005`` is redundant and is dropped.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0006_byte_order_path_indexes"
down_revision: str | None = "0005_postgres_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.execute(sa.text('CREATE INDEX idx_files_ns_path_c ON files (namespace_id, path COLLATE "C")'))
    bind.execute(
        sa.text('CREATE INDEX idx_files_ns_parent_path_c ON files (namespace_id, parent_path, path COLLATE "C")')
    )
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_files_ns_path_pattern"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.execute(sa.text("CREATE INDEX idx_files_ns_path_pattern ON files (namespace_id, path text_pattern_ops)"))
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_files_ns_parent_path_c"))
    bind.execute(sa.text("DROP INDEX IF EXISTS idx_files_ns_path_c"))
