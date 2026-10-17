"""add PostgreSQL byte-order path indexes

Revision ID: 0006_byte_order_path_indexes
Revises: 0005_postgres_indexes
Create Date: 2026-09-25

Path order and path keysets compare with ``COLLATE "C"`` so paging is byte order whatever
the database's locale.  An index on the default collation cannot serve those comparisons,
so ordered listing and keyset seeks need indexes on the "C" collation.

On PostgreSQL, the upgrade adds ``idx_files_ns_path_c`` on ``(namespace_id, path COLLATE "C")`` and
``idx_files_ns_parent_path_c`` on ``(namespace_id, parent_path, path COLLATE "C")``.
A ``COLLATE "C"`` btree also serves ``LIKE 'prefix%'`` as an index range, so the upgrade drops the
``text_pattern_ops`` index ``idx_files_ns_path_pattern`` from ``0005``.
On SQLite, the migration does nothing.

The index builds are plain ``CREATE INDEX``, which blocks writes to ``files`` until each build finishes.
On a large database, run the upgrade in a maintenance window.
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
