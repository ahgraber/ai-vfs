"""Shared SQL metadata store on the SQLAlchemy Core schema.

``BaseSqlMetadataStore`` holds every dialect-agnostic part of the SQL adapters: connection
lifecycle, file, version, permission, audit, and name operations, compare-and-swap, GC queries,
entity persistence, and transaction handling.  The concrete adapters, ``SQLiteMetadataStore``
and ``PostgresMetadataStore``, supply only the dialect hooks: how to build the engine, which
``insert`` construct implements ``ON CONFLICT``, an optional post-connect step, and which driver
errors are retryable.

SQLite and PostgreSQL share one schema (``vfs.stores.schema``) and one compare-and-swap
implementation.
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

from vfs._paths import TRASH_PREFIX, dir_prefix, in_trash, parent_key, require_canonical
from vfs._timestamps import parse_stored_utc, require_utc
from vfs.access.evaluate import allowed
from vfs.access.predicate import sql_visible_predicate
from vfs.errors import ConflictError, DestinationExistsError, RetryableTransactionError, VersionCollisionError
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
from vfs.paging import DEFAULT_PAGE_SIZE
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

#: Ids per ``IN (...)`` list.  Each id is one bind parameter, and SQLite before 3.32 accepts
#: at most 999 parameters in one statement.
_ID_CHUNK = 500

#: Connection execution option that ``_operation`` sets to ``True`` for a call that never writes.
READ_ONLY_OPTION = "aivfs_read_only"


# Context is copied into child tasks, so consumers must also compare the owning task before
# reusing a bound connection. A child task gets its own pooled connection. The binding also
# names its store: one task may hold transactions on several stores, and a call to one store
# must never run on another store's connection.
_connection_binding: ContextVar[_ConnectionBinding | None] = ContextVar("aivfs_sql_connection_binding", default=None)


def _fence_released() -> Any:
    """Return the predicate "no live reclaim fence holds this blob row", on the database clock."""
    return sa.or_(
        blobs.c.reclaim_owner.is_(None),
        blobs.c.reclaim_expires_at.is_(None),
        blobs.c.reclaim_expires_at <= database_utc_iso(),
    )


def _current_version_of_file() -> Any:
    """Return the join condition "this version is its file's current version".

    The condition also matches ``files.id`` to ``versions.file_id``, which looks redundant.  It
    lets a query that starts from a few versions, found by content hash, reach their files by
    primary key.  PostgreSQL native-search queries then cost in proportion to the candidates,
    not the scope.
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
            sa.and_(path_startswith(files.c.path, prefix=TRASH_PREFIX), files.c.former_path.is_not(None)),
            files.c.former_path,
        ),
        else_=files.c.path,
    )


class BaseSqlNativeTextSearch(abc.ABC):
    """The occurrence query, straggler count, and index-profile reads that SQLite and PostgreSQL share."""

    provider_key: str
    params_hash: str

    def __init__(self, store: BaseSqlMetadataStore) -> None:
        self._store = store

    def _ready_artifact(self, params_hash: str, *, content_hash: str) -> SearchArtifact:
        """Return the ``ready`` artifact that ``index_text`` reports for indexed text."""
        return SearchArtifact(
            status="ready",
            schema_version=1,
            provider_key=self.provider_key,
            provider_version="2",
            params_hash=params_hash,
            content_hash=content_hash,
            created_at=datetime.now(timezone.utc),
            storage="external",
            artifact_ref=f"{self.provider_key}:{params_hash}:{content_hash}",
        )

    @abc.abstractmethod
    def _artifact_field(self, field: str) -> sa.ColumnElement:
        """Return the dialect expression reading ``field`` of this capability's ``search_meta`` artifact."""

    async def accepted_params_hashes(self) -> set[str]:
        """Implement ``NativeTextSearch.accepted_params_hashes`` from the stored index profile.

        Without a stored profile, the set holds this capability's own ``params_hash``.
        """
        _, accepted = await self._profiles()
        return set(accepted)

    async def visible_occurrences(
        self,
        *,
        namespace_id: str,
        scope: str,
        content_hashes: list[str],
        parent_dir: str | None = None,
        read_rules: list[Permission] | None = None,
        after: tuple[str, str] | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Implement ``NativeTextSearch.visible_occurrences`` in one query.

        Sorting by ``content_hash`` needs no byte-order wrapper: hex digests sort the same under
        every collation.  Only the path sorts through ``path_order``.
        """
        if not content_hashes:
            return [], False
        predicates = self._store._search_scope_predicates(
            scope, namespace_id=namespace_id, parent_dir=parent_dir, read_rules=read_rules
        )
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
        async with self._store._operation(read_only=True):
            rows = (await self._store._db.execute(statement)).fetchall()
        return [
            (self._store._row_to_file(row), self._store._prefixed_row_to_version(row)) for row in rows[:limit]
        ], len(rows) > limit

    async def count_search_stragglers(
        self,
        *,
        namespace_id: str,
        scope: str,
        read_rules: list[Permission],
        accepted_params_hashes: set[str],
        parent_dir: str | None = None,
    ) -> int:
        """Implement ``NativeTextSearch.count_search_stragglers`` as one ``COUNT`` over the current versions."""
        decided = sa.and_(
            self._artifact_field("content_hash") == versions.c.content_hash,
            self._artifact_field("params_hash").in_(accepted_params_hashes),
            self._artifact_field("status").in_(["ready", "failed", "unsupported"]),
        )
        statement = (
            select(sa.func.count())
            .select_from(files.join(versions, versions.c.id == files.c.current_version_id))
            .where(
                *self._store._search_scope_predicates(
                    scope, namespace_id=namespace_id, parent_dir=parent_dir, read_rules=read_rules
                ),
                sa.not_(sa.func.coalesce(decided, False)),
            )
        )
        async with self._store._operation(read_only=True):
            return int(await self._store._db.scalar(statement) or 0)

    async def _profiles(self) -> tuple[str, list[str]]:
        """Return ``(serving, accepted)``; accepted is sorted and includes serving.

        Without a stored profile, the capability's own ``params_hash`` is both.
        """
        profile = await self._store.get_index_profile(provider_key=self.provider_key)
        if profile is None:
            return self.params_hash, [self.params_hash]
        serving, accepted = profile
        return serving, sorted({serving, *accepted})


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

        SQLite returns ``sqlalchemy.dialects.sqlite.insert``; PostgreSQL returns
        ``sqlalchemy.dialects.postgresql.insert``.
        """

    @abc.abstractmethod
    def _search_meta_with_key(self, *, provider_key: str, value: dict[str, Any]) -> sa.ColumnElement:
        """Return the dialect expression for ``search_meta`` with ``provider_key`` set to ``value``.

        The expression reads the column's current value in the same statement that writes it.
        """

    # --- Lifecycle ---

    async def initialize(self) -> None:
        """Implement ``MetadataStore.initialize``: create the engine and any missing tables.

        The tables come from ``metadata.create_all``.  An adapter whose schema is migrated outside
        the process overrides this.  ``PostgresMetadataStore`` does: it checks the Alembic revision
        and creates no tables.
        """
        self._engine = self._create_engine()
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            self._last_connection = conn

    async def close(self) -> None:
        """Implement ``MetadataStore.close``."""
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
            # Callers that only inspect transaction state outside an operation get the
            # closed connection. Executing against it still fails normally.
            return self._last_connection
        raise RuntimeError("no SQL connection is bound to the current operation")

    # --- Internal helpers ---

    @asynccontextmanager
    async def _operation(self, *, read_only: bool = False) -> AsyncIterator[None]:
        """Bind one pooled transaction to the current operation or reuse its task transaction.

        Every statement and commit passes through here, so a driver error that
        ``_is_retryable`` accepts becomes ``RetryableTransactionError`` where it occurs:
        at BEGIN, in a statement, in a row lock, or at commit.

        ``read_only`` marks a call that never writes.  It sets the ``READ_ONLY_OPTION`` execution
        option on the new connection, so a dialect's begin hook can open a transaction that takes
        no write lock.  A call that joins its task's transaction ignores the flag.
        """
        try:
            binding = _connection_binding.get()
            current = asyncio.current_task()
            if binding is not None and binding[0] is current and binding[1] is self:
                yield
                return
            if self._engine is None:
                raise RuntimeError(f"{type(self).__name__} is not initialized; call initialize() first")
            async with self._engine.connect() as conn:
                await conn.execution_options(**{READ_ONLY_OPTION: read_only})
                async with conn.begin():
                    token = _connection_binding.set((current, self, conn))
                    try:
                        yield
                    finally:
                        self._last_connection = conn
                        _connection_binding.reset(token)
        except sa.exc.DBAPIError as exc:
            if not self._is_retryable(exc):
                raise
            raise RetryableTransactionError(f"transaction failed and can be retried: {exc.orig}") from exc

    def _is_retryable(self, exc: sa.exc.DBAPIError) -> bool:
        """Return whether a new attempt of the whole transaction can resolve ``exc`` (default: never)."""
        return False

    def _upsert(
        self,
        table: sa.Table,
        *,
        values: Mapping[str, Any],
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

    async def _execute_fetchall(self, sql: str, *, params: tuple = ()) -> Sequence[sa.Row]:
        async with self._operation():
            result = await self._db.exec_driver_sql(sql, params)
            return result.fetchall()

    async def _execute_fetchone(self, sql: str, *, params: tuple = ()) -> sa.Row | None:
        async with self._operation():
            result = await self._db.exec_driver_sql(sql, params)
            return result.fetchone()

    # --- File operations ---

    async def put_file(self, *, file: FileMeta) -> None:
        """Implement ``MetadataStore.put_file`` in one ``INSERT ... ON CONFLICT DO UPDATE`` statement.

        The conflict target is the file's identity, the key on which this write may become an
        update.  The update runs only when the stored row has the same namespace and path; a row
        with this identity at another path updates nothing, and the method raises ``ConflictError``,
        also when another file owns the new path, because both databases check the conflict target
        before any other key.  The only integrity error left is the path key: another file owns
        the path, also when it was created concurrently, which raises ``DestinationExistsError``.
        """
        statement = self._dialect_insert(files).values(
            id=file.id,
            namespace_id=file.namespace_id,
            path=file.path,
            parent_path=posixpath.dirname(file.path),
            former_path=file.former_path,
            current_version_id=file.current_version_id,
            current_version_number=file.current_version_number,
            created_at=file.created_at.isoformat(),
            updated_at=file.updated_at.isoformat(),
            is_deleted=file.is_deleted,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["id"],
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
            where=(files.c.namespace_id == statement.excluded.namespace_id)
            & (files.c.path == statement.excluded.path),
        )
        async with self._operation():
            try:
                result = await self._db.execute(statement)
            except sa.exc.IntegrityError as exc:
                raise DestinationExistsError(
                    f"path is owned by another file: {file.namespace_id}:{file.path}"
                ) from exc
        if result.rowcount == 0:
            raise ConflictError(f"file {file.id} exists at another path; rename it instead")

    async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
        """Implement ``MetadataStore.get_file``."""
        async with self._operation(read_only=True):
            row = (
                await self._db.execute(select(files).where(files.c.namespace_id == namespace_id, files.c.path == path))
            ).first()
        if row is None:
            return None
        return self._row_to_file(row)

    async def get_file_by_id(self, *, file_id: str) -> FileMeta | None:
        """Implement ``MetadataStore.get_file_by_id``."""
        async with self._operation(read_only=True):
            row = (await self._db.execute(select(files).where(files.c.id == file_id))).first()
        return None if row is None else self._row_to_file(row)

    async def lock_files_for_update(self, *, file_ids: list[str]) -> list[FileMeta]:
        """Implement ``MetadataStore.lock_files_for_update`` with ``SELECT ... FOR UPDATE``.

        SQLite omits the lock clause, so there the call only reads the rows.
        """
        if not file_ids:
            return []
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(files).where(files.c.id.in_(file_ids)).order_by(files.c.id).with_for_update()
                )
            ).fetchall()
        return [self._row_to_file(row) for row in rows]

    async def rename_file(self, *, file_id: str, src: str, dst: str) -> None:
        """Implement ``MetadataStore.rename_file`` with one ``UPDATE`` that matches the file id, ``src``, and a live file."""
        await self._set_path(file_id=file_id, src=src, dst=dst, live_only=True)

    async def _set_path(self, *, file_id: str, src: str, dst: str, live_only: bool, **values: Any) -> None:
        """Move file ``file_id`` from ``src`` to ``dst`` with one ``UPDATE``, also setting ``values``.

        Raises:
            ConflictError: the file is not at ``src``, or with ``live_only`` is deleted, or no file has the id.
            DestinationExistsError: another file owns ``dst``.
        """
        conditions = [files.c.id == file_id, files.c.path == src]
        if live_only:
            conditions.append(files.c.is_deleted == False)  # noqa: E712
        async with self._operation():
            try:
                result = await self._db.execute(
                    update(files).where(*conditions).values(path=dst, parent_path=posixpath.dirname(dst), **values)
                )
            except sa.exc.IntegrityError as exc:
                raise DestinationExistsError(f"destination is already owned: {dst}") from exc
            if result.rowcount == 0:
                raise ConflictError(f"rename source changed for file {file_id}")

    async def rename_dir(self, *, namespace_id: str, src: str, dst: str) -> list[tuple[str, str, str]]:
        """Implement ``MetadataStore.rename_dir``.

        One query checks every destination before the first rename.  Each file then moves with
        ``rename_file``.  A failure partway rolls back with the enclosing transaction, or with
        this call when no transaction is bound.
        """
        async with self._operation():
            rows = (
                await self._db.execute(
                    select(files.c.id, files.c.path)
                    .where(
                        files.c.namespace_id == namespace_id,
                        path_startswith(files.c.path, prefix=src),
                        files.c.is_deleted == False,  # noqa: E712
                    )
                    .order_by(path_order(files.c.path))
                )
            ).fetchall()
            # Shorter source paths move first: when dst is an ancestor of src, a file's new path can
            # be the old path of a shorter source, which then has left it.
            moved = sorted(
                ((row.id, row.path, dst + row.path[len(src) :]) for row in rows), key=lambda item: len(item[1])
            )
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
            for file_id, old_path, new_path in moved:
                await self.rename_file(file_id=file_id, src=old_path, dst=new_path)
            return moved

    async def displace_to_trash(self, *, file_id: str, src: str, is_deleted: bool) -> FileMeta:
        """Implement ``MetadataStore.displace_to_trash`` with one ``UPDATE`` that matches the id, ``src``, and state."""
        trash_path = f"{TRASH_PREFIX}{file_id}/{posixpath.basename(src)}"
        async with self._operation():
            result = await self._db.execute(
                update(files)
                .where(files.c.id == file_id, files.c.path == src, files.c.is_deleted == is_deleted)
                .values(path=trash_path, parent_path=posixpath.dirname(trash_path), former_path=src)
            )
            if result.rowcount == 0:
                raise ConflictError(f"file {file_id} is no longer at {src} with is_deleted={is_deleted}")
            displaced = (await self._db.execute(select(files).where(files.c.id == file_id))).first()
        return self._row_to_file(displaced)

    async def restore_from_trash(self, *, file_id: str, src: str, dst: str) -> None:
        """Implement ``MetadataStore.restore_from_trash``."""
        await self._set_path(file_id=file_id, src=src, dst=dst, live_only=False, former_path=None)

    async def list_dir(
        self,
        *,
        namespace_id: str,
        directory: str,
        recursive: bool = False,
        after: str | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta], bool]:
        """Implement ``MetadataStore.list_dir``.

        ``read_rules`` are evaluated against ``former_path`` for a trash entry that has one.
        """
        scope_is_trash = in_trash(directory)
        predicates: list[Any] = [
            files.c.namespace_id == namespace_id,
            files.c.is_deleted == False,  # noqa: E712 — SQL boolean comparison
        ]
        if recursive:
            predicates.append(path_startswith(files.c.path, prefix=directory))
        else:
            predicates.append(files.c.parent_path == parent_key(directory))
        if not include_trash and not scope_is_trash:
            predicates.append(sa.not_(path_startswith(files.c.path, prefix=TRASH_PREFIX)))
        if read_rules is not None:
            predicates.append(sql_visible_predicate(read_rules, path_column=_permission_path()))
        if after is not None:
            predicates.append(path_order(files.c.path) > after)
        async with self._operation(read_only=True):
            rows = (
                await self._db.execute(
                    select(files).where(*predicates).order_by(path_order(files.c.path)).limit(limit + 1)
                )
            ).fetchall()
        return [self._row_to_file(row) for row in rows[:limit]], len(rows) > limit

    async def list_children(
        self,
        *,
        namespace_id: str,
        directory: str,
        after: tuple[str, bool] | None = None,
        limit: int,
        include_trash: bool = False,
        read_rules: list[Permission] | None = None,
    ) -> tuple[list[FileMeta | DirectoryEntry], bool]:
        """Implement ``MetadataStore.list_children`` in one query.

        A CTE ranks the files of each child ``(name, is_dir)`` by path and keeps the first, so
        ``limit`` counts children, not files.  ``read_rules`` are evaluated per file, against
        ``former_path`` for a trash entry that has one.
        """
        prefix = dir_prefix(directory)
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
            path_startswith(files.c.path, prefix=prefix),
        ]
        if not include_trash and not prefix.startswith(TRASH_PREFIX):
            predicates.append(sa.not_(path_startswith(files.c.path, prefix=TRASH_PREFIX)))
        if read_rules is not None:
            predicates.append(sql_visible_predicate(read_rules, path_column=_permission_path()))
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
        async with self._operation(read_only=True):
            rows = (await self._db.execute(statement)).fetchall()
        items: list[FileMeta | DirectoryEntry] = [
            DirectoryEntry(path=f"{prefix}{row._child_name}/") if row._child_is_dir else self._row_to_file(row)
            for row in rows[:limit]
        ]
        return items, len(rows) > limit

    async def list_search_files(
        self,
        *,
        namespace_id: str,
        scope: str,
        parent_dir: str | None = None,
        read_rules: list[Permission] | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[tuple[FileMeta, VersionMeta]], bool]:
        """Implement ``MetadataStore.list_search_files``.

        ``read_rules`` are evaluated against ``former_path`` for a trash entry that has one.
        """
        predicates = self._search_scope_predicates(
            scope, namespace_id=namespace_id, parent_dir=parent_dir, read_rules=read_rules
        )
        if after is not None:
            predicates.append(path_order(files.c.path) > after)
        statement = (
            select(files, *_prefixed_version_columns())
            .join(versions, versions.c.id == files.c.current_version_id)
            .where(*predicates)
            .order_by(path_order(files.c.path))
            .limit(limit + 1)
        )
        async with self._operation(read_only=True):
            rows = (await self._db.execute(statement)).fetchall()
        return [(self._row_to_file(row), self._prefixed_row_to_version(row)) for row in rows[:limit]], len(
            rows
        ) > limit

    @staticmethod
    def _search_scope_predicates(
        scope: str,
        *,
        namespace_id: str,
        parent_dir: str | None,
        read_rules: list[Permission] | None,
    ) -> list[Any]:
        """Return the predicates selecting live, non-tombstone search files in ``scope``.

        The caller joins ``versions`` on the file's current version.
        """
        predicates: list[Any] = [
            files.c.namespace_id == namespace_id,
            files.c.is_deleted == False,  # noqa: E712
            versions.c.is_tombstone == False,  # noqa: E712
            path_startswith(files.c.path, prefix=scope),
        ]
        if parent_dir is not None:
            predicates.append(files.c.parent_path == parent_key(parent_dir))
        if not in_trash(scope):
            predicates.append(sa.not_(path_startswith(files.c.path, prefix=TRASH_PREFIX)))
        if read_rules is not None:
            predicates.append(sql_visible_predicate(read_rules, path_column=_permission_path()))
        return predicates

    @classmethod
    def _visible_content_hashes(
        cls,
        scope: str,
        *,
        namespace_id: str,
        parent_dir: str | None,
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
            .where(
                *cls._search_scope_predicates(
                    scope, namespace_id=namespace_id, parent_dir=parent_dir, read_rules=read_rules
                )
            )
        )

    def _prefixed_row_to_version(self, row: sa.Row) -> VersionMeta:
        """Build a :class:`VersionMeta` from the ``v_``-prefixed version columns of a joined row."""
        mapping = row._mapping
        return self._row_to_version(
            SimpleNamespace(**{column.name: mapping[f"v_{column.name}"] for column in versions.c})
        )

    # --- Version operations ---

    async def put_version(
        self, *, version: VersionMeta, expected_version: int | None = None, expected_path: str | None = None
    ) -> None:
        """Implement ``MetadataStore.put_version``.

        With ``expected_version``, the pointer ``UPDATE`` carries the version check and runs
        before the version insert, so a mismatch inserts nothing.  Without it, the insert runs
        first.  ``expected_path`` joins the same ``UPDATE``; when no row matches, one read of the
        file's path tells a moved file (``VersionCollisionError``) from a version mismatch.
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
            on_path = [] if expected_path is None else [files.c.path == expected_path]
            if expected_version is None:
                # No condition on the version number; the VFS always publishes with one, so only
                # direct store callers reach this branch.
                await self._insert_version_row(version_values)
                result = await self._db.execute(
                    update(files)
                    .where(files.c.id == file_id, *on_path)
                    .values(
                        current_version_id=version.id,
                        current_version_number=version.version_number,
                        updated_at=now,
                        is_deleted=version.is_tombstone,
                    )
                )
                if result.rowcount == 0:
                    # Raise inside _operation(): the wrapper rolls back the version insert.
                    raise VersionCollisionError(f"file {file_id} is no longer at {expected_path}")
            else:
                # Compare-and-swap at the write site: advance the pointer only while the file is
                # still at expected_version. Zero matched rows => conflict. The CAS precedes the
                # version insert so a mismatch inserts nothing.
                result = await self._db.execute(
                    update(files)
                    .where(
                        files.c.id == file_id,
                        files.c.current_version_number == expected_version,
                        *on_path,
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
                    if expected_path is not None and await self._path_of(file_id) != expected_path:
                        raise VersionCollisionError(f"file {file_id} is no longer at {expected_path}")
                    raise ConflictError(f"CAS conflict: expected version {expected_version} for file {file_id}")
                await self._insert_version_row(version_values)

    async def _path_of(self, file_id: str) -> str | None:
        """Return the current path of file ``file_id`` in the bound operation, or ``None`` when it does not exist."""
        return await self._db.scalar(select(files.c.path).where(files.c.id == file_id))

    async def _insert_version_row(self, values: dict) -> None:
        """Insert a version row.

        Raises:
            VersionCollisionError: the file already has a version with this ``version_number``.
        """
        try:
            await self._db.execute(insert(versions).values(**values))
        except sa.exc.IntegrityError as exc:
            raise VersionCollisionError(
                f"version_number collision: file {values['file_id']} version {values['version_number']}"
            ) from exc

    async def get_version(self, *, file_id: str, version_number: int | None = None) -> VersionMeta | None:
        """Implement ``MetadataStore.get_version``."""
        stmt = (
            select(versions, files.c.path.label("_resolved_path"))
            .join(files, files.c.id == versions.c.file_id)
            .where(files.c.id == file_id)
        )
        if version_number is None:
            stmt = stmt.order_by(versions.c.version_number.desc()).limit(1)
        else:
            stmt = stmt.where(versions.c.version_number == version_number)
        async with self._operation(read_only=True):
            row = (await self._db.execute(stmt)).first()
        if row is None:
            return None
        return self._row_to_version(row)

    async def list_versions(
        self,
        *,
        file_id: str,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], bool]:
        """Implement ``MetadataStore.list_versions``."""
        stmt = select(versions).where(versions.c.file_id == file_id)
        if after is not None:
            stmt = stmt.where(versions.c.version_number < after)
        stmt = stmt.order_by(versions.c.version_number.desc()).limit(limit + 1)
        async with self._operation(read_only=True):
            rows = (await self._db.execute(stmt)).fetchall()
        return [self._row_to_version(row) for row in rows[:limit]], len(rows) > limit

    async def get_current_versions(self, *, namespace_id: str, file_ids: list[str]) -> dict[str, VersionMeta]:
        """Implement ``MetadataStore.get_current_versions``, querying ``file_ids`` in chunks of ``_ID_CHUNK``."""
        result: dict[str, VersionMeta] = {}
        for offset in range(0, len(file_ids), _ID_CHUNK):
            statement = (
                select(versions)
                .join(files, _current_version_of_file())
                .where(files.c.namespace_id == namespace_id, files.c.id.in_(file_ids[offset : offset + _ID_CHUNK]))
            )
            async with self._operation(read_only=True):
                rows = (await self._db.execute(statement)).fetchall()
            result.update((row.file_id, self._row_to_version(row)) for row in rows)
        return result

    async def list_files_for_reindex(
        self,
        *,
        namespace_id: str,
        scope: str,
        after: str | None,
        limit: int,
    ) -> list[FileMeta]:
        """Implement ``MetadataStore.list_files_for_reindex``."""
        predicates = [
            files.c.namespace_id == namespace_id,
            path_startswith(files.c.path, prefix=scope),
            files.c.is_deleted == False,  # noqa: E712
            *([] if in_trash(scope) else [sa.not_(path_startswith(files.c.path, prefix=TRASH_PREFIX))]),
        ]
        if after is not None:
            predicates.append(files.c.id > after)
        async with self._operation(read_only=True):
            rows = (
                await self._db.execute(select(files).where(*predicates).order_by(files.c.id).limit(limit))
            ).fetchall()
        return [self._row_to_file(row) for row in rows]

    # --- Permissions ---

    async def check_permission(self, *, principal_id: str, namespace_id: str, path: str, operation: str) -> bool:
        """Implement ``MetadataStore.check_permission``."""
        return allowed(
            await self.get_permissions(principal_id=principal_id, namespace_id=namespace_id),
            path=path,
            operation=operation,
        )

    async def get_permissions(self, *, principal_id: str, namespace_id: str) -> list[Permission]:
        """Implement ``MetadataStore.get_permissions``."""
        async with self._operation(read_only=True):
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
                created_at=parse_stored_utc(row.created_at),
            )
            for row in rows
        ]

    async def set_permission(self, *, permission: Permission) -> None:
        """Implement ``MetadataStore.set_permission`` with an upsert on the grant's key.

        The upsert absorbs a conflict on the key, so the only integrity error left is the
        identity key: another grant holds ``permission.id``, which raises ``ConflictError``.
        """
        require_canonical(permission.path_prefix, name="path_prefix")
        statement = self._upsert(
            permissions,
            values={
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
        async with self._operation():
            try:
                await self._db.execute(statement)
            except sa.exc.IntegrityError as exc:
                raise ConflictError(f"grant id {permission.id} belongs to another grant") from exc

    async def has_any_admin(self, *, namespace_id: str) -> bool:
        """Implement ``MetadataStore.has_any_admin``.

        The test for ``admin`` runs in Python over every grant row of the namespace.
        """
        async with self._operation(read_only=True):
            rows = (
                await self._db.execute(
                    select(permissions.c.operations).where(permissions.c.namespace_id == namespace_id)
                )
            ).fetchall()
        return any("admin" in set(row.operations) for row in rows)

    # --- Audit ---

    async def append_audit_event(self, *, event: AuditEvent) -> None:
        """Implement ``MetadataStore.append_audit_event``."""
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

    def native_text_search(self):
        """Return ``None``; subclasses that provide the capability override this."""
        return None

    async def update_search_artifact(self, *, version_id: str, provider_key: str, artifact: SearchArtifact) -> None:
        """Implement ``MetadataStore.update_search_artifact`` with one ``UPDATE`` that sets one key of ``search_meta``.

        The statement reads and writes the column in one row update, so concurrent calls for
        different provider keys keep each other's artifacts.
        """
        new_meta = self._search_meta_with_key(provider_key=provider_key, value=artifact.to_dict())
        async with self._operation():
            await self._db.execute(update(versions).where(versions.c.id == version_id).values(search_meta=new_meta))

    # --- Name resolution ---

    async def set_name(self, *, entity_type: str, entity_id: str, display_name: str) -> None:
        """Implement ``MetadataStore.set_name`` with an upsert on ``(entity_type, entity_id)``."""
        async with self._operation():
            try:
                await self._db.execute(
                    self._upsert(
                        names,
                        values={"entity_type": entity_type, "entity_id": entity_id, "display_name": display_name},
                        index_elements=["entity_type", "entity_id"],
                        set_=["display_name"],
                    )
                )
            except sa.exc.IntegrityError as exc:
                # The display-name unique constraint is the only IntegrityError reachable here;
                # the PK conflict is absorbed by the upsert's DO UPDATE above. Re-raise as
                # ConflictError inside _operation() so the wrapper rolls the failed statement
                # back, keeping the connection usable (on Postgres an aborted statement
                # otherwise poisons the transaction).
                raise ConflictError(
                    f"display name {display_name!r} is already in use for entity_type {entity_type!r}"
                ) from exc

    async def resolve_name(self, *, entity_type: str, display_name: str) -> str | None:
        """Implement ``MetadataStore.resolve_name``."""
        async with self._operation(read_only=True):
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
        *,
        policy: RetentionPolicy,
        namespace_id: str | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], str | None]:
        """Implement ``MetadataStore.list_reclaimable_versions``.

        The cursor names a file and, when the page ended inside its history, the last version
        number returned.  The next call revisits that file below that number.
        """
        # Versions only append, so the newest content version is the current one, or the last
        # content of a deleted file; keeping at least one means it always survives.
        keep_recent = max(policy.max_recent_versions, 1)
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
        async with self._operation(read_only=True):
            file_rows = (await self._db.execute(file_select)).fetchall()
            for file_row in file_rows[:limit]:
                resuming = (file_row.namespace_id, file_row.id) == (resume_namespace, resume_file_id)
                reclaimable += await self._reclaimable_in_file(
                    file_row.id,
                    namespace_id=file_row.namespace_id,
                    keep_recent=keep_recent,
                    keep_first_version=policy.keep_first_version,
                    below_version=below_version if resuming else None,
                    limit=limit - len(reclaimable),
                )
                if len(reclaimable) == limit:
                    last = reclaimable[-1]
                    return reclaimable, format_version_gc_cursor(
                        namespace_id=last.namespace_id, file_id=last.file_id, version_number=last.version_number
                    )
        if len(file_rows) <= limit:
            return reclaimable, None
        last_file = file_rows[limit - 1]
        return reclaimable, format_version_gc_cursor(
            namespace_id=last_file.namespace_id, file_id=last_file.id, version_number=None
        )

    async def _reclaimable_in_file(
        self,
        file_id: str,
        *,
        namespace_id: str,
        keep_recent: int,
        keep_first_version: bool,
        below_version: int | None,
        limit: int,
    ) -> list[VersionMeta]:
        """Return up to ``limit`` reclaimable versions of one file, newest first; call inside ``_operation``.

        The newest ``keep_recent`` content versions are kept, and version 1 when
        ``keep_first_version``.  ``below_version``, when set, keeps the result below that number.
        """
        content = sa.and_(
            versions.c.namespace_id == namespace_id,
            versions.c.file_id == file_id,
            versions.c.is_tombstone == False,  # noqa: E712 — SQL boolean comparison
        )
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
            return []
        predicates = [content, versions.c.version_number < threshold]
        if keep_first_version:
            predicates.append(versions.c.version_number != 1)
        if below_version is not None:
            predicates.append(versions.c.version_number < below_version)
        rows = (
            await self._db.execute(
                select(versions).where(*predicates).order_by(versions.c.version_number.desc()).limit(limit)
            )
        ).fetchall()
        return [self._row_to_version(row) for row in rows]

    async def list_files_for_gc(
        self,
        *,
        namespace_id: str | None,
        after: str | None,
        limit: int,
    ) -> tuple[list[FileMeta], str | None]:
        """Implement ``MetadataStore.list_files_for_gc``."""
        stmt = select(files)
        if namespace_id:
            stmt = stmt.where(files.c.namespace_id == namespace_id)
        if after is not None:
            after_namespace, after_file_id = parse_file_gc_cursor(after)
            stmt = stmt.where(sa.tuple_(files.c.namespace_id, files.c.id) > (after_namespace, after_file_id))
        async with self._operation(read_only=True):
            rows = (await self._db.execute(stmt.order_by(files.c.namespace_id, files.c.id).limit(limit))).fetchall()
        page = [self._row_to_file(row) for row in rows]
        cursor = (
            format_file_gc_cursor(namespace_id=page[-1].namespace_id, file_id=page[-1].id)
            if len(page) == limit
            else None
        )
        return page, cursor

    async def iter_versions_for_gc(
        self,
        *,
        namespace_id: str,
        file_id: str,
        after: tuple[datetime, int] | None = None,
    ) -> AsyncIterator[VersionMeta]:
        """Implement ``MetadataStore.iter_versions_for_gc``.

        The method reads pages of ``DEFAULT_PAGE_SIZE`` rows with a keyset on
        ``(created_at, version_number)`` and holds no cursor between pages, so the caller can
        delete yielded versions while it iterates.
        """
        position: tuple[str, int] | None = None if after is None else (require_utc(after[0]).isoformat(), after[1])
        while True:
            stmt = select(versions).where(
                versions.c.namespace_id == namespace_id,
                versions.c.file_id == file_id,
                versions.c.is_tombstone == False,  # noqa: E712 — SQL boolean comparison
            )
            if position is not None:
                stmt = stmt.where(sa.tuple_(versions.c.created_at, versions.c.version_number) > position)
            stmt = stmt.order_by(versions.c.created_at, versions.c.version_number).limit(DEFAULT_PAGE_SIZE)
            async with self._operation(read_only=True):
                rows = (await self._db.execute(stmt)).fetchall()
            for row in rows:
                yield self._row_to_version(row)
            if len(rows) < DEFAULT_PAGE_SIZE:
                return
            position = (rows[-1].created_at, rows[-1].version_number)

    async def delete_versions(self, *, version_ids: list[str]) -> int:
        """Implement ``MetadataStore.delete_versions`` in one ``DELETE`` that skips each file's protected versions.

        The statement checks each file's current version and newest content version as it deletes,
        so a version published after the caller chose ``version_ids`` is protected too.
        """
        if not version_ids:
            return 0
        newer = versions.alias("newer")
        current_version_id = (
            select(files.c.current_version_id).where(files.c.id == versions.c.file_id).scalar_subquery()
        )
        newest_content_number = (
            select(sa.func.max(newer.c.version_number))
            .where(newer.c.file_id == versions.c.file_id, sa.not_(newer.c.is_tombstone))
            .scalar_subquery()
        )
        async with self._operation():
            result = await self._db.execute(
                delete(versions).where(
                    versions.c.id.in_(version_ids),
                    versions.c.id != sa.func.coalesce(current_version_id, ""),
                    versions.c.version_number < newest_content_number,
                )
            )
        return result.rowcount

    async def has_version_references(self, *, content_hash: str) -> bool:
        """Implement ``MetadataStore.has_version_references``."""
        async with self._operation(read_only=True):
            row = (
                await self._db.execute(select(versions.c.id).where(versions.c.content_hash == content_hash).limit(1))
            ).first()
        return row is not None

    async def touch_blob(self, *, content_hash: str) -> bool:
        """Implement ``MetadataStore.touch_blob`` with one upsert.

        The conflict branch updates the row only while no live fence owns it.  A row count of
        zero means the hash is fenced.
        """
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

    async def retouch_blob_in_txn(self, *, content_hash: str) -> bool:
        """Implement ``MetadataStore.retouch_blob_in_txn``."""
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
        *,
        grace: timedelta,
        after: str | None,
        limit: int,
    ) -> list[str]:
        """Implement ``MetadataStore.list_reclaimable_blobs``."""
        predicates = [
            blobs.c.last_touched_at < database_utc_iso(-grace),
            _fence_released(),
            ~sa.exists(select(versions.c.id).where(versions.c.content_hash == blobs.c.content_hash)),
        ]
        if after is not None:
            predicates.append(blobs.c.content_hash > after)
        async with self._operation(read_only=True):
            rows = (
                await self._db.execute(
                    select(blobs.c.content_hash).where(*predicates).order_by(blobs.c.content_hash).limit(limit)
                )
            ).fetchall()
        return [row.content_hash for row in rows]

    async def claim_blob_for_reclaim(
        self,
        *,
        content_hash: str,
        owner: str,
        ttl: timedelta,
        grace: timedelta,
    ) -> bool:
        """Implement ``MetadataStore.claim_blob_for_reclaim`` with one ``UPDATE``.

        The ``UPDATE`` also refuses the claim while a version references the hash, which the
        protocol allows.
        """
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

    async def verify_and_renew_reclaim(self, *, content_hash: str, owner: str, ttl: timedelta) -> bool:
        """Implement ``MetadataStore.verify_and_renew_reclaim``."""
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

    async def clear_reclaim(self, *, content_hash: str, owner: str) -> None:
        """Implement ``MetadataStore.clear_reclaim``."""
        async with self._operation():
            await self._db.execute(
                update(blobs)
                .where(blobs.c.content_hash == content_hash, blobs.c.reclaim_owner == owner)
                .values(reclaim_owner=None, reclaim_expires_at=None)
            )

    async def delete_blob_row_if_owner(self, *, content_hash: str, owner: str) -> bool:
        """Implement ``MetadataStore.delete_blob_row_if_owner``."""
        async with self._operation():
            result = await self._db.execute(
                delete(blobs).where(blobs.c.content_hash == content_hash, blobs.c.reclaim_owner == owner)
            )
        return result.rowcount > 0

    async def list_registered_blob_hashes(self) -> list[str]:
        """Implement ``MetadataStore.list_registered_blob_hashes``."""
        async with self._operation(read_only=True):
            rows = (await self._db.execute(select(blobs.c.content_hash).order_by(blobs.c.content_hash))).fetchall()
        return [row.content_hash for row in rows]

    async def acquire_gc_lease(self, *, key: str, owner: str, ttl: timedelta) -> bool:
        """Implement ``MetadataStore.acquire_gc_lease``."""
        statement = self._dialect_insert(gc_leases).values(
            name=key,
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

    async def renew_gc_lease(self, *, key: str, owner: str, ttl: timedelta) -> bool:
        """Implement ``MetadataStore.renew_gc_lease``."""
        async with self._operation():
            result = await self._db.execute(
                update(gc_leases)
                .where(
                    gc_leases.c.name == key,
                    gc_leases.c.owner == owner,
                    gc_leases.c.expires_at > database_utc_iso(),
                )
                .values(expires_at=database_utc_iso(ttl))
            )
        return result.rowcount > 0

    async def release_gc_lease(self, *, key: str, owner: str) -> None:
        """Implement ``MetadataStore.release_gc_lease``."""
        async with self._operation():
            await self._db.execute(delete(gc_leases).where(gc_leases.c.name == key, gc_leases.c.owner == owner))

    async def get_gc_cursor(self, *, key: str) -> str | None:
        """Implement ``MetadataStore.get_gc_cursor``."""
        async with self._operation(read_only=True):
            return await self._db.scalar(select(gc_progress.c.cursor).where(gc_progress.c.name == key))

    async def set_gc_cursor(self, *, key: str, cursor: str | None) -> None:
        """Implement ``MetadataStore.set_gc_cursor``."""
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    gc_progress,
                    values={"name": key, "cursor": cursor},
                    index_elements=["name"],
                    set_=["cursor"],
                )
            )

    async def get_reindex_cursor(self, *, key: str) -> str | None:
        """Implement ``MetadataStore.get_reindex_cursor``."""
        async with self._operation(read_only=True):
            return await self._db.scalar(select(reindex_progress.c.cursor).where(reindex_progress.c.key == key))

    async def set_reindex_cursor(self, *, key: str, cursor: str | None) -> None:
        """Implement ``MetadataStore.set_reindex_cursor``."""
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    reindex_progress,
                    values={"key": key, "cursor": cursor},
                    index_elements=["key"],
                    set_=["cursor"],
                )
            )

    async def clear_reindex_cursor(self, *, key: str) -> None:
        """Implement ``MetadataStore.clear_reindex_cursor``."""
        async with self._operation():
            await self._db.execute(delete(reindex_progress).where(reindex_progress.c.key == key))

    async def get_index_profile(self, *, provider_key: str) -> tuple[str, set[str]] | None:
        """Implement ``MetadataStore.get_index_profile``."""
        async with self._operation(read_only=True):
            row = (
                await self._db.execute(select(index_profiles).where(index_profiles.c.provider_key == provider_key))
            ).first()
        if row is None:
            return None
        return row.serving_params_hash, set(row.accepted_params_hashes)

    async def set_index_profile(self, *, provider_key: str, serving: str, accepted: set[str]) -> None:
        """Implement ``MetadataStore.set_index_profile``."""
        values = {
            "provider_key": provider_key,
            "serving_params_hash": serving,
            "accepted_params_hashes": sorted(accepted),
        }
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    index_profiles,
                    values=values,
                    index_elements=["provider_key"],
                    set_=["serving_params_hash", "accepted_params_hashes"],
                )
            )

    # --- Entity persistence ---

    async def put_namespace(self, *, namespace: Namespace) -> None:
        """Implement ``MetadataStore.put_namespace``."""
        retention = (
            json.dumps(namespace.retention_policy.model_dump(), default=str) if namespace.retention_policy else None
        )
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    namespaces,
                    values={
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

    async def put_principal(self, *, principal: Principal) -> None:
        """Implement ``MetadataStore.put_principal``."""
        async with self._operation():
            await self._db.execute(
                self._upsert(
                    principals,
                    values={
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
        """Implement ``MetadataStore.transaction`` by binding one pooled connection to the current task.

        Calls made by the same task inside the block share that connection and commit together.
        """
        async with self._operation():
            yield

    # --- Row mapping helpers ---

    @staticmethod
    def _row_to_file(row: sa.Row) -> FileMeta:
        return FileMeta(
            id=row.id,
            namespace_id=row.namespace_id,
            path=row.path,
            current_version_id=row.current_version_id,
            current_version_number=row.current_version_number,
            created_at=parse_stored_utc(row.created_at),
            updated_at=parse_stored_utc(row.updated_at),
            is_deleted=bool(row.is_deleted),
            former_path=row.former_path,
        )

    @staticmethod
    def _row_to_version(row: sa.Row) -> VersionMeta:
        return VersionMeta(
            id=row.id,
            file_id=row.file_id,
            namespace_id=row.namespace_id,
            version_number=row.version_number,
            content_hash=row.content_hash,
            size=row.size,
            created_at=parse_stored_utc(row.created_at),
            created_by=row.created_by,
            is_tombstone=bool(row.is_tombstone),
            search_meta=row.search_meta if row.search_meta else {},
            parent_version_id=row.parent_version_id,
        )
