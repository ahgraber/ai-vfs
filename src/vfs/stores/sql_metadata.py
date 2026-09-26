"""Shared SQL metadata store on the SQLAlchemy Core schema.

:class:`BaseSqlMetadataStore` holds every dialect-agnostic part of the SQL adapters:
connection lifecycle, all file/version/permission/audit/name CRUD, compare-and-swap,
GC queries, entity persistence, and transaction handling.  Concrete adapters
(:class:`~vfs.stores.sqlite_metadata.SQLiteMetadataStore`,
:class:`~vfs.stores.postgres_metadata.PostgresMetadataStore`) supply only the dialect
hooks: how to build the engine, which ``insert`` construct implements ``ON CONFLICT``,
and an optional post-connect step.

The single shared schema (``vfs.stores.schema``) and the single CAS implementation here
are the point of the SQLAlchemy-Core decision in the Phase 2 design: SQLite and PostgreSQL
share one schema and one concurrency-control path rather than two divergent ones.
"""

from __future__ import annotations

import abc
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import json
import posixpath
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Mapping, Sequence

import sqlalchemy as sa
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from ulid import ULID

from vfs.access.evaluate import allowed
from vfs.access.predicate import sql_visible_predicate
from vfs.errors import ConflictError, DestinationExistsError, VersionCollisionError
from vfs.models import (
    AuditEvent,
    DirectoryEntry,
    FileMeta,
    Namespace,
    Permission,
    Principal,
    RetentionPolicy,
    SearchArtifact,
    VersionMeta,
)
from vfs.stores._gc_cursor import (
    format_file_gc_cursor,
    format_version_gc_cursor,
    parse_file_gc_cursor,
    parse_version_gc_cursor,
)
from vfs.stores.schema import (
    audit_events,
    blobs,
    database_utc_iso,
    files,
    gc_leases,
    gc_progress,
    index_profiles,
    metadata,
    names,
    namespaces,
    path_order,
    path_startswith,
    permissions,
    principals,
    reindex_progress,
    versions,
)

_ConnectionBinding = tuple[asyncio.Task[Any], "BaseSqlMetadataStore", AsyncConnection]

#: Rows per statement when ``iter_versions_for_gc`` pages through one file's history.
_GC_VERSION_PAGE_SIZE = 1000


# Context is copied into child tasks, so consumers must also compare the owning task before
# reusing a bound connection. A child task gets its own pooled connection. The binding also
# names its store: one task may hold transactions on several stores, and a call to one store
# must never run on another store's connection.
_connection_binding: ContextVar[_ConnectionBinding | None] = ContextVar("aivfs_sql_connection_binding", default=None)


def _require_canonical(path: str) -> None:
    """Raise ValueError if path is not absolute or not canonical (no '..' / '.' / '//')."""
    if not path.startswith("/"):
        raise ValueError(f"path_prefix must be absolute, got {path!r}")
    check = path[:-1] if (path.endswith("/") and path != "/") else path
    if check != posixpath.normpath(check):
        raise ValueError(f"path_prefix must be canonical (no '..' or '.' segments, no repeated slashes); got {path!r}")


def _fence_released() -> Any:
    """Return the predicate "no live reclaim fence holds this blob row", on the database clock."""
    return sa.or_(
        blobs.c.reclaim_owner.is_(None),
        blobs.c.reclaim_expires_at.is_(None),
        blobs.c.reclaim_expires_at <= database_utc_iso(),
    )


def _scope_is_trash(scope: str) -> bool:
    """Return whether ``scope`` is the trash prefix or below it, where trash entries are listed."""
    return scope == "/.trash" or scope.startswith("/.trash/")


def _parent_key(directory: str) -> str:
    """Return the stored ``parent_path`` key for a directory: ``/src/`` and ``/src`` give ``/src``."""
    return directory.rstrip("/") or "/"


def _current_version_of_file() -> Any:
    """Return the join condition "this version is its file's current version".

    Joining through ``files.id = versions.file_id`` as well as the current-version pointer
    lets a query that starts from a few versions (found by content hash) reach their files
    through the primary key, instead of scanning every file in scope.  On PostgreSQL this
    keeps the native search candidate queries and the occurrence expansion bounded by the
    candidates rather than by the scope.
    """
    return sa.and_(files.c.id == versions.c.file_id, files.c.current_version_id == versions.c.id)


def _prefixed_version_columns() -> list[Any]:
    """Return every ``versions`` column labeled ``v_<name>``, for queries that also select ``files``."""
    return [column.label(f"v_{column.name}") for column in versions.c]


def _permission_path() -> Any:
    """Return the per-row path that read visibility is evaluated against.

    A trash entry is governed by the path it owned before displacement; every other row,
    and a trash row with no recorded former path, by its own path.
    """
    return sa.case(
        (
            sa.and_(path_startswith(files.c.path, "/.trash/"), files.c.former_path.is_not(None)),
            files.c.former_path,
        ),
        else_=files.c.path,
    )


class BaseSqlMetadataStore(abc.ABC):
    """Dialect-agnostic MetadataStore backed by SQLAlchemy Core.

    Each operation checks out a connection from the engine pool. Explicit transactions bind
    one connection to the current task so nested store calls share the same commit boundary.
    """

    def __init__(self) -> None:
        self._engine: AsyncEngine | None = None
        self._last_connection: AsyncConnection | None = None

    # --- Dialect hooks (subclass responsibilities) ---

    @abc.abstractmethod
    def _create_engine(self) -> AsyncEngine:
        """Return the dialect-specific async engine."""

    @property
    @abc.abstractmethod
    def _dialect_insert(self) -> Callable[..., Any]:
        """Return the dialect ``insert`` construct exposing ``on_conflict_do_update``.

        For SQLite this is :func:`sqlalchemy.dialects.sqlite.insert`; for PostgreSQL it is
        :func:`sqlalchemy.dialects.postgresql.insert`.
        """

    async def _post_connect(self, conn: AsyncConnection) -> None:  # noqa: B027 — intentional no-op default
        """Run dialect-specific setup on a freshly opened connection (default: no-op)."""

    # --- Lifecycle ---

    async def initialize(self) -> None:
        """Create the engine and initialize the SQLite development schema.

        ``metadata.create_all`` keeps the store self-contained for tests and the
        default profile; production schema evolution is owned by the Alembic migrations.
        """
        self._engine = self._create_engine()
        async with self._engine.begin() as conn:
            await self._post_connect(conn)
            await conn.run_sync(metadata.create_all)
            self._last_connection = conn

    async def close(self) -> None:
        """Dispose the connection pool."""
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
        self._last_connection = None

    @property
    def _db(self) -> AsyncConnection:
        binding = _connection_binding.get()
        current = asyncio.current_task()
        if binding is not None and binding[0] is current and binding[1] is self:
            return binding[2]
        if self._last_connection is not None and self._last_connection.closed:
            # Compatibility for callers that only inspect transaction state outside an
            # operation. Executing against this closed connection still fails normally.
            return self._last_connection
        raise RuntimeError("no SQL connection is bound to the current operation")

    # --- Internal helpers ---

    @asynccontextmanager
    async def _operation(self) -> AsyncIterator[None]:
        """Bind one pooled transaction to the current operation or reuse its task transaction."""
        binding = _connection_binding.get()
        current = asyncio.current_task()
        if binding is not None and binding[0] is current and binding[1] is self:
            yield
            return
        if self._engine is None:
            raise RuntimeError(f"{type(self).__name__} is not initialized; call initialize() first")
        async with self._engine.begin() as conn:
            token = _connection_binding.set((current, self, conn))
            try:
                yield
            finally:
                self._last_connection = conn
                _connection_binding.reset(token)

    def _upsert(
        self,
        table: sa.Table,
        values: Mapping[str, Any],
        *,
        index_elements: Sequence[str],
        set_: Sequence[str],
    ) -> sa.sql.dml.Insert:
        """Build a dialect-agnostic ``INSERT ... ON CONFLICT DO UPDATE`` statement.

        ``index_elements`` names the conflict-target columns; ``set_`` names the columns
        to overwrite with the proposed (``excluded``) values on conflict.
        """
        stmt = self._dialect_insert(table).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=list(index_elements),
            set_={col: getattr(stmt.excluded, col) for col in set_},
        )
        return stmt

    async def _execute_fetchall(self, sql: str, params: tuple = ()) -> Sequence[sa.Row]:
        async with self._operation():
            result = await self._db.exec_driver_sql(sql, params)
            return result.fetchall()

    async def _execute_fetchone(self, sql: str, params: tuple = ()) -> sa.Row | None:
        async with self._operation():
            result = await self._db.exec_driver_sql(sql, params)
            return result.fetchone()

    # --- File operations ---

    async def put_file(self, file_meta: FileMeta) -> None:
        """Insert or replace a file record.

        The update on a path conflict applies only when the path's owner is this same file,
        in the one statement, so a concurrent creator that read the path as free is refused
        instead of overwriting the winner's row.
        """
        statement = self._dialect_insert(files).values(
            id=file_meta.id,
            namespace_id=file_meta.namespace_id,
            path=file_meta.path,
            parent_path=posixpath.dirname(file_meta.path),
            former_path=file_meta.former_path,
            current_version_id=file_meta.current_version_id,
            current_version_number=file_meta.current_version_number,
            created_at=file_meta.created_at.isoformat(),
            updated_at=file_meta.updated_at.isoformat(),
            is_deleted=file_meta.is_deleted,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["namespace_id", "path"],
            set_={
                column: getattr(statement.excluded, column)
                for column in (
                    "current_version_id",
                    "current_version_number",
                    "updated_at",
                    "is_deleted",
                    "former_path",
                )
            },
            where=files.c.id == statement.excluded.id,
        )
        async with self._operation():
            result = await self._db.execute(statement)
        if result.rowcount == 0:
            raise DestinationExistsError(f"path is owned by another file: {file_meta.namespace_id}:{file_meta.path}")

    async def get_file(self, namespace_id: str, path: str) -> FileMeta | None:
        """Return the file record for namespace_id/path, or None if absent."""
        async with self._operation():
            row = (
                await self._db.execute(select(files).where(files.c.namespace_id == namespace_id, files.c.path == path))
            ).first()
        if row is None:
            return None
        return self._row_to_file(row)

    async def get_file_by_id(self, file_id: str) -> FileMeta | None:
        """Return a file by its stable identity, including tombstoned files."""
        async with self._operation():
            row = (await self._db.execute(select(files).where(files.c.id == file_id))).first()
        return None if row is None else self._row_to_file(row)

    async def lock_files_for_update(self, file_ids: list[str]) -> list[FileMeta]:
        """Lock files in stable identity order for a relational move transaction."""
        if not file_ids:
            return []
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(files).where(files.c.id.in_(file_ids)).order_by(files.c.id).with_for_update()
                )
            ).fetchall()
        return [self._row_to_file(row) for row in rows]

    async def delete_file(self, namespace_id: str, path: str) -> None:
        """Hard-delete the file record (use put_version with is_tombstone for soft delete)."""
        async with self._operation():
            await self._db.execute(delete(files).where(files.c.namespace_id == namespace_id, files.c.path == path))

    async def rename_file(self, file_id: str, src_path: str, dst_path: str) -> None:
        """Move one file with a compare-and-swap on its observed source path."""
        async with self._operation():
            try:
                result = await self._db.execute(
                    update(files)
                    .where(files.c.id == file_id, files.c.path == src_path)
                    .values(path=dst_path, parent_path=posixpath.dirname(dst_path))
                )
            except sa.exc.IntegrityError as exc:
                raise DestinationExistsError(f"destination is already owned: {dst_path}") from exc
            if result.rowcount == 0:
                raise ConflictError(f"rename source changed for file {file_id}")

    async def rename_prefix(self, namespace_id: str, src_prefix: str, dst_prefix: str) -> list[tuple[str, str, str]]:
        """Rename every live file below a prefix inside the caller's transaction."""
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(files.c.id, files.c.path)
                    .where(
                        files.c.namespace_id == namespace_id,
                        path_startswith(files.c.path, src_prefix),
                        files.c.is_deleted == False,  # noqa: E712
                    )
                    .order_by(path_order(files.c.path))
                )
            ).fetchall()
            moved = [(row.id, row.path, dst_prefix + row.path[len(src_prefix) :]) for row in rows]
            destinations = {dst for _, _, dst in moved}
            if destinations:
                occupied = (
                    await self._db.execute(
                        select(files.c.path).where(
                            files.c.namespace_id == namespace_id,
                            files.c.path.in_(destinations),
                            files.c.id.not_in([file_id for file_id, _, _ in moved]),
                        )
                    )
                ).first()
                if occupied is not None:
                    raise DestinationExistsError(f"destination is already owned: {occupied.path}")
            for file_id, src, dst in moved:
                await self.rename_file(file_id, src, dst)
            return moved

    async def displace_to_trash(self, file_id: str) -> FileMeta:
        """Move an existing owner to its identity-scoped trash path."""
        async with self._operation():
            row = (await self._db.execute(select(files).where(files.c.id == file_id))).first()
            if row is None:
                raise ConflictError(f"file identity {file_id!r} does not exist")
            trash_path = f"/.trash/{file_id}/{posixpath.basename(row.path)}"
            await self._db.execute(
                update(files)
                .where(files.c.id == file_id, files.c.path == row.path)
                .values(
                    path=trash_path,
                    parent_path=posixpath.dirname(trash_path),
                    former_path=row.path,
                )
            )
            displaced = (await self._db.execute(select(files).where(files.c.id == file_id))).first()
        return self._row_to_file(displaced)

    async def restore_from_trash(self, file_id: str, src_path: str, dst_path: str) -> None:
        """Restore a displaced file from its observed trash path and clear its former path."""
        async with self._operation():
            await self.rename_file(file_id, src_path, dst_path)
            await self._db.execute(update(files).where(files.c.id == file_id).values(former_path=None))

    async def list_dir(
        self,
        namespace_id: str,
        path_prefix: str,
        *,
        recursive: bool = False,
        after: str | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta], bool]:
        """Return up to ``limit`` live files after path ``after`` in byte order, and whether more follow."""
        scope_is_trash = path_prefix == "/.trash" or path_prefix.startswith("/.trash/")
        predicates: list[Any] = [
            files.c.namespace_id == namespace_id,
            files.c.is_deleted == False,  # noqa: E712 — SQL boolean comparison
        ]
        if recursive:
            predicates.append(path_startswith(files.c.path, path_prefix))
        else:
            predicates.append(files.c.parent_path == _parent_key(path_prefix))
        if not include_trash and not scope_is_trash:
            predicates.append(sa.not_(path_startswith(files.c.path, "/.trash/")))
        if read_rules is not None:
            predicates.append(sql_visible_predicate(read_rules, _permission_path()))
        if after is not None:
            predicates.append(path_order(files.c.path) > after)
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(files).where(*predicates).order_by(path_order(files.c.path)).limit(limit + 1)
                )
            ).fetchall()
        return [self._row_to_file(row) for row in rows[:limit]], len(rows) > limit

    async def list_children(
        self,
        namespace_id: str,
        path_prefix: str,
        *,
        after: tuple[str, bool] | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta | DirectoryEntry], bool]:
        """Return direct files and child directories of ``path_prefix`` by name, file first on a tie."""
        prefix = path_prefix if path_prefix.endswith("/") else path_prefix + "/"
        suffix = sa.func.substr(files.c.path, len(prefix) + 1)
        if self._engine is not None and self._engine.dialect.name == "postgresql":
            slash_position = sa.func.strpos(suffix, "/")
        else:
            slash_position = sa.func.instr(suffix, "/")
        is_dir = sa.case((slash_position > 0, 1), else_=0)
        name = sa.case((slash_position > 0, sa.func.substr(suffix, 1, slash_position - 1)), else_=suffix)
        predicates: list[Any] = [
            files.c.namespace_id == namespace_id,
            files.c.is_deleted == False,  # noqa: E712
            path_startswith(files.c.path, prefix),
        ]
        if not include_trash and not prefix.startswith("/.trash/"):
            predicates.append(sa.not_(path_startswith(files.c.path, "/.trash/")))
        if read_rules is not None:
            predicates.append(sql_visible_predicate(read_rules, _permission_path()))
        if after is not None:
            # Every row of one child shares its (name, is_dir), so the keyset drops whole
            # children before the ranking, and the ranking sees only the rows still to page.
            after_name, after_is_dir = after
            predicates.append(
                sa.or_(
                    path_order(name) > after_name,
                    sa.and_(name == after_name, is_dir > int(after_is_dir)),
                )
            )
        scoped = (
            select(*files.c, name.label("_child_name"), is_dir.label("_child_is_dir"))
            .where(*predicates)
            .cte("ls_scoped")
        )
        ranked = select(
            *scoped.c,
            sa.func.row_number()
            .over(partition_by=(scoped.c._child_name, scoped.c._child_is_dir), order_by=path_order(scoped.c.path))
            .label("_child_rank"),
        ).cte("ls_ranked")
        statement = (
            select(ranked)
            .where(ranked.c._child_rank == 1)
            .order_by(path_order(ranked.c._child_name), ranked.c._child_is_dir)
            .limit(limit + 1)
        )
        async with self._operation():
            rows = (await self._db.execute(statement)).fetchall()
        items: list[FileMeta | DirectoryEntry] = [
            DirectoryEntry(path=f"{prefix}{row._child_name}/") if row._child_is_dir else self._row_to_file(row)
            for row in rows[:limit]
        ]
        return items, len(rows) > limit

    async def list_search_files(
        self,
        namespace_id: str,
        scope: str,
        *,
        parent_path: str | None = None,
        read_rules: list[Permission] | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return live files in ``scope`` with their non-tombstone current versions, in path order."""
        predicates = self._search_scope_predicates(namespace_id, scope, parent_path, read_rules)
        if after is not None:
            predicates.append(path_order(files.c.path) > after)
        statement = (
            select(files, *_prefixed_version_columns())
            .join(versions, versions.c.id == files.c.current_version_id)
            .where(*predicates)
            .order_by(path_order(files.c.path))
            .limit(limit + 1)
        )
        async with self._operation():
            rows = (await self._db.execute(statement)).fetchall()
        return [(self._row_to_file(row), self._prefixed_row_to_version(row)) for row in rows[:limit]], len(
            rows
        ) > limit

    async def visible_occurrences(
        self,
        namespace_id: str,
        scope: str,
        content_hashes: list[str],
        *,
        parent_path: str | None = None,
        read_rules: list[Permission] | None = None,
        after: tuple[str, str] | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Return live files in ``scope`` whose current version holds one of ``content_hashes``.

        Content hashes are hex digests, so their order is the same under every collation.
        """
        if not content_hashes:
            return [], False
        predicates = self._search_scope_predicates(namespace_id, scope, parent_path, read_rules)
        predicates.append(versions.c.content_hash.in_(content_hashes))
        if after is not None:
            after_hash, after_path = after
            predicates.append(
                sa.or_(
                    versions.c.content_hash > after_hash,
                    sa.and_(versions.c.content_hash == after_hash, path_order(files.c.path) > after_path),
                )
            )
        statement = (
            select(files, *_prefixed_version_columns())
            .join(versions, _current_version_of_file())
            .where(*predicates)
            .order_by(versions.c.content_hash, path_order(files.c.path))
            .limit(limit + 1)
        )
        async with self._operation():
            rows = (await self._db.execute(statement)).fetchall()
        return [(self._row_to_file(row), self._prefixed_row_to_version(row)) for row in rows[:limit]], len(
            rows
        ) > limit

    @staticmethod
    def _search_scope_predicates(
        namespace_id: str,
        scope: str,
        parent_path: str | None,
        read_rules: list[Permission] | None,
    ) -> list[Any]:
        """Return the predicates selecting live, non-tombstone search files in ``scope``.

        The caller joins ``versions`` on the file's current version.
        """
        predicates: list[Any] = [
            files.c.namespace_id == namespace_id,
            files.c.is_deleted == False,  # noqa: E712
            versions.c.is_tombstone == False,  # noqa: E712
            path_startswith(files.c.path, scope),
        ]
        if parent_path is not None:
            predicates.append(files.c.parent_path == _parent_key(parent_path))
        if not _scope_is_trash(scope):
            predicates.append(sa.not_(path_startswith(files.c.path, "/.trash/")))
        if read_rules is not None:
            predicates.append(sql_visible_predicate(read_rules, _permission_path()))
        return predicates

    @classmethod
    def _visible_content_hashes(
        cls,
        namespace_id: str,
        scope: str,
        parent_path: str | None,
        read_rules: list[Permission] | None,
    ) -> sa.Select:
        """Return a subquery of the content hashes that visible live current versions in ``scope`` hold.

        Native text-search candidate queries semi-join to it, so content held only in
        another namespace, under a hidden prefix, or by a superseded version is never a
        candidate.
        """
        return (
            select(versions.c.content_hash)
            .select_from(versions.join(files, _current_version_of_file()))
            .where(*cls._search_scope_predicates(namespace_id, scope, parent_path, read_rules))
        )

    def _prefixed_row_to_version(self, row: sa.Row) -> VersionMeta:
        """Build a :class:`VersionMeta` from the ``v_``-prefixed version columns of a joined row."""
        mapping = row._mapping
        return self._row_to_version(
            SimpleNamespace(**{column.name: mapping[f"v_{column.name}"] for column in versions.c})
        )

    # --- Version operations ---

    async def put_version(self, version: VersionMeta, *, expected_version: int | None = None) -> None:
        """Persist a new version and advance the file's current-version pointer.

        When ``expected_version`` is set, the pointer is advanced with a
        ``WHERE current_version_number = expected_version`` compare-and-swap. If that matches
        no row — the file was concurrently advanced, or does not exist — ``ConflictError`` is
        raised at the write site; the enclosing :meth:`_operation` rolls the pending write
        back, leaving no orphan version row. The CAS update precedes the version insert so a
        mismatch inserts nothing.
        """
        async with self._operation():
            now = version.created_at.isoformat()
            file_row = (await self._db.execute(select(files).where(files.c.id == version.file_id))).first()
            if file_row is None:
                raise ConflictError(f"file identity {version.file_id!r} does not exist")
            file_id = file_row.id

            version_values = {
                "id": version.id,
                "file_id": file_id,
                "namespace_id": version.namespace_id,
                "version_number": version.version_number,
                "content_hash": version.content_hash,
                "size": version.size,
                "created_at": now,
                "created_by": version.created_by,
                "is_tombstone": version.is_tombstone,
                "search_meta": version.search_meta,
                "parent_version_id": version.parent_version_id,
            }
            if expected_version is None:
                # New file or unconditional upsert: insert the version, then upsert the pointer.
                # A UNIQUE constraint violation on (namespace_id, file_path, version_number) means
                # a concurrent no-CAS writer took the same version number; translate to
                # VersionCollisionError so the VFS retry loop can recover.
                try:
                    await self._db.execute(insert(versions).values(**version_values))
                except sa.exc.IntegrityError as exc:
                    raise VersionCollisionError(
                        f"version_number collision: file {file_id} version {version.version_number}"
                    ) from exc
                await self._db.execute(
                    update(files)
                    .where(files.c.id == file_id)
                    .values(
                        current_version_id=version.id,
                        current_version_number=version.version_number,
                        updated_at=now,
                        is_deleted=version.is_tombstone,
                    )
                )
            else:
                # Compare-and-swap at the write site: advance the pointer only while the file is
                # still at expected_version. Zero matched rows => conflict.
                result = await self._db.execute(
                    update(files)
                    .where(
                        files.c.id == file_id,
                        files.c.current_version_number == expected_version,
                    )
                    .values(
                        current_version_id=version.id,
                        current_version_number=version.version_number,
                        updated_at=now,
                        is_deleted=version.is_tombstone,
                    )
                )
                if result.rowcount == 0:
                    # Raise inside _operation(): the wrapper rolls back the (empty) CAS write,
                    # so no orphan version row is left behind.
                    raise ConflictError(f"CAS conflict: expected version {expected_version} for file {file_id}")
                await self._db.execute(insert(versions).values(**version_values))

    async def get_version(self, file_id: str, version_number: int | None = None) -> VersionMeta | None:
        """Return the specified version, or the latest, for a stable file identity."""
        file_predicate = files.c.id == file_id
        requested_version = version_number
        stmt = (
            select(versions, files.c.path.label("_resolved_path"))
            .join(files, files.c.id == versions.c.file_id)
            .where(file_predicate)
        )
        if requested_version is None:
            stmt = stmt.order_by(versions.c.version_number.desc()).limit(1)
        else:
            stmt = stmt.where(versions.c.version_number == requested_version)
        async with self._operation():
            row = (await self._db.execute(stmt)).first()
        if row is None:
            return None
        return self._row_to_version(row)

    async def list_versions(
        self,
        file_id: str,
        *,
        version_before: int | None = None,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], bool]:
        """Return up to ``limit`` versions newest-first below both bounds, and whether more follow."""
        stmt = select(versions).where(versions.c.file_id == file_id)
        for bound in (version_before, after):
            if bound is not None:
                stmt = stmt.where(versions.c.version_number < bound)
        stmt = stmt.order_by(versions.c.version_number.desc()).limit(limit + 1)
        async with self._operation():
            rows = (await self._db.execute(stmt)).fetchall()
        return [self._row_to_version(row) for row in rows[:limit]], len(rows) > limit

    async def get_current_versions(
        self,
        namespace_id: str,
        file_ids: list[str],
    ) -> dict[str, VersionMeta]:
        """Fetch current versions for file identities in chunks below common bind limits."""
        result: dict[str, VersionMeta] = {}
        for offset in range(0, len(file_ids), 500):
            chunk = file_ids[offset : offset + 500]
            if not chunk:
                continue
            statement = (
                select(versions, files.c.path.label("_resolved_path"))
                .join(files, files.c.current_version_id == versions.c.id)
                .where(files.c.namespace_id == namespace_id, files.c.id.in_(chunk))
            )
            async with self._operation():
                rows = (await self._db.execute(statement)).fetchall()
            for row in rows:
                version = self._row_to_version(row)
                result[version.file_id] = version
        return result

    async def list_files_for_reindex(
        self,
        namespace_id: str,
        scope: str,
        *,
        after: str | None,
        limit: int,
    ) -> list[FileMeta]:
        """Return live files in stable identity order for resumable reindexing.

        Trash entries are included exactly when ``scope`` is in the trash, matching the set
        ``count_search_stragglers`` checks for the same scope.
        """
        predicates = [
            files.c.namespace_id == namespace_id,
            path_startswith(files.c.path, scope),
            files.c.is_deleted == False,  # noqa: E712
            *([] if _scope_is_trash(scope) else [sa.not_(path_startswith(files.c.path, "/.trash/"))]),
        ]
        if after is not None:
            predicates.append(files.c.id > after)
        async with self._operation():
            rows = (
                await self._db.execute(select(files).where(*predicates).order_by(files.c.id).limit(limit))
            ).fetchall()
        return [self._row_to_file(row) for row in rows]

    async def count_search_stragglers(
        self,
        namespace_id: str,
        scope: str,
        read_rules: list[Permission],
        provider_key: str,
        accepted_params_hashes: set[str],
        *,
        parent_path: str | None = None,
    ) -> int:
        """Count stale current artifacts in the visible scope with one set-based query."""
        if self._engine is None:
            raise RuntimeError(f"{type(self).__name__} is not initialized; call initialize() first")
        if self._engine.dialect.name == "postgresql":
            status = sa.func.jsonb_extract_path_text(versions.c.search_meta, provider_key, "status")
            artifact_hash = sa.func.jsonb_extract_path_text(
                versions.c.search_meta,
                provider_key,
                "content_hash",
            )
            params_hash = sa.func.jsonb_extract_path_text(
                versions.c.search_meta,
                provider_key,
                "params_hash",
            )
        else:
            json_path = f'$."{provider_key}"'
            status = sa.func.json_extract(versions.c.search_meta, json_path + ".status")
            artifact_hash = sa.func.json_extract(versions.c.search_meta, json_path + ".content_hash")
            params_hash = sa.func.json_extract(versions.c.search_meta, json_path + ".params_hash")
        decided = sa.and_(
            artifact_hash == versions.c.content_hash,
            params_hash.in_(accepted_params_hashes),
            status.in_(["ready", "failed", "unsupported"]),
        )
        statement = (
            select(sa.func.count())
            .select_from(files.join(versions, versions.c.id == files.c.current_version_id))
            .where(
                *self._search_scope_predicates(namespace_id, scope, parent_path, read_rules),
                sa.not_(sa.func.coalesce(decided, False)),
            )
        )
        async with self._operation():
            return int(await self._db.scalar(statement) or 0)

    # --- Permissions ---

    async def check_permission(self, principal_id: str, namespace_id: str, path: str, operation: str) -> bool:
        """Return True if the principal's most-specific matching rule allows operation."""
        return allowed(await self.get_permissions(principal_id, namespace_id), path, operation)

    async def get_permissions(self, principal_id: str, namespace_id: str) -> list[Permission]:
        """Return all permission rules for one principal and namespace."""
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(permissions).where(
                        permissions.c.principal_id == principal_id,
                        permissions.c.namespace_id == namespace_id,
                    )
                )
            ).fetchall()
        return [
            Permission(
                id=row.id,
                principal_id=row.principal_id,
                namespace_id=row.namespace_id,
                path_prefix=row.path_prefix,
                operations=set(row.operations),
                created_at=datetime.fromisoformat(row.created_at),
            )
            for row in rows
        ]

    async def set_permission(self, permission: Permission) -> None:
        """Insert or replace the permission entry for the given (principal, namespace, path_prefix) scope."""
        _require_canonical(permission.path_prefix)
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    permissions,
                    {
                        "id": permission.id,
                        "principal_id": permission.principal_id,
                        "namespace_id": permission.namespace_id,
                        "path_prefix": permission.path_prefix,
                        "operations": sorted(permission.operations),
                        "created_at": permission.created_at.isoformat(),
                    },
                    index_elements=["principal_id", "namespace_id", "path_prefix"],
                    set_=["id", "operations", "created_at"],
                )
            )

    async def has_any_admin(self, namespace_id: str) -> bool:
        """Return True if any permission row in the namespace lists `admin` among its operations."""
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(permissions.c.operations).where(permissions.c.namespace_id == namespace_id)
                )
            ).fetchall()
        return any("admin" in set(row.operations) for row in rows)

    # --- Audit ---

    async def append_audit_event(self, event: AuditEvent) -> None:
        """Append an immutable audit record."""
        async with self._operation():
            await self._db.execute(
                insert(audit_events).values(
                    event_id=event.event_id,
                    timestamp=event.timestamp.isoformat(),
                    namespace_id=event.namespace_id,
                    principal_id=event.principal_id,
                    operation=event.operation,
                    path=event.path,
                    version_id=event.version_id,
                    detail=event.detail,
                    trace_id=event.trace_id,
                )
            )

    # --- Search metadata ---

    async def update_search_meta(self, version_id: str, search_meta: dict) -> None:
        """Update the search_meta field on a version record."""
        async with self._operation():
            await self._db.execute(update(versions).where(versions.c.id == version_id).values(search_meta=search_meta))

    async def get_search_meta_batch(self, version_ids: list[str]) -> dict[str, dict]:
        """Return the search_meta manifest for each of the given version IDs.

        Version IDs with no matching record are omitted from the result.
        """
        if not version_ids:
            return {}
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(versions.c.id, versions.c.search_meta).where(versions.c.id.in_(version_ids))
                )
            ).fetchall()
        return {row.id: (row.search_meta if row.search_meta else {}) for row in rows}

    def native_text_search(self):
        """Return None; this base class does not implement NativeTextSearch.

        Concrete subclasses (:class:`~vfs.stores.sqlite_metadata.SQLiteMetadataStore`
        and :class:`~vfs.stores.postgres_metadata.PostgresMetadataStore`) override this
        to return a live capability when the backing store is ready.  Returning None
        causes the VFS to fall back to brute-force regex (guarded reader) or reject
        fulltext as unsupported.
        """
        return None

    async def update_search_artifact(self, version_id: str, provider_key: str, artifact: SearchArtifact) -> None:
        """Merge a single provider artifact into the search_meta manifest.

        Reads the current manifest, sets the ``provider_key`` entry to the
        serialized artifact, and writes the updated manifest back — all under
        ``_operation()`` so the read-modify-write is serialized on the shared
        connection.
        """
        async with self._operation():
            row = (await self._db.execute(select(versions.c.search_meta).where(versions.c.id == version_id))).first()
            if row is None:
                return
            current: dict = row.search_meta if row.search_meta else {}
            current = dict(current)
            current[provider_key] = artifact.to_dict()
            await self._db.execute(update(versions).where(versions.c.id == version_id).values(search_meta=current))

    # --- Name resolution ---

    async def set_name(self, entity_type: str, entity_id: str, display_name: str) -> None:
        """Register or replace the display name for an entity.

        Registering or renaming the *same* entity updates its display name (the upsert's
        ``ON CONFLICT (entity_type, entity_id) DO UPDATE`` handles the PK conflict).
        Claiming a ``display_name`` already held by a *different* entity of the same
        ``entity_type`` violates the ``UNIQUE(entity_type, display_name)`` constraint and
        raises :class:`~vfs.errors.ConflictError` rather than leaking a raw DB error.

        On the unique-constraint violation the :class:`~sqlalchemy.exc.IntegrityError` is
        translated to ``ConflictError`` and re-raised inside :meth:`_operation`, which rolls
        the failed statement back — keeping the connection usable (notably on Postgres,
        where the aborted statement otherwise poisons the transaction).
        """
        async with self._operation():
            try:
                await self._db.execute(
                    self._upsert(
                        names,
                        {"entity_type": entity_type, "entity_id": entity_id, "display_name": display_name},
                        index_elements=["entity_type", "entity_id"],
                        set_=["display_name"],
                    )
                )
            except sa.exc.IntegrityError as exc:
                # The display-name unique constraint is the only IntegrityError reachable here;
                # the PK conflict is absorbed by the upsert's DO UPDATE above. Re-raise as
                # ConflictError inside _operation() so the wrapper rolls back.
                raise ConflictError(
                    f"display name {display_name!r} is already in use for entity_type {entity_type!r}"
                ) from exc

    async def resolve_name(self, entity_type: str, display_name: str) -> str | None:
        """Return the entity ID for a display name, or None if not found."""
        async with self._operation():
            row = (
                await self._db.execute(
                    select(names.c.entity_id).where(
                        names.c.entity_type == entity_type,
                        names.c.display_name == display_name,
                    )
                )
            ).first()
        return row[0] if row else None

    # --- GC ---

    async def list_reclaimable_versions(
        self,
        policy: RetentionPolicy,
        namespace_id: str | None = None,
        *,
        after: str | None = None,
        limit: int | None = None,
    ) -> list[VersionMeta] | tuple[list[VersionMeta], str | None]:
        """Return reclaimable versions in pages of at most ``limit`` versions.

        Files are visited in ``(namespace_id, id)`` order and each file's excess versions
        newest-first, so a page may stop inside one file's history; the cursor then names
        that file and the last version returned. A call also visits at most ``limit`` files,
        so a page's work is bounded whatever the length of any one history.
        """
        if limit is None:
            reclaimable: list[VersionMeta] = []
            cursor = None
            while True:
                page, cursor = await self.list_reclaimable_versions(
                    policy, namespace_id, after=cursor, limit=_GC_VERSION_PAGE_SIZE
                )
                reclaimable.extend(page)
                if cursor is None:
                    return reclaimable
        # Versions only append, so the newest content version is the current one, or the last
        # content of a deleted file; keeping at least one honors ``keep_current_version``.
        keep_recent = max(policy.max_recent_versions, 1 if policy.keep_current_version else 0)
        resume_namespace, resume_file_id, below_version = parse_version_gc_cursor(after)
        file_select = select(files.c.namespace_id, files.c.id)
        if namespace_id:
            file_select = file_select.where(files.c.namespace_id == namespace_id)
        if resume_namespace is not None:
            # An unfinished file is visited again, from below its last returned version.
            file_after = (
                sa.tuple_(files.c.namespace_id, files.c.id) >= (resume_namespace, resume_file_id)
                if below_version is not None
                else sa.tuple_(files.c.namespace_id, files.c.id) > (resume_namespace, resume_file_id)
            )
            file_select = file_select.where(file_after)
        file_select = file_select.order_by(files.c.namespace_id, files.c.id).limit(limit + 1)

        reclaimable = []
        async with self._operation():
            file_rows = (await self._db.execute(file_select)).fetchall()
            for file_row in file_rows[:limit]:
                content = sa.and_(
                    versions.c.namespace_id == file_row.namespace_id,
                    versions.c.file_id == file_row.id,
                    versions.c.is_tombstone == False,  # noqa: E712 — SQL boolean comparison
                )
                predicates = [content]
                if keep_recent > 0:
                    # The oldest of the N most recent content versions; everything below it is excess.
                    threshold = (
                        await self._db.execute(
                            select(versions.c.version_number)
                            .where(content)
                            .order_by(versions.c.version_number.desc())
                            .offset(keep_recent - 1)
                            .limit(1)
                        )
                    ).scalar()
                    if threshold is None:
                        continue
                    predicates.append(versions.c.version_number < threshold)
                if policy.keep_first_version:
                    predicates.append(versions.c.version_number != 1)
                if (file_row.namespace_id, file_row.id) == (
                    resume_namespace,
                    resume_file_id,
                ) and below_version is not None:
                    predicates.append(versions.c.version_number < below_version)
                rows = (
                    await self._db.execute(
                        select(versions)
                        .where(*predicates)
                        .order_by(versions.c.version_number.desc())
                        .limit(limit - len(reclaimable))
                    )
                ).fetchall()
                reclaimable.extend(self._row_to_version(row) for row in rows)
                if len(reclaimable) == limit:
                    last = reclaimable[-1]
                    return reclaimable, format_version_gc_cursor(last.namespace_id, last.file_id, last.version_number)
        if len(file_rows) <= limit:
            return reclaimable, None
        last_file = file_rows[limit - 1]
        return reclaimable, format_version_gc_cursor(last_file.namespace_id, last_file.id, None)

    async def list_files_for_gc(
        self,
        namespace_id: str | None,
        *,
        after: str | None,
        limit: int,
    ) -> tuple[list[FileMeta], str | None]:
        """Return files, live or deleted, in ``(namespace_id, id)`` order for resumable GC."""
        stmt = select(files)
        if namespace_id:
            stmt = stmt.where(files.c.namespace_id == namespace_id)
        if after is not None:
            after_namespace, after_file_id = parse_file_gc_cursor(after)
            stmt = stmt.where(sa.tuple_(files.c.namespace_id, files.c.id) > (after_namespace, after_file_id))
        async with self._operation():
            rows = (await self._db.execute(stmt.order_by(files.c.namespace_id, files.c.id).limit(limit))).fetchall()
        page = [self._row_to_file(row) for row in rows]
        cursor = format_file_gc_cursor(page[-1].namespace_id, page[-1].id) if len(page) == limit else None
        return page, cursor

    async def iter_versions_for_gc(
        self,
        namespace_id: str,
        file_id: str,
        *,
        after: tuple[datetime, int] | None = None,
    ) -> AsyncIterator[VersionMeta]:
        """Yield a file's non-tombstone versions ordered by (created_at, version_number).

        ``after`` resumes strictly after that position. Designed as a coarse enumerator for
        the tier-window evaluator in :class:`~vfs.gc.GarbageCollector`; adapters stay
        agnostic about tier semantics.
        """
        position: tuple[str, int] | None = None if after is None else (after[0].isoformat(), after[1])
        while True:
            stmt = select(versions).where(
                versions.c.namespace_id == namespace_id,
                versions.c.file_id == file_id,
                versions.c.is_tombstone == False,  # noqa: E712 — SQL boolean comparison
            )
            if position is not None:
                stmt = stmt.where(sa.tuple_(versions.c.created_at, versions.c.version_number) > position)
            stmt = stmt.order_by(versions.c.created_at, versions.c.version_number).limit(_GC_VERSION_PAGE_SIZE)
            async with self._operation():
                rows = (await self._db.execute(stmt)).fetchall()
            for row in rows:
                yield self._row_to_version(row)
            if len(rows) < _GC_VERSION_PAGE_SIZE:
                return
            position = (rows[-1].created_at, rows[-1].version_number)

    async def delete_versions(self, version_ids: list[str]) -> None:
        """Hard-delete version records by ID."""
        if not version_ids:
            return
        async with self._operation():
            await self._db.execute(delete(versions).where(versions.c.id.in_(version_ids)))

    async def has_version_references(self, content_hash: str) -> bool:
        """Return True if any version record references the given content hash."""
        async with self._operation():
            row = (
                await self._db.execute(select(versions.c.id).where(versions.c.content_hash == content_hash).limit(1))
            ).first()
        return row is not None

    async def touch_blob(self, content_hash: str) -> bool:
        """Register or refresh a blob unless a live reclaim fence owns it."""
        statement = self._dialect_insert(blobs).values(
            content_hash=content_hash,
            first_seen_at=database_utc_iso(),
            last_touched_at=database_utc_iso(),
            reclaim_owner=None,
            reclaim_expires_at=None,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["content_hash"],
            set_={
                "last_touched_at": database_utc_iso(),
                "reclaim_owner": None,
                "reclaim_expires_at": None,
            },
            where=_fence_released(),
        )
        async with self._operation():
            result = await self._db.execute(statement)
        return result.rowcount > 0

    async def retouch_blob_in_txn(self, content_hash: str) -> bool:
        """Refresh an already registered blob inside the caller's transaction."""
        async with self._operation():
            result = await self._db.execute(
                update(blobs)
                .where(blobs.c.content_hash == content_hash, _fence_released())
                .values(
                    last_touched_at=database_utc_iso(),
                    reclaim_owner=None,
                    reclaim_expires_at=None,
                )
            )
        return result.rowcount > 0

    async def list_reclaimable_blobs(
        self,
        grace: timedelta,
        *,
        after: str | None,
        limit: int,
    ) -> list[str]:
        """Return unreferenced, old, unfenced hashes in stable keyset order."""
        predicates = [
            blobs.c.last_touched_at < database_utc_iso(-grace),
            _fence_released(),
            ~sa.exists(select(versions.c.id).where(versions.c.content_hash == blobs.c.content_hash)),
        ]
        if after is not None:
            predicates.append(blobs.c.content_hash > after)
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(blobs.c.content_hash).where(*predicates).order_by(blobs.c.content_hash).limit(limit)
                )
            ).fetchall()
        return [row.content_hash for row in rows]

    async def claim_blob_for_reclaim(
        self,
        content_hash: str,
        owner: str,
        ttl: timedelta,
        *,
        grace: timedelta,
    ) -> bool:
        """Claim an old unreferenced blob when no live fence exists."""
        async with self._operation():
            result = await self._db.execute(
                update(blobs)
                .where(
                    blobs.c.content_hash == content_hash,
                    blobs.c.last_touched_at < database_utc_iso(-grace),
                    _fence_released(),
                    ~sa.exists(select(versions.c.id).where(versions.c.content_hash == blobs.c.content_hash)),
                )
                .values(reclaim_owner=owner, reclaim_expires_at=database_utc_iso(ttl))
            )
        return result.rowcount > 0

    async def verify_and_renew_reclaim(self, content_hash: str, owner: str, ttl: timedelta) -> bool:
        """Renew a still-live reclaim fence owned by ``owner``."""
        async with self._operation():
            result = await self._db.execute(
                update(blobs)
                .where(
                    blobs.c.content_hash == content_hash,
                    blobs.c.reclaim_owner == owner,
                    blobs.c.reclaim_expires_at > database_utc_iso(),
                )
                .values(reclaim_expires_at=database_utc_iso(ttl))
            )
        return result.rowcount > 0

    async def clear_reclaim(self, content_hash: str, owner: str) -> None:
        """Clear a reclaim fence only when it is still owned by ``owner``."""
        async with self._operation():
            await self._db.execute(
                update(blobs)
                .where(blobs.c.content_hash == content_hash, blobs.c.reclaim_owner == owner)
                .values(reclaim_owner=None, reclaim_expires_at=None)
            )

    async def delete_blob_row_if_owner(self, content_hash: str, owner: str) -> bool:
        """Delete a registry row only while its reclaim fence is owned by ``owner``."""
        async with self._operation():
            result = await self._db.execute(
                delete(blobs).where(blobs.c.content_hash == content_hash, blobs.c.reclaim_owner == owner)
            )
        return result.rowcount > 0

    async def list_registered_blob_hashes(self) -> list[str]:
        """Return every blob-registry hash for consistency repair."""
        async with self._operation():
            rows = (await self._db.execute(select(blobs.c.content_hash).order_by(blobs.c.content_hash))).fetchall()
        return [row.content_hash for row in rows]

    async def acquire_gc_lease(self, name: str, owner: str, ttl: timedelta) -> bool:
        """Acquire an absent, expired, or already-owned GC lease."""
        statement = self._dialect_insert(gc_leases).values(
            name=name,
            owner=owner,
            expires_at=database_utc_iso(ttl),
        )
        statement = statement.on_conflict_do_update(
            index_elements=["name"],
            set_={"owner": owner, "expires_at": database_utc_iso(ttl)},
            where=sa.or_(gc_leases.c.expires_at <= database_utc_iso(), gc_leases.c.owner == owner),
        )
        async with self._operation():
            result = await self._db.execute(statement)
        return result.rowcount > 0

    async def renew_gc_lease(self, name: str, owner: str, ttl: timedelta) -> bool:
        """Renew a GC lease while it remains owned and unexpired."""
        async with self._operation():
            result = await self._db.execute(
                update(gc_leases)
                .where(
                    gc_leases.c.name == name,
                    gc_leases.c.owner == owner,
                    gc_leases.c.expires_at > database_utc_iso(),
                )
                .values(expires_at=database_utc_iso(ttl))
            )
        return result.rowcount > 0

    async def release_gc_lease(self, name: str, owner: str) -> None:
        """Release a GC lease only when it is owned by ``owner``."""
        async with self._operation():
            await self._db.execute(delete(gc_leases).where(gc_leases.c.name == name, gc_leases.c.owner == owner))

    async def get_gc_cursor(self, name: str) -> str | None:
        """Return a persisted GC cursor."""
        async with self._operation():
            return await self._db.scalar(select(gc_progress.c.cursor).where(gc_progress.c.name == name))

    async def set_gc_cursor(self, name: str, cursor: str | None) -> None:
        """Persist a GC cursor."""
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    gc_progress,
                    {"name": name, "cursor": cursor},
                    index_elements=["name"],
                    set_=["cursor"],
                )
            )

    async def get_reindex_cursor(self, key: str) -> str | None:
        """Return a persisted reindex cursor."""
        async with self._operation():
            return await self._db.scalar(select(reindex_progress.c.cursor).where(reindex_progress.c.key == key))

    async def set_reindex_cursor(self, key: str, cursor: str | None) -> None:
        """Persist a reindex cursor."""
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    reindex_progress,
                    {"key": key, "cursor": cursor},
                    index_elements=["key"],
                    set_=["cursor"],
                )
            )

    async def clear_reindex_cursor(self, key: str) -> None:
        """Remove a completed reindex cursor."""
        async with self._operation():
            await self._db.execute(delete(reindex_progress).where(reindex_progress.c.key == key))

    async def get_index_profile(self, provider_key: str) -> tuple[str, set[str]] | None:
        """Return the serving and accepted parameter hashes for a provider."""
        async with self._operation():
            row = (
                await self._db.execute(select(index_profiles).where(index_profiles.c.provider_key == provider_key))
            ).first()
        if row is None:
            return None
        return row.serving_params_hash, set(row.accepted_params_hashes)

    async def set_index_profile(self, provider_key: str, serving: str, accepted: set[str]) -> None:
        """Persist the serving and accepted parameter hashes for a provider."""
        values = {
            "provider_key": provider_key,
            "serving_params_hash": serving,
            "accepted_params_hashes": sorted(accepted),
        }
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    index_profiles,
                    values,
                    index_elements=["provider_key"],
                    set_=["serving_params_hash", "accepted_params_hashes"],
                )
            )

    # --- Entity persistence ---

    async def put_namespace(self, namespace: Namespace) -> None:
        """Persist a namespace record."""
        retention = (
            json.dumps(namespace.retention_policy.model_dump(), default=str) if namespace.retention_policy else None
        )
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    namespaces,
                    {
                        "id": namespace.id,
                        "display_name": namespace.display_name,
                        "created_at": namespace.created_at.isoformat(),
                        "created_by": namespace.created_by,
                        "retention_policy": retention,
                    },
                    index_elements=["id"],
                    set_=["display_name", "created_at", "created_by", "retention_policy"],
                )
            )

    async def put_principal(self, principal: Principal) -> None:
        """Persist a principal record."""
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    principals,
                    {
                        "id": principal.id,
                        "display_name": principal.display_name,
                        "principal_type": principal.principal_type,
                        "created_at": principal.created_at.isoformat(),
                    },
                    index_elements=["id"],
                    set_=["display_name", "principal_type", "created_at"],
                )
            )

    # --- Transactions ---

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Bind a pooled connection to the current task for one atomic unit of work."""
        binding = _connection_binding.get()
        current = asyncio.current_task()
        if binding is not None and binding[0] is current and binding[1] is self:
            yield
            return
        if self._engine is None:
            raise RuntimeError(f"{type(self).__name__} is not initialized; call initialize() first")
        async with self._engine.begin() as conn:
            token = _connection_binding.set((current, self, conn))
            try:
                yield
            finally:
                self._last_connection = conn
                _connection_binding.reset(token)

    # --- Row mapping helpers ---

    @staticmethod
    def _row_to_file(row: sa.Row) -> FileMeta:
        return FileMeta(
            id=row.id,
            namespace_id=row.namespace_id,
            path=row.path,
            current_version_id=row.current_version_id,
            current_version_number=row.current_version_number,
            created_at=datetime.fromisoformat(row.created_at),
            updated_at=datetime.fromisoformat(row.updated_at),
            is_deleted=bool(row.is_deleted),
            former_path=row.former_path,
        )

    @staticmethod
    def _row_to_version(row: sa.Row) -> VersionMeta:
        version = VersionMeta(
            id=row.id,
            file_id=row.file_id,
            namespace_id=row.namespace_id,
            version_number=row.version_number,
            content_hash=row.content_hash,
            size=row.size,
            created_at=datetime.fromisoformat(row.created_at),
            created_by=row.created_by,
            is_tombstone=bool(row.is_tombstone),
            search_meta=row.search_meta if row.search_meta else {},
            parent_version_id=row.parent_version_id,
        )
        return version
