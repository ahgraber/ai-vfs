"""Shared SQLAlchemy Core schema for the SQL metadata adapters.

A single :class:`~sqlalchemy.MetaData` and table set is shared by the SQLite
(``aiosqlite``) and PostgreSQL (``asyncpg``) adapters so both backends use one
schema definition and one CAS implementation.  This module declares tables only
(SQLAlchemy Core) — no ORM session, declarative base, or relationships.

JSON-bearing columns use a dialect variant: a portable JSON type that renders as
``TEXT`` on SQLite and ``JSONB`` on PostgreSQL.  Timestamps are stored as ISO-8601
``TEXT`` and booleans as integer flags so the at-rest representation is identical
across dialects.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.visitors import InternalTraversal


def json_type() -> sa.types.TypeEngine:
    """Portable JSON column type: ``TEXT``-backed JSON on SQLite, ``JSONB`` on PostgreSQL."""
    return sa.JSON().with_variant(JSONB(), "postgresql")


def like_escape(value: str) -> str:
    r"""Escape SQL LIKE special characters so the value is matched literally.

    Escapes ``\``, ``%``, and ``_`` (in that order) so callers can safely pass arbitrary
    path strings into a ``LIKE`` pattern without them acting as wildcards.  The returned
    value must be paired with an ``ESCAPE '\\'`` clause.

    Lives here rather than in an adapter so every module that builds a path ``LIKE``
    pattern — the adapters and the access-control predicate compiler — shares one
    definition; a second copy is how an unescaped pattern reaches a permission check.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class _PathStartsWith(sa.sql.expression.ColumnElement):
    """Case-sensitive, wildcard-free ``column`` starts-with ``prefix`` test.

    Both dialect patterns are carried as bound parameters in ``_traverse_internals`` so the
    statement cache keys on them and extracts their values per execution; only the one the
    dialect renders is sent.
    """

    type = sa.Boolean()
    inherit_cache = True
    # A comparison, like LIKE itself: without this SQLite renders ``... GLOB ? = 1``.
    _is_implicitly_boolean = True
    _traverse_internals = [
        ("column", InternalTraversal.dp_clauseelement),
        ("like_pattern", InternalTraversal.dp_clauseelement),
        ("glob_pattern", InternalTraversal.dp_clauseelement),
    ]

    def __init__(self, column: sa.sql.expression.ColumnElement, *, prefix: str) -> None:
        self.column = column
        self.like_pattern = sa.bindparam(None, like_escape(prefix) + "%", type_=sa.Text, unique=True)
        glob_escaped = "".join(f"[{char}]" if char in "*?[" else char for char in prefix)
        self.glob_pattern = sa.bindparam(None, glob_escaped + "*", type_=sa.Text, unique=True)


@compiles(_PathStartsWith)
def _compile_path_starts_with_like(element: _PathStartsWith, compiler: Any, **kw: Any) -> str:  # noqa: PLR0917
    column = compiler.process(element.column, **kw)
    return f"{column} LIKE {compiler.process(element.like_pattern, **kw)} ESCAPE '\\'"


@compiles(_PathStartsWith, "sqlite")
def _compile_path_starts_with_glob(element: _PathStartsWith, compiler: Any, **kw: Any) -> str:  # noqa: PLR0917
    return f"{compiler.process(element.column, **kw)} GLOB {compiler.process(element.glob_pattern, **kw)}"


class _DatabaseUtcIso(sa.sql.expression.ColumnElement):
    """The database server's current UTC time plus an offset, as ISO-8601 text."""

    type = sa.Text()
    inherit_cache = True
    _traverse_internals = [("offset_seconds", InternalTraversal.dp_clauseelement)]

    def __init__(self, offset: timedelta) -> None:
        self.offset_seconds = sa.bindparam(None, offset.total_seconds(), type_=sa.Float, unique=True)


@compiles(_DatabaseUtcIso)
def _compile_database_utc_iso_postgresql(element: _DatabaseUtcIso, compiler: Any, **kw: Any) -> str:  # noqa: PLR0917
    # clock_timestamp(), not now(): now() is frozen at transaction start, and the version
    # transaction's re-touch must record the time it actually ran.
    offset = compiler.process(element.offset_seconds, **kw)
    return (
        f"to_char((clock_timestamp() AT TIME ZONE 'UTC') + make_interval(secs => {offset}), "
        '\'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"\')'
    )


@compiles(_DatabaseUtcIso, "sqlite")
def _compile_database_utc_iso_sqlite(element: _DatabaseUtcIso, compiler: Any, **kw: Any) -> str:  # noqa: PLR0917
    offset = compiler.process(element.offset_seconds, **kw)
    return f"strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', printf('%+.6f seconds', {offset}))"


def database_utc_iso(offset: timedelta = timedelta(0)) -> sa.sql.expression.ColumnElement:
    """Return the database's current UTC time shifted by ``offset``, as ISO-8601 text.

    Coordination timestamps (blob registry touches, reclaim fences, GC leases) are written
    and compared with this expression rather than the application clock, so replicas whose
    host clocks drift still agree on whether a grace window has passed or a fence or lease
    has expired.  The text sorts chronologically against the ISO-8601 values these columns
    already hold.
    """
    return _DatabaseUtcIso(offset)


def path_startswith(column: sa.sql.expression.ColumnElement, *, prefix: str) -> sa.sql.expression.ColumnElement:
    """Return a predicate true when ``column`` begins with ``prefix``, byte for byte.

    Paths are case-sensitive, but SQLite's ``LIKE`` folds ASCII case, so ``/notes/%`` also
    matches ``/NOTES/``.  SQLite therefore compiles to ``GLOB`` (case-sensitive, and still
    index-eligible on the default ``BINARY`` collation) with ``*``, ``?`` and ``[`` bracketed
    to match literally; other dialects compile to an escaped ``LIKE``, which PostgreSQL
    evaluates case-sensitively and serves as a range on the ``COLLATE "C"`` path index.
    """
    return _PathStartsWith(column, prefix=prefix)


class _PathOrder(sa.sql.expression.ColumnElement):
    """A path column compared in byte order."""

    type = sa.Text()
    inherit_cache = True
    _traverse_internals = [("column", InternalTraversal.dp_clauseelement)]

    def __init__(self, column: sa.sql.expression.ColumnElement) -> None:
        self.column = column


@compiles(_PathOrder)
def _compile_path_order_collate_c(element: _PathOrder, compiler: Any, **kw: Any) -> str:  # noqa: PLR0917
    return f'{compiler.process(element.column, **kw)} COLLATE "C"'


@compiles(_PathOrder, "sqlite")
def _compile_path_order_sqlite(element: _PathOrder, compiler: Any, **kw: Any) -> str:  # noqa: PLR0917
    return compiler.process(element.column, **kw)


def path_order(column: sa.sql.expression.ColumnElement) -> sa.sql.expression.ColumnElement:
    """Return ``column`` as an expression that orders and compares paths byte for byte.

    Use it in every path ``ORDER BY`` and every path keyset predicate, so paging order is
    the same on every backend and every database locale.  PostgreSQL compiles to
    ``COLLATE "C"`` (served by the ``*_c`` path indexes); SQLite's default ``BINARY``
    collation already compares bytes, so the column is used unchanged.
    """
    return _PathOrder(column)


def _bool() -> sa.types.TypeEngine:
    """Boolean stored as a 0/1 integer flag without a CHECK constraint."""
    return sa.Boolean(create_constraint=False)


metadata = sa.MetaData()

namespaces = sa.Table(
    "namespaces",
    metadata,
    sa.Column("id", sa.Text, primary_key=True),
    sa.Column("display_name", sa.Text, nullable=False),
    sa.Column("created_at", sa.Text, nullable=False),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("retention_policy", sa.Text, nullable=True),
)

principals = sa.Table(
    "principals",
    metadata,
    sa.Column("id", sa.Text, primary_key=True),
    sa.Column("display_name", sa.Text, nullable=False),
    sa.Column("principal_type", sa.Text, nullable=False),
    sa.Column("created_at", sa.Text, nullable=False),
)

files = sa.Table(
    "files",
    metadata,
    sa.Column("id", sa.Text, primary_key=True),
    sa.Column("namespace_id", sa.Text, nullable=False),
    sa.Column("path", sa.Text, nullable=False),
    sa.Column("parent_path", sa.Text, nullable=False),
    sa.Column("former_path", sa.Text, nullable=True),
    sa.Column("current_version_id", sa.Text, nullable=False),
    sa.Column("current_version_number", sa.Integer, nullable=False),
    sa.Column("created_at", sa.Text, nullable=False),
    sa.Column("updated_at", sa.Text, nullable=False),
    sa.Column("is_deleted", _bool(), nullable=False, default=False),
    sa.UniqueConstraint("namespace_id", "path"),
)

versions = sa.Table(
    "versions",
    metadata,
    sa.Column("id", sa.Text, primary_key=True),
    sa.Column("file_id", sa.Text, nullable=False),
    sa.Column("namespace_id", sa.Text, nullable=False),
    sa.Column("version_number", sa.Integer, nullable=False),
    sa.Column("content_hash", sa.Text, nullable=False),
    sa.Column("size", sa.Integer, nullable=False),
    sa.Column("created_at", sa.Text, nullable=False),
    sa.Column("created_by", sa.Text, nullable=False),
    sa.Column("is_tombstone", _bool(), nullable=False, default=False),
    sa.Column("search_meta", json_type(), nullable=False, default=dict),
    sa.Column("parent_version_id", sa.Text, nullable=True),
    sa.UniqueConstraint("file_id", "version_number"),
)

permissions = sa.Table(
    "permissions",
    metadata,
    sa.Column("id", sa.Text, primary_key=True),
    sa.Column("principal_id", sa.Text, nullable=False),
    sa.Column("namespace_id", sa.Text, nullable=False),
    sa.Column("path_prefix", sa.Text, nullable=False),
    sa.Column("operations", json_type(), nullable=False),
    sa.Column("created_at", sa.Text, nullable=False),
    sa.UniqueConstraint("principal_id", "namespace_id", "path_prefix"),
)

audit_events = sa.Table(
    "audit_events",
    metadata,
    sa.Column("event_id", sa.Text, primary_key=True),
    sa.Column("timestamp", sa.Text, nullable=False),
    sa.Column("namespace_id", sa.Text, nullable=False),
    sa.Column("principal_id", sa.Text, nullable=False),
    sa.Column("operation", sa.Text, nullable=False),
    sa.Column("path", sa.Text, nullable=True),
    sa.Column("version_id", sa.Text, nullable=True),
    sa.Column("detail", json_type(), nullable=False, default=dict),
    sa.Column("trace_id", sa.Text, nullable=True),
)

names = sa.Table(
    "names",
    metadata,
    sa.Column("entity_type", sa.Text, nullable=False),
    sa.Column("entity_id", sa.Text, nullable=False),
    sa.Column("display_name", sa.Text, nullable=False),
    sa.PrimaryKeyConstraint("entity_type", "entity_id"),
    sa.UniqueConstraint("entity_type", "display_name"),
)

sa.Index("idx_files_ns_parent", files.c.namespace_id, files.c.parent_path)
sa.Index("idx_versions_file", versions.c.file_id, versions.c.version_number.desc())
sa.Index("idx_permissions_principal", permissions.c.principal_id, permissions.c.namespace_id)
sa.Index("idx_audit_ns_time", audit_events.c.namespace_id, audit_events.c.timestamp.desc())
sa.Index("idx_versions_hash", versions.c.content_hash)

blobs = sa.Table(
    "blobs",
    metadata,
    sa.Column("content_hash", sa.Text, primary_key=True),
    sa.Column("first_seen_at", sa.Text, nullable=False),
    sa.Column("last_touched_at", sa.Text, nullable=False),
    sa.Column("reclaim_owner", sa.Text, nullable=True),
    sa.Column("reclaim_expires_at", sa.Text, nullable=True),
)

gc_leases = sa.Table(
    "gc_leases",
    metadata,
    sa.Column("name", sa.Text, primary_key=True),
    sa.Column("owner", sa.Text, nullable=False),
    sa.Column("expires_at", sa.Text, nullable=False),
)

gc_progress = sa.Table(
    "gc_progress",
    metadata,
    sa.Column("name", sa.Text, primary_key=True),
    sa.Column("cursor", sa.Text, nullable=True),
)

reindex_progress = sa.Table(
    "reindex_progress",
    metadata,
    sa.Column("key", sa.Text, primary_key=True),
    sa.Column("cursor", sa.Text, nullable=True),
)

index_profiles = sa.Table(
    "index_profiles",
    metadata,
    sa.Column("provider_key", sa.Text, primary_key=True),
    sa.Column("serving_params_hash", sa.Text, nullable=False),
    sa.Column("accepted_params_hashes", json_type(), nullable=False, default=list),
)

# --- Native full-text search index ---
#
# CONFIDENTIALITY: this table stores decoded file content (raw
# text), making the metadata database content-bearing at the same sensitivity tier as the
# blob store.  Protect accordingly: encryption at rest, least-privilege DB roles, restricted
# backups/replicas/analytics access.  Text artifacts are content-addressed and therefore
# shared across namespaces at rest (like blobs); namespace isolation is enforced at the
# query boundary only.  GC MUST delete text artifacts when their content is reclaimed
# (retention/erasure compliance).

search_text_artifacts = sa.Table(
    "search_text_artifacts",
    metadata,
    sa.Column("provider_key", sa.Text, nullable=False),
    sa.Column("params_hash", sa.Text, nullable=False),
    sa.Column("content_hash", sa.Text, nullable=False),
    sa.Column("raw_text", sa.Text, nullable=False),  # decoded file content; content-bearing
    sa.Column("status", sa.Text, nullable=False),  # "ready" | "failed" | "unsupported"
    sa.Column("created_at", sa.Text, nullable=False),
    sa.PrimaryKeyConstraint("provider_key", "params_hash", "content_hash"),
)
# GC orphan check by content_hash (join with blob-GC pass)
sa.Index("idx_sta_content_hash", search_text_artifacts.c.content_hash)
# Retired-params_hash profile sweep
sa.Index("idx_sta_params_hash", search_text_artifacts.c.params_hash)
