"""add GC and index-profile coordination tables

Revision ID: 0004_gc_and_index_tables
Revises: 0003_file_identity
Create Date: 2026-09-19

Adds the tables for garbage collection and index profiles: ``blobs``, ``gc_leases``, ``gc_progress``,
``reindex_progress``, and ``index_profiles``.
The upgrade also fills ``blobs`` with one row per distinct non-empty ``content_hash`` in ``versions``,
and seeds ``index_profiles`` with one row for ``vfs.sqlite_fts5`` and one for ``vfs.postgres_fts``.
Each seeded row has no accepted hashes.
Its ``serving_params_hash`` is the value the SQLite or PostgreSQL store computed when this migration was
written (``_FTS5_PARAMS_HASH`` and ``_PG_PARAMS_HASH``), as a fixed snapshot.

The ``blobs`` backfill scans all of ``versions``, so it takes time proportional to that table.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0004_gc_and_index_tables"
down_revision: str | None = "0003_file_identity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "blobs",
        sa.Column("content_hash", sa.Text, primary_key=True),
        sa.Column("first_seen_at", sa.Text, nullable=False),
        sa.Column("last_touched_at", sa.Text, nullable=False),
        sa.Column("reclaim_owner", sa.Text, nullable=True),
        sa.Column("reclaim_expires_at", sa.Text, nullable=True),
    )
    op.create_table(
        "gc_leases",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("owner", sa.Text, nullable=False),
        sa.Column("expires_at", sa.Text, nullable=False),
    )
    op.create_table(
        "gc_progress",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("cursor", sa.Text, nullable=True),
    )
    op.create_table(
        "reindex_progress",
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("cursor", sa.Text, nullable=True),
    )
    op.create_table(
        "index_profiles",
        sa.Column("provider_key", sa.Text, primary_key=True),
        sa.Column("serving_params_hash", sa.Text, nullable=False),
        sa.Column("accepted_params_hashes", _json(), nullable=False),
    )

    bind = op.get_bind()
    bind.execute(
        sa.text(
            "INSERT INTO blobs (content_hash, first_seen_at, last_touched_at) "
            "SELECT DISTINCT content_hash, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
            "FROM versions WHERE content_hash <> ''"
        )
    )
    profiles = (
        ("vfs.sqlite_fts5", "2c7b6da619d5404f"),
        ("vfs.postgres_fts", "2decf778355a69e3"),
    )
    for provider_key, params_hash in profiles:
        bind.execute(
            sa.text(
                "INSERT INTO index_profiles "
                "(provider_key, serving_params_hash, accepted_params_hashes) "
                "VALUES (:provider_key, :params_hash, :accepted)"
            ),
            {"provider_key": provider_key, "params_hash": params_hash, "accepted": "[]"},
        )


def downgrade() -> None:
    op.drop_table("index_profiles")
    op.drop_table("reindex_progress")
    op.drop_table("gc_progress")
    op.drop_table("gc_leases")
    op.drop_table("blobs")
