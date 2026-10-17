"""key versions by stable file identity

Revision ID: 0003_file_identity
Revises: 0002_search_text_artifacts
Create Date: 2026-09-19

Gives each file a stable ``id`` and keys ``versions`` by ``file_id`` instead of ``(namespace_id, file_path)``.
The upgrade adds ``files.id``, ``files.parent_path``, ``files.former_path``, and ``versions.file_id``,
assigns every existing file a new ULID, and fills ``parent_path`` from the path.
It then rebuilds ``files`` (primary key ``id``, unique ``(namespace_id, path)``) and ``versions`` (unique
``(file_id, version_number)``), drops ``versions.file_path``, and creates the new indexes.

Operator caveats: the upgrade copies every row of both tables into new tables and issues two UPDATE
statements per file, so it takes time proportional to table size.
It drops and replaces both tables, and holds an exclusive lock on both until it finishes.
The downgrade rebuilds the old layout and discards ``parent_path``, ``former_path``, and the file ids.
It also drops any ``versions`` row that has no matching ``files`` row, because it joins the two tables.
"""

from __future__ import annotations

from collections.abc import Sequence
import posixpath

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from ulid import ULID

revision: str = "0003_file_identity"
down_revision: str | None = "0002_search_text_artifacts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(JSONB(), "postgresql")


def _bool() -> sa.types.TypeEngine:
    return sa.Boolean(create_constraint=False)


def upgrade() -> None:
    op.add_column("files", sa.Column("id", sa.Text, nullable=True))
    op.add_column("files", sa.Column("parent_path", sa.Text, nullable=True))
    op.add_column("files", sa.Column("former_path", sa.Text, nullable=True))
    op.add_column("versions", sa.Column("file_id", sa.Text, nullable=True))

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT namespace_id, path FROM files ORDER BY namespace_id, path")).mappings()
    for row in rows:
        file_id = str(ULID())
        bind.execute(
            sa.text(
                "UPDATE files SET id = :file_id, parent_path = :parent_path "
                "WHERE namespace_id = :namespace_id AND path = :path"
            ),
            {
                "file_id": file_id,
                "parent_path": posixpath.dirname(row["path"]),
                "namespace_id": row["namespace_id"],
                "path": row["path"],
            },
        )
        bind.execute(
            sa.text("UPDATE versions SET file_id = :file_id WHERE namespace_id = :namespace_id AND file_path = :path"),
            {"file_id": file_id, "namespace_id": row["namespace_id"], "path": row["path"]},
        )

    op.create_table(
        "_files_0003",
        sa.Column("id", sa.Text, nullable=False),
        sa.Column("namespace_id", sa.Text, nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("parent_path", sa.Text, nullable=False),
        sa.Column("former_path", sa.Text, nullable=True),
        sa.Column("current_version_id", sa.Text, nullable=False),
        sa.Column("current_version_number", sa.Integer, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("updated_at", sa.Text, nullable=False),
        sa.Column("is_deleted", _bool(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("namespace_id", "path"),
    )
    bind.execute(
        sa.text(
            "INSERT INTO _files_0003 "
            "(id, namespace_id, path, parent_path, former_path, current_version_id, "
            "current_version_number, created_at, updated_at, is_deleted) "
            "SELECT id, namespace_id, path, parent_path, former_path, current_version_id, "
            "current_version_number, created_at, updated_at, is_deleted FROM files"
        )
    )

    op.create_table(
        "_versions_0003",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("file_id", sa.Text, nullable=False),
        sa.Column("namespace_id", sa.Text, nullable=False),
        sa.Column("version_number", sa.Integer, nullable=False),
        sa.Column("content_hash", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("is_tombstone", _bool(), nullable=False),
        sa.Column("search_meta", _json(), nullable=False),
        sa.Column("parent_version_id", sa.Text, nullable=True),
        sa.UniqueConstraint("file_id", "version_number"),
    )
    bind.execute(
        sa.text(
            "INSERT INTO _versions_0003 "
            "(id, file_id, namespace_id, version_number, content_hash, size, created_at, created_by, "
            "is_tombstone, search_meta, parent_version_id) "
            "SELECT id, file_id, namespace_id, version_number, content_hash, size, created_at, created_by, "
            "is_tombstone, search_meta, parent_version_id FROM versions"
        )
    )

    op.drop_table("versions")
    op.drop_table("files")
    op.rename_table("_files_0003", "files")
    op.rename_table("_versions_0003", "versions")
    op.create_index("idx_files_ns_parent", "files", ["namespace_id", "parent_path"])
    op.create_index("idx_versions_file", "versions", ["file_id", sa.text("version_number DESC")])
    op.create_index("idx_versions_hash", "versions", ["content_hash"])


def downgrade() -> None:
    bind = op.get_bind()
    op.create_table(
        "_files_0002",
        sa.Column("namespace_id", sa.Text, nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("current_version_id", sa.Text, nullable=False),
        sa.Column("current_version_number", sa.Integer, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("updated_at", sa.Text, nullable=False),
        sa.Column("is_deleted", _bool(), nullable=False),
        sa.PrimaryKeyConstraint("namespace_id", "path"),
    )
    bind.execute(
        sa.text(
            "INSERT INTO _files_0002 "
            "(namespace_id, path, current_version_id, current_version_number, created_at, updated_at, is_deleted) "
            "SELECT namespace_id, path, current_version_id, current_version_number, created_at, updated_at, is_deleted "
            "FROM files"
        )
    )
    op.create_table(
        "_versions_0002",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("file_path", sa.Text, nullable=False),
        sa.Column("namespace_id", sa.Text, nullable=False),
        sa.Column("version_number", sa.Integer, nullable=False),
        sa.Column("content_hash", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("is_tombstone", _bool(), nullable=False),
        sa.Column("search_meta", _json(), nullable=False),
        sa.Column("parent_version_id", sa.Text, nullable=True),
        sa.UniqueConstraint("namespace_id", "file_path", "version_number"),
    )
    bind.execute(
        sa.text(
            "INSERT INTO _versions_0002 "
            "(id, file_path, namespace_id, version_number, content_hash, size, created_at, created_by, "
            "is_tombstone, search_meta, parent_version_id) "
            "SELECT v.id, f.path, v.namespace_id, v.version_number, v.content_hash, v.size, v.created_at, "
            "v.created_by, v.is_tombstone, v.search_meta, v.parent_version_id "
            "FROM versions v JOIN files f ON f.id = v.file_id"
        )
    )
    op.drop_table("versions")
    op.drop_table("files")
    op.rename_table("_files_0002", "files")
    op.rename_table("_versions_0002", "versions")
    op.create_index(
        "idx_versions_ns_path",
        "versions",
        ["namespace_id", "file_path", sa.text("version_number DESC")],
    )
    op.create_index("idx_versions_hash", "versions", ["content_hash"])
