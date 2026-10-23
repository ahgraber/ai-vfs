"""The ``VFS`` class: the entry point that every file operation passes through.

``VFS`` checks the principal's grants, then coordinates the metadata store, the blob store, the search
pipeline, the execution providers, and the audit log.  The module also holds the private helpers that the
operations share: the trash-prefix rules, the publish and retry logic, and the move planning.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import importlib
import importlib.util
import logging
import posixpath
import tempfile
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, Mapping, Protocol, TypeVar
import uuid

import blake3
import setproctitle
from ulid import ULID

from vfs._paths import TRASH_PREFIX, dir_prefix, in_trash, require_canonical, require_file_path
from vfs._uris import MONGO_SCHEMES, POSTGRES_SCHEMES, SQLITE_PREFIX, local_blob_dir, scheme
from vfs.access.evaluate import allowed, prefix_matches
from vfs.config import VFSConfig
from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    IndexUnavailableError,
    NotFoundError,
    OperationBudgetExceededError,
    PathRefusedError,
    PermissionDeniedError,
    ReadBudgetExceededError,
    ReindexRequiredError,
    ResourceLimitExceededError,
    RetryableTransactionError,
    SearchTypeUnsupportedError,
    UnsupportedOperationError,
    VersionCollisionError,
)
from vfs.execution import registry
from vfs.execution.fs_ops import OperationCounter, RunDiagnostics, fs_operations_for
from vfs.execution.fs_port import SessionFsPort
from vfs.gc import GarbageCollector
from vfs.models import (
    AuditEvent,
    DirectoryEntry,
    FileMeta,
    FileStat,
    FullTextMatchMode,
    Namespace,
    Permission,
    Principal,
    SearchArtifact,
    SearchResult,
    SearchType,
    VersionMeta,
)
from vfs.observability.audit import (
    audit,
    audit_copy,
    audit_delete,
    audit_execute,
    audit_move,
    audit_namespace_creation,
    audit_permission_change,
    audit_rollback,
    audit_write,
)
from vfs.observability.tracing import (
    instrument_calls,
    record_blob_size,
    record_op,
    vfs_span,
)
from vfs.paging import Page, decode_cursor, encode_cursor
from vfs.protocols.blob import BlobStore
from vfs.protocols.execution import ExecutionProvider, ExecutionResult, ResourceLimits
from vfs.protocols.metadata import MetadataStore
from vfs.protocols.search import FindPredicates, NativeTextSearch
from vfs.search._indexing import IndexMaintenance, decode_for_index
from vfs.search._pipeline import SearchPipeline, SearchRun, search_bind, validated_search_start
from vfs.session import Session
from vfs.stores.cached_blob import CachedBlobStore
from vfs.stores.local_blob import LocalFSBlobStore
from vfs.stores.sqlite_metadata import SQLiteMetadataStore

_log = logging.getLogger(__name__)


# --- Store resolution ---

#: Adapters resolved lazily because they require an installable extra.
#: scheme -> (extra_name, driver_module, adapter_module, class_name).
#: Driver-backed adapters receive the full URI (SQLAlchemy/motor/aiobotocore parse it themselves).
_POSTGRES = ("postgres", "asyncpg", "vfs.stores.postgres_metadata", "PostgresMetadataStore")

_MONGO = ("mongo", "motor", "vfs.stores.mongo_metadata", "MongoMetadataStore")

_METADATA_OPTIONAL = {
    **dict.fromkeys(sorted(POSTGRES_SCHEMES), _POSTGRES),
    **dict.fromkeys(sorted(MONGO_SCHEMES), _MONGO),
}

_BLOB_OPTIONAL = {
    "s3": ("s3", "aiobotocore", "vfs.stores.s3_blob", "S3BlobStore"),
}


def _load_optional_adapter(scheme: str, *, spec: tuple[str, str, str, str]) -> type:
    """Import and return an optional adapter class, or raise a clear, actionable error.

    Both the driver and the adapter module are probed before import so neither a missing
    optional dependency nor an absent adapter module surfaces as an opaque
    ``ModuleNotFoundError``.
    """
    extra, driver, adapter_module, class_name = spec
    if importlib.util.find_spec(driver) is None:
        raise ImportError(
            f"{scheme!r} support requires the optional {extra!r} extra "
            f"(missing dependency {driver!r}). Install it with: pip install 'ai-vfs[{extra}]'"
        )
    if importlib.util.find_spec(adapter_module) is None:
        raise ImportError(
            f"{scheme!r} support is not available in this build of ai-vfs (adapter {adapter_module!r} is not present)."
        )
    module = importlib.import_module(adapter_module)
    return getattr(module, class_name)


# --- Telemetry ---


def _op_attrs(path: str, *, namespace_id: str, principal_id: str) -> dict[str, str]:
    """Return the span attributes of an operation on ``path`` in a namespace."""
    return {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id}


# --- Permissions and path guards ---

_OPERATION_TYPES: frozenset[str] = frozenset({"read", "write", "delete", "execute", "admin"})
"""The operation types of a permission rule (``OperationGranularity``), which ``require_permission`` checks."""

_TRASH_WRITE_REFUSAL = (
    "The trash holds only deleted files and cannot be written to. To edit a deleted file, restore it "
    "by moving it out of the trash, then edit it at the path you restored it to."
)

_TRASH_EXECUTE_REFUSAL = (
    "Code cannot run with the working directory in the trash. Change to a directory outside the trash "
    "first; deleted files can still be read by their trash paths."
)

_TRASH_GRANT_ADVICE = "Restore it by moving it out of the trash, then grant access on the path you restored it to."

_TRASH_GRANT_REFUSAL = (
    "Access cannot be granted on the trash: a deleted file keeps the access of the place it came from. "
    + _TRASH_GRANT_ADVICE
)


def _require_writable(path: str) -> None:
    """Reject a write to a path in the trash prefix, which holds only displaced files."""
    if in_trash(path):
        raise PathRefusedError(_TRASH_WRITE_REFUSAL)


def _require_runnable_cwd(cwd: str) -> None:
    """Reject a working directory in the trash prefix, which no ``execute`` grant can cover."""
    if in_trash(cwd):
        raise PathRefusedError(_TRASH_EXECUTE_REFUSAL)


def _require_grantable(path_prefix: str) -> None:
    """Reject a grant in the trash prefix, where access follows each entry's former path.

    The message names the entry's file name only, taken from ``path_prefix`` itself, so the
    refusal needs no storage access and reveals nothing about which entries exist.
    """
    if not in_trash(path_prefix):
        return
    segments = path_prefix.split("/")
    # An entry path ``/.trash/<id>/<name>`` splits into four or more segments ending in the name;
    # the trash root and an entry directory get the generic refusal.
    if len(segments) >= 4 and segments[-1]:
        raise PathRefusedError(f"{segments[-1]} is in the trash. {_TRASH_GRANT_ADVICE}")
    raise PathRefusedError(_TRASH_GRANT_REFUSAL)


def _governing_path(path: str, *, meta: FileMeta) -> str:
    """Return the path whose rules govern access to ``meta`` at ``path``.

    A trash entry is governed by the path it held before displacement, which every displacement
    records, so a rule on the trash prefix never exposes a displaced file.
    """
    return (meta.former_path or path) if in_trash(path) else path


# --- Publishing ---

_MAX_PUBLISH_ATTEMPTS: int = 5
"""Attempts, the first included, that write, copy, rollback, and delete make to publish a version.

An attempt is repeated when another writer made a different version current after the attempt
read the file, took the same version number, or created the path first, and (write, copy,
rollback) when GC fenced the content hash before publication.

``stat``, ``stat_many``, and ``lookup`` use the same budget to bound how many times they read a path whose
record and current version disagree: a reader only needs to outlast the writers' own retries.
"""

_FENCE_WAIT_BUDGET_SECONDS: float = 5.0
"""Total time a writer backs off on a live GC reclaim fence before raising ``ConflictError``."""

_FENCE_WAIT_INITIAL_SECONDS: float = 0.01
"""First backoff delay while a GC reclaim fence holds a hash; doubles per retry."""

_FENCE_WAIT_MAX_DELAY_SECONDS: float = 0.5
"""Largest single backoff delay while waiting on a GC reclaim fence."""


class _BlobFenceConflictError(Exception):
    """Internal signal that GC fenced a hash between registration and publication."""


def _new_file_meta(path: str, *, namespace_id: str) -> FileMeta:
    """Return a new ``FileMeta`` for ``path``; ``current_version_number`` 0 means no version exists yet."""
    now = datetime.now(timezone.utc)
    return FileMeta(
        namespace_id=namespace_id,
        path=path,
        current_version_id="",
        current_version_number=0,
        created_at=now,
        updated_at=now,
    )


def _next_tombstone(file_meta: FileMeta, *, principal_id: str, parent_version_id: str | None = None) -> VersionMeta:
    """Return the tombstone that follows ``file_meta``'s current version: no content, size 0."""
    return VersionMeta(
        id=str(ULID()),
        file_id=file_meta.id,
        namespace_id=file_meta.namespace_id,
        version_number=file_meta.current_version_number + 1,
        content_hash="",
        size=0,
        created_at=datetime.now(timezone.utc),
        created_by=principal_id,
        is_tombstone=True,
        parent_version_id=parent_version_id,
    )


# --- stat / list ---


class _ReadableCheck(Protocol):
    """Return whether the principal may read the file ``meta`` describes at ``path``."""

    def __call__(self, *, path: str, meta: FileMeta) -> bool: ...


def _child_key(child: FileMeta | DirectoryEntry) -> tuple[str, bool]:
    """Return the ``(name, is_dir)`` position of a ``list_children`` entry."""
    if isinstance(child, DirectoryEntry):
        return child.name, True
    return posixpath.basename(child.path), False


# --- move ---

_MAX_MOVE_TRANSACTION_ATTEMPTS: int = 3
"""Attempts, the first included, that a move makes while its transaction fails with ``RetryableTransactionError``
or a file takes a destination path between the move's decision and its rename; the move then raises
``ConflictError``."""

#: Reads of one path a move makes before it gives up on a holder that keeps leaving the path.
_MAX_HOLDER_READS = 3


class _DestinationTakenDuringMoveError(Exception):
    """Internal signal that a file took a destination path after the move decided its occupants.

    The move's own occupant check raises ``DestinationExistsError`` as a final answer; this signal
    comes only from the rename step, so the move can decide again in a new attempt.
    """


@dataclass(kw_only=True)
class _MovePlan:
    """The renames ``(file_id, src, dst)`` and occupants ``(file_id, path)`` a move intends."""

    renames: list[tuple[str, str, str]] = field(default_factory=list)
    occupants: list[tuple[str, str]] = field(default_factory=list)


def _grants_uniform_over_subtree(rules: list[Permission], *, prefix: str, operations: set[str]) -> bool:
    """Return whether every path under ``prefix`` allows ``operations``.

    Holds when the rule governing ``prefix`` allows them and no narrower rule below it
    takes any of them away. A rule in the trash prefix never counts: no move places a file
    in the trash, and a trash entry is governed by its former path.
    """
    if not all(allowed(rules, path=prefix, operation=operation) for operation in operations):
        return False
    return all(
        operations <= rule.operations
        for rule in rules
        if rule.path_prefix.rstrip("/") != prefix.rstrip("/")
        and prefix_matches(prefix, path=rule.path_prefix)
        and not in_trash(rule.path_prefix)
    )


def _still_at(file: FileMeta, *, locked: Mapping[str, FileMeta]) -> bool:
    """Return whether ``file`` is among the ``locked`` records with the path and deleted state it was read with."""
    current = locked.get(file.id)
    return current is not None and (current.path, current.is_deleted) == (file.path, file.is_deleted)


# --- search ---

_MAX_FULLTEXT_TERMS: int = 128
"""Maximum whitespace-split term count accepted for a FULLTEXT query.

ALL mode binds the whole query as one parameter regardless of count, but ANY mode grows one
SQL expression + bind parameter per term on both backends; this cap bounds that growth and
stays well below the PostgreSQL ~32767 bind-parameter ceiling that ANY would otherwise approach.
"""

_SEARCH_TYPES: frozenset[SearchType] = frozenset(
    {SearchType.GLOB, SearchType.FIND, SearchType.REGEX, SearchType.FULLTEXT}
)
"""The search types ``VFS.search`` serves."""


# --- iterate all ---

_T = TypeVar("_T")


# --- execute ---

#: The error message of a run that failed because a directory listing exceeded the ceiling.
_LISTING_REFUSED = "Directory listing exceeded max_result_items; list a subdirectory or narrow the path"


async def _run_until_timeout(
    run: Awaitable[ExecutionResult], *, timeout: float, diagnostics: RunDiagnostics
) -> ExecutionResult:
    """Await ``run`` within ``timeout``; a run that recorded a VFS failure before timing out raises that failure.

    A recorded failure ended the run's VFS work, but commands that make no VFS call keep
    running until the script ends, so the timeout can fire after the failure.
    """
    try:
        return await asyncio.wait_for(run, timeout=timeout)
    except TimeoutError:
        if diagnostics.failure is None:
            raise
        raise diagnostics.failure from None


def _apply_run_diagnostics(
    result: ExecutionResult, *, diagnostics: RunDiagnostics, provider: ExecutionProvider
) -> ExecutionResult:
    """Return ``result`` with the run's truncation flag and a failed run's stderr, failing a refused bash listing.

    A failed run with no stderr of its own gets the stderr it wrote before the failure, or the
    truncation notices it recorded when its timeout cancelled it.

    A bash command can catch the FS-port's listing refusal (``du`` does) and still exit 0 or non-zero,
    which would turn a refused listing into a partial result that looks complete.  A
    Python run keeps the ordinary contract: code that catches the error handled it.
    """
    result = replace(result, output_truncated=result.output_truncated or diagnostics.output_truncated)
    if not result.success and not result.stderr:
        result = replace(result, stderr=diagnostics.stderr or "".join(diagnostics.notices))
    if (
        diagnostics.listing_refused
        and (result.success or result.error_type == "nonzero_exit")
        and provider.capabilities().language == "bash"
    ):
        result = replace(result, success=False, error_type="budget_exceeded", error_message=_LISTING_REFUSED)
    return result


# --- Namespaces and grants ---

#: Name entity type under which ``bootstrap_admin`` claims a namespace, with the namespace id as the name.
_BOOTSTRAP_CLAIM = "bootstrap"


class VFS:
    """A versioned file system for AI agents, with a permission check on every call, backed by two stores.

    Each file lives in a namespace at an absolute path, such as ``/docs/a.md``.  Each call names
    a principal, and the VFS checks that principal's grants.  A grant gives operations (``read``,
    ``write``, ``delete``, ``execute``, or ``admin``) on a path prefix.  Each write creates a
    version.  Earlier versions stay readable, and :meth:`rollback` restores one.  A delete adds a
    tombstone, a version that marks the file deleted.  The VFS keeps file metadata in a metadata
    store and file content in a blob store.

    A :class:`Session` holds a namespace, a principal, and a working directory, for code that works in one namespace as
    one principal.  Configure the stores with :class:`VFSConfig`.  Call :meth:`initialize` before the first operation
    and :meth:`close` when done.

    Notes:
        The ``admin`` operation lets a principal manage grants.  It does not read or write files.
        An admin that reads or writes files needs a grant that includes those operations.

        The VFS does not shorten what it returns: :meth:`read` returns the whole file, and a
        search match holds the whole matched line.  A tool that passes results to a model must
        shorten them first.

    Examples:
        ```python
        import asyncio

        from vfs import VFS, VFSConfig


        async def main() -> None:
            config = VFSConfig(
                metadata_store_uri="sqlite:///./demo.db",
                blob_store_uri="./demo_blobs/",
            )
            vfs = VFS(config)
            await vfs.initialize()
            try:
                ns = await vfs.create_namespace("demo", principal_id="system")
                admin = await vfs.create_principal("admin", principal_type="user")
                await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
                await vfs.grant(
                    grantor_id=admin.id,
                    grantee_id=admin.id,
                    namespace_id=ns.id,
                    path_prefix="/",
                    operations={"admin", "read", "write", "delete", "execute"},
                )
                await vfs.write("/docs/a.md", namespace_id=ns.id, principal_id=admin.id, data=b"hello")
                print(await vfs.read("/docs/a.md", namespace_id=ns.id, principal_id=admin.id))
            finally:
                await vfs.close()


        asyncio.run(main())
        ```

    See Also:
        Session: work in one namespace as one principal, with a working directory.
        paging: how pages and cursors work.
    """

    # --- Lifecycle ---

    def __init__(self, config: VFSConfig | None = None) -> None:
        self._config = config or VFSConfig()
        self._meta = self._resolve_metadata_store()
        self._blob = self._resolve_blob_store()
        # Store calls made inside an operation get child spans; the native text search
        # capability exists only after initialize(), which instruments it.
        if self._config.otel_enabled:
            instrument_calls(self._meta, prefix="metadata", protocol=MetadataStore)
            instrument_calls(self._blob, prefix="blob", protocol=BlobStore)

    def _resolve_metadata_store(self):
        uri = self._config.metadata_store_uri
        if uri.startswith(SQLITE_PREFIX):
            return SQLiteMetadataStore(uri[len(SQLITE_PREFIX) :], pool_size=1)
        spec = _METADATA_OPTIONAL.get(scheme(uri))
        if spec is not None:
            adapter = _load_optional_adapter(scheme(uri), spec=spec)
            if spec is _POSTGRES:
                return adapter(uri, pool_size=self._config.metadata_pool_size)
            return adapter(uri)
        supported = ", ".join([SQLITE_PREFIX, *(f"{scheme}://" for scheme in _METADATA_OPTIONAL)])
        raise ValueError(f"Unsupported metadata URI {uri!r}. Supported: {supported}")

    def _resolve_blob_store(self):
        uri = self._config.blob_store_uri
        directory = local_blob_dir(uri)
        if directory is not None:
            return self._maybe_wrap_cache(LocalFSBlobStore(directory), local=True)
        spec = _BLOB_OPTIONAL.get(scheme(uri))
        if spec is not None:
            store = _load_optional_adapter(scheme(uri), spec=spec)(uri)
            return self._maybe_wrap_cache(store, local=False)
        supported = ", ".join(["a directory path", "file:///", *(f"{scheme}://" for scheme in _BLOB_OPTIONAL)])
        raise ValueError(f"Unsupported blob URI {uri!r}. Supported: {supported}")

    def _maybe_wrap_cache(self, store, *, local: bool):
        cache_enabled = self._config.blob_cache_enabled
        if cache_enabled is None:
            if local:
                return store
            cache_enabled = True
        if not cache_enabled:
            return store
        cache_dir = self._config.blob_cache_dir or tempfile.mkdtemp(prefix="vfs-cache-")
        return CachedBlobStore(store, cache_dir=cache_dir, max_size_mb=self._config.blob_cache_max_size_mb)

    async def initialize(self, *, set_proc_title: bool = False) -> None:
        """Initialize the metadata store; it must be called once, before the first operation.

        SQL and SQLite stores create their schema, and MongoDB creates its indexes.  A PostgreSQL store
        creates nothing and checks the schema.  With ``set_proc_title=True``, the process title
        becomes ``"ai-vfs: service"``.

        Raises:
            RuntimeError: the PostgreSQL schema is not at the required revision; run ``ai-vfs-migrate``.
        """
        await self._meta.initialize()
        nts = self._meta.native_text_search()
        if self._config.otel_enabled and nts is not None:
            instrument_calls(nts, prefix="search", protocol=NativeTextSearch)
        if set_proc_title:
            setproctitle.setproctitle("ai-vfs: service")

    async def close(self) -> None:
        """Close the metadata store, then the blob store; it must be called once, when the VFS is no longer needed."""
        await self._meta.close()
        await self._blob.close()

    @property
    def _indexing(self) -> IndexMaintenance:
        """Native text index maintenance over this instance's stores."""
        return IndexMaintenance(self._meta, blob=self._blob)

    # --- Telemetry ---

    @contextmanager
    def _op(self, operation: str, *, attrs: dict[str, Any], child_spans: bool = True) -> Iterator[Any]:
        """Open the timed ``vfs.<operation>`` span and record the operation metric on normal exit.

        Yields the span (``None`` when OTel is disabled).  An exception leaves the span
        without recording the metric.  The metric carries the span's ``vfs.namespace``
        attribute when it has one, and no other attribute.
        """
        t0 = time.monotonic()
        with vfs_span(operation, attrs=attrs, otel_enabled=self._config.otel_enabled, child_spans=child_spans) as span:
            yield span
            metric_attrs = {"vfs.namespace": attrs["vfs.namespace"]} if "vfs.namespace" in attrs else {}
            record_op(
                operation,
                duration_ms=(time.monotonic() - t0) * 1000,
                attrs=metric_attrs,
                otel_enabled=self._config.otel_enabled,
            )

    # --- Permissions ---

    async def require_permission(self, path: str, *, namespace_id: str, principal_id: str, operation: str) -> None:
        """Return when ``principal_id`` may perform ``operation`` on ``path``; raise the error an operation would.

        ``operation`` is ``read``, ``write``, ``delete``, ``execute``, or ``admin``.  The check is
        the one the matching VFS operation makes on that single path.  For ``execute``, ``path``
        is the working directory of the run, with or without its trailing slash, and the principal
        needs ``read`` on it as well.
        The call changes nothing and returns ``None``.

        A trash path is checked against the path its file held before it moved to the trash.  A principal
        that may not use a trash path, and a trash path that no file holds, get the same
        ``NotFoundError``, so the error does not reveal which entries exist.

        Raises:
            ValueError: ``operation`` is not one of the five types, or ``path`` is not canonical.
                ``write``, ``execute``, and ``admin`` on a trash path also raise ``ValueError``.
                Every ``ValueError`` is raised before any storage access.
            PermissionDeniedError: the principal has no grant of ``operation`` on ``path``.
            NotFoundError: ``path`` is in the trash, and the principal may not use it or no file holds it.

        """
        if operation not in _OPERATION_TYPES:
            raise ValueError(f"operation must be one of {sorted(_OPERATION_TYPES)}, got {operation!r}")
        require_canonical(path)
        if operation == "write":
            _require_writable(path)
        elif operation == "execute":
            _require_runnable_cwd(path)
        elif operation == "admin":
            _require_grantable(path)
        with self._op(
            "require_permission", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)
        ):
            # ``execute`` takes ``path`` as the run's working directory, so both slash forms check alike.
            checked = dir_prefix(path) if operation == "execute" else path
            await self._require_perm(
                checked, principal_id=principal_id, namespace_id=namespace_id, operation=operation
            )
            if operation == "execute":
                # A run also reads its cwd: execute binds its session there with cd, which checks read.
                await self._require_perm(
                    dir_prefix(path), principal_id=principal_id, namespace_id=namespace_id, operation="read"
                )

    async def _require_perm(self, path: str, *, principal_id: str, namespace_id: str, operation: str) -> None:
        """Raise unless ``principal_id`` may perform ``operation`` on ``path``.

        A trash entry is governed by the path it held before displacement, so a rule on the
        trash prefix never exposes a displaced file.  Deciding that needs the entry itself, so a
        trash path the principal may not use and one that does not exist both raise the same
        ``NotFoundError``; a different error would reveal which entries exist.  The trash root is
        readable by every principal; listing it shows only the entries the principal may read.

        Raises:
            PermissionDeniedError: the principal lacks ``operation`` on a path outside the trash.
            NotFoundError: a trash path does not exist or the principal may not use it, or a trash
                directory holds no entry the principal may read.
        """
        if operation == "read" and dir_prefix(path) == TRASH_PREFIX:
            return
        if in_trash(path) and path.endswith("/") and operation == "read":
            # A trash directory holds no record of its own; it is readable when it holds an
            # entry the principal may read.
            if not await self._has_visible_file_beneath(path, principal_id=principal_id, namespace_id=namespace_id):
                raise NotFoundError(f"Not found: {namespace_id}:{path}")
            return
        if in_trash(path):
            entry = await self._meta.get_file(namespace_id=namespace_id, path=path)
            if entry is None or not await self._meta.check_permission(
                principal_id=principal_id,
                namespace_id=namespace_id,
                path=_governing_path(path, meta=entry),
                operation=operation,
            ):
                raise NotFoundError(f"Not found: {namespace_id}:{path}")
            return
        if not await self._meta.check_permission(
            principal_id=principal_id, namespace_id=namespace_id, path=path, operation=operation
        ):
            raise PermissionDeniedError(f"Principal {principal_id!r} lacks {operation!r} on {namespace_id}:{path}")

    async def _has_visible_file_beneath(self, prefix: str, *, principal_id: str, namespace_id: str) -> bool:
        """Return whether a live file the principal may read lies beneath the directory ``prefix``.

        One row settles it, under the same pruning ``list`` applies (``InvisiblePruning``).
        """
        rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)
        visible, _ = await self._meta.list_dir(
            namespace_id=namespace_id, directory=prefix, recursive=True, limit=1, read_rules=rules
        )
        return bool(visible)

    # --- Page limits ---

    def _page_limit(self, limit: int | None) -> int:
        """Return the page size for a collection call, refusing a limit outside 1..page_max."""
        page_limit = self._config.page_size if limit is None else limit
        if page_limit < 1 or page_limit > self._config.page_max:
            raise ValueError(f"limit must be between 1 and {self._config.page_max}")
        return page_limit

    # --- Publishing (shared by write, copy, delete, rollback) ---

    async def _publish_with_retries(
        self,
        attempt: Callable[[int], Awaitable[VersionMeta]],
        *,
        content_hash: str,
        refresh: Callable[[], Awaitable[None]],
        expected_version: int | None,
    ) -> VersionMeta:
        """Run ``attempt(n)`` until it publishes, retrying the races a publish can lose.

        A content hash fenced by GC runs ``refresh`` and retries; when no attempt is left it
        raises ``ConflictError``.  A ``VersionCollisionError`` retries unless the caller passed
        ``expected_version`` or no attempt is left.  Each attempt re-reads what it publishes
        onto, so a retry uses the version that became current.
        """
        for n in range(_MAX_PUBLISH_ATTEMPTS):
            try:
                return await attempt(n)
            except _BlobFenceConflictError as exc:
                if n == _MAX_PUBLISH_ATTEMPTS - 1:
                    raise ConflictError(f"content hash remained fenced during publication: {content_hash}") from exc
                await refresh()
            except VersionCollisionError:
                if expected_version is not None or n == _MAX_PUBLISH_ATTEMPTS - 1:
                    raise
        raise AssertionError("the last attempt returns or raises")

    async def _publish(self, version: VersionMeta, *, observed: FileMeta, expected_version: int | None = None) -> None:
        """Publish ``version`` and make it current only while the file is still at a known version.

        ``observed`` is the file record this attempt read (a new record at version 0 for a
        file it creates).  With ``expected_version`` the caller's value is the condition, and
        a mismatch raises ``ConflictError``.  Without it the condition is the observed current
        version number: a mismatch means another version became current first, or the file is
        gone, and it raises ``VersionCollisionError`` so the caller's retry loop re-reads the
        path.  A stale publish therefore never replaces a newer current version, even when GC
        has reclaimed the row of the version number the stale write would duplicate.  Every
        publish also requires the file to be still at ``observed.path``.  When a concurrent move
        took the file elsewhere, a publish without ``expected_version`` raises
        ``VersionCollisionError``, so the retry loop resolves the path again and publishes on the
        file that holds it; with ``expected_version`` it raises ``ConflictError``, because the path
        no longer holds the file at that version.  ``RetryableTransactionError`` from the store
        reaches the caller unchanged: it reports a failed transaction, not a version race.
        """
        if expected_version is not None:
            # The version is numbered from the read.  A read that is not at expected_version would
            # let the compare-and-swap succeed on a version number the read did not see.
            if observed.current_version_number != expected_version:
                raise ConflictError(
                    f"{observed.namespace_id}:{observed.path} is at version {observed.current_version_number}, "
                    f"not {expected_version}"
                )
            try:
                await self._meta.put_version(
                    version=version, expected_version=expected_version, expected_path=observed.path
                )
            except VersionCollisionError as exc:
                current = await self._meta.get_file_by_id(file_id=version.file_id)
                if current is not None and current.path == observed.path:
                    raise
                raise ConflictError(
                    f"{observed.namespace_id}:{observed.path} no longer holds the file at version {expected_version}"
                ) from exc
            return
        observed_number = observed.current_version_number
        try:
            await self._meta.put_version(
                version=version, expected_version=observed_number, expected_path=observed.path
            )
        except RetryableTransactionError:
            raise
        except ConflictError as exc:
            raise VersionCollisionError(
                f"file {version.file_id} is no longer at version {observed_number}; another version became current"
            ) from exc

    async def _create_file(self, file_meta: FileMeta, *, expected_version: int | None) -> None:
        """Create the file record for a publish that found its path free.

        Another writer can create the path first.  Without ``expected_version`` that raises
        ``VersionCollisionError``, so the caller's retry loop re-reads the path and publishes
        the next version of the file the other writer created; with it,
        ``DestinationExistsError`` reaches the caller.
        """
        try:
            await self._meta.put_file(file=file_meta)
        except DestinationExistsError as exc:
            if expected_version is not None:
                raise
            raise VersionCollisionError(
                f"{file_meta.namespace_id}:{file_meta.path} was created by another writer"
            ) from exc

    async def _register_and_put_blob(self, content_hash: str, *, data: bytes) -> None:
        """Register a hash before storing bytes, waiting out a GC fence within the budget."""
        await self._touch_within_fence_wait_budget(content_hash)
        await self._blob.put(content_hash=content_hash, data=data)
        record_blob_size(len(data), otel_enabled=self._config.otel_enabled)

    async def _retouch_blob_or_raise(self, content_hash: str) -> None:
        """Retouch a hash in the active transaction or signal a fence conflict."""
        if not await self._meta.retouch_blob_in_txn(content_hash=content_hash):
            raise _BlobFenceConflictError

    async def _touch_and_verify_existing_blob(self, content_hash: str) -> None:
        """Refresh an already referenced blob before publishing another reference.

        GC may have reclaimed the hash after the caller read the version that references it;
        the touch then re-registers the hash without bytes. The fresh touch keeps GC from
        claiming the hash again within the grace window, so a byte check made after it holds
        until the new version publishes, provided the publish finishes within
        ``gc_blob_grace_seconds``.
        """
        await self._touch_within_fence_wait_budget(content_hash)
        if not await self._blob.exists(content_hash=content_hash):
            raise NotFoundError(f"content was reclaimed before it could be referenced again: {content_hash}")

    async def _touch_within_fence_wait_budget(self, content_hash: str) -> None:
        """Register or refresh a hash, waiting while a GC reclaim fence holds it.

        A live fence normally clears within one blob delete, when GC removes the row and the
        next touch re-creates it; the fence only persists to its ttl when the GC worker died.
        The writer therefore backs off up to ``_FENCE_WAIT_BUDGET_SECONDS`` and then raises
        ``ConflictError`` rather than blocking a write call for the whole fence ttl.
        """
        waited = 0.0
        delay = _FENCE_WAIT_INITIAL_SECONDS
        while not await self._meta.touch_blob(content_hash=content_hash):
            if waited >= _FENCE_WAIT_BUDGET_SECONDS:
                raise ConflictError(f"content hash is fenced for reclamation: {content_hash}")
            await asyncio.sleep(delay)
            waited += delay
            delay = min(delay * 2, _FENCE_WAIT_MAX_DELAY_SECONDS)

    # --- stat / list ---

    async def stat(self, path: str, *, namespace_id: str, principal_id: str) -> FileStat:
        """Return the file record and its current version's size, reading no blob.

        A deleted file returns a ``FileStat`` whose ``is_deleted`` is true.

        Raises:
            ValueError: ``path`` is not canonical or ends in ``/``.
            PermissionDeniedError: the principal may not read ``path``.
            NotFoundError: no file holds ``path``, or its file has no current version yet.
            ConflictError: the file kept changing while it was read.

        See Also:
            lookup: probe a path, where absence is ``None``.
            stat_many: stat several paths in one operation.
        """
        require_file_path(path)
        with self._op("stat", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            return await self._file_stat(path, namespace_id=namespace_id, principal_id=principal_id)

    async def lookup(self, path: str, *, namespace_id: str, principal_id: str) -> FileStat | DirectoryEntry | None:
        """Return what is at ``path``: the file's ``FileStat``, a ``DirectoryEntry``, or ``None``.

        Unlike :meth:`stat`, absence is ``None``, not an error, so use this to probe a path.
        Without a trailing ``/``, a live file at ``path`` wins over a directory of the same
        name.  With a trailing ``/``, only a directory is reported.  A deleted file is treated as
        absent.  The root and the trash root are directories for every principal.

        Raises:
            ValueError: ``path`` is not canonical.
            PermissionDeniedError: ``path`` has no trailing ``/``, the principal may not read it,
                and the principal may not read a directory at that path.

        Notes:
            The path check runs before any storage access.  The permission error does not depend on whether a file
                holds ``path``.  A directory is reported only when the principal may read a live file beneath it. A
                trash path the principal may not use is ``None``.

        See Also:
            stat: report a file, raising ``NotFoundError`` when there is none.
        """
        require_canonical(path)
        prefix = dir_prefix(path)
        with self._op("lookup", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            denied: PermissionDeniedError | None = None
            if not path.endswith("/"):
                try:
                    file_stat = await self._file_stat(path, namespace_id=namespace_id, principal_id=principal_id)
                except NotFoundError:
                    pass  # no file, or a trash path the principal may not use
                except PermissionDeniedError as exc:
                    # The bare path may be denied while a directory beneath it is readable,
                    # as under a grant on "/proj/"; the directory answers, else the denial does.
                    denied = exc
                else:
                    if not file_stat.is_deleted:
                        return file_stat
            if prefix in ("/", TRASH_PREFIX) or await self._has_visible_file_beneath(
                prefix, principal_id=principal_id, namespace_id=namespace_id
            ):
                return DirectoryEntry(path=prefix)
            if denied is not None:
                raise denied
            return None

    async def _file_stat(self, path: str, *, namespace_id: str, principal_id: str) -> FileStat:
        """Return ``stat``'s result inside the caller's span; raises as ``stat`` does."""
        await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="read")
        stats = await self._current_stats([path], namespace_id=namespace_id, readable=lambda *, path, meta: True)
        if path not in stats:
            raise NotFoundError(f"File not found: {namespace_id}:{path}")
        return stats[path]

    async def stat_many(self, paths: list[str], *, namespace_id: str, principal_id: str) -> dict[str, FileStat]:
        """Return :meth:`stat` of each path the principal may read, keyed by path, as one operation.

        A path that is missing, or that the principal may not read, is absent from the result.
        The result does not tell the two apart, as :meth:`list` does not.

        Raises:
            ValueError: more than ``VFSConfig.page_max`` paths, or a path is not canonical or ends in ``/``.
            ConflictError: a file kept changing on every attempt to read its current version.

        Notes:
            The ``ValueError`` checks run before any storage access.  The call reads the principal's grants once, reads
                one record for each path, and reads the current versions in one batch.
        """
        if len(paths) > self._config.page_max:
            raise ValueError(f"stat_many accepts at most {self._config.page_max} paths, got {len(paths)}")
        for path in paths:
            require_file_path(path)
        common = dir_prefix(posixpath.commonpath([posixpath.dirname(path) for path in paths])) if paths else "/"
        with self._op("stat_many", attrs=_op_attrs(common, namespace_id=namespace_id, principal_id=principal_id)):
            rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)

            def readable(*, path: str, meta: FileMeta) -> bool:
                return allowed(rules, path=_governing_path(path, meta=meta), operation="read")

            return await self._current_stats(paths, namespace_id=namespace_id, readable=readable)

    async def _current_stats(
        self, paths: list[str], *, namespace_id: str, readable: _ReadableCheck
    ) -> dict[str, FileStat]:
        """Return the record and current size of the file at each path that ``readable`` accepts.

        A record and its current version are separate reads, so a write between them makes
        them disagree; such a path is read again, at most ``_MAX_PUBLISH_ATTEMPTS`` times in
        all, and then ``ConflictError`` is raised.  A path with no file, or whose file has no
        current version (a file a non-transactional store created but did not yet publish),
        is absent.
        """
        result: dict[str, FileStat] = {}
        pending = list(dict.fromkeys(paths))
        for _ in range(_MAX_PUBLISH_ATTEMPTS):
            records: dict[str, FileMeta] = {}
            for path in pending:
                meta = await self._meta.get_file(namespace_id=namespace_id, path=path)
                if meta is not None and readable(path=path, meta=meta):
                    records[path] = meta
            versions = await self._meta.get_current_versions(
                namespace_id=namespace_id, file_ids=[meta.id for meta in records.values()]
            )
            pending = []
            for path, meta in records.items():
                version = versions.get(meta.id)
                if version is None:
                    continue
                if version.id != meta.current_version_id:
                    pending.append(path)
                    continue
                result[path] = FileStat(**meta.model_dump(), size=version.size)
            if not pending:
                return result
        raise ConflictError(f"{namespace_id}:{pending[0]} changed on every attempt to read its current version")

    async def list(
        self,
        directory: str,
        *,
        namespace_id: str,
        principal_id: str,
        recursive: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[FileMeta]:
        """Return one page of the live files in ``directory`` that the principal may read, in byte order of path.

        ``directory`` names the same directory with or without its trailing slash, and matches whole
        path segments: ``/src`` lists ``/src/a.py`` and never ``/src2/a.py``.  By default the page
        holds the files directly in ``directory``.  With ``recursive=True`` it holds the files in
        every directory beneath it as well.  A deleted file (a tombstone) is not
        listed.  A file the principal may not read is left out, and the page does not show that any
        file was left out.  A directory the principal may not read lists as empty.  The trash is
        listed only when ``directory`` is in the trash.

        ``limit`` defaults to ``VFSConfig.page_size``.  Paging and cursors work as the ``paging``
        page describes.  A cursor works only with the same namespace, principal, ``directory``, and
        ``recursive``.

        Raises:
            ValueError: ``directory`` is not canonical, ``limit`` is outside 1 to ``VFSConfig.page_max``,
                or ``cursor`` is malformed or came from a different call.

        See Also:
            list_children: list the files and the child directories of one directory.
            iter_list: consume every page.
            paging: how pages and cursors work.

        Examples:
            ```python
            page = await vfs.list("/docs", namespace_id=ns.id, principal_id=admin.id, recursive=True)
            paths = [meta.path for meta in page.items]
            ```
        """
        require_canonical(directory)
        page_limit = self._page_limit(limit)
        bind = {
            "namespace": namespace_id,
            "principal": principal_id,
            "path": dir_prefix(directory),
            "recursive": recursive,
        }
        after = decode_cursor(cursor, op="list", bind=bind)[0] if cursor is not None else None
        with self._op("list", attrs=_op_attrs(directory, namespace_id=namespace_id, principal_id=principal_id)):
            rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)
            result, has_more = await self._meta.list_dir(
                namespace_id=namespace_id,
                directory=dir_prefix(directory),
                recursive=recursive,
                after=after,
                limit=page_limit,
                read_rules=rules,
            )
        next_cursor = encode_cursor("list", bind=bind, key=[result[-1].path]) if has_more else None
        return Page(items=result, next_cursor=next_cursor)

    async def list_children(
        self,
        directory: str,
        *,
        namespace_id: str,
        principal_id: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[FileMeta | DirectoryEntry]:
        """Return one page of the files and the child directories directly in ``directory``.

        A file is a ``FileMeta`` and a child directory is a ``DirectoryEntry``.  Files and directories
        interleave by name in byte order, and a file comes before a directory of the same name.
        A child directory appears once, and only when it holds a live file the principal may read.
        A deleted file is not listed.

        ``limit`` defaults to ``VFSConfig.page_size``.  A cursor works only with the same namespace,
        principal, and ``directory``.

        Raises:
            ValueError: ``directory`` is not canonical, ``limit`` is outside 1 to ``VFSConfig.page_max``,
                or ``cursor`` is malformed or came from a different call.

        See Also:
            list: list the files only, and descend into subdirectories.
            iter_children: consume every page.
            paging: how pages and cursors work.
        """
        require_canonical(directory)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": dir_prefix(directory)}
        after = tuple(decode_cursor(cursor, op="list_children", bind=bind)) if cursor is not None else None
        with self._op(
            "list_children", attrs=_op_attrs(directory, namespace_id=namespace_id, principal_id=principal_id)
        ):
            rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)
            children, has_more = await self._meta.list_children(
                namespace_id=namespace_id, directory=directory, after=after, limit=page_limit, read_rules=rules
            )
        next_cursor = (
            encode_cursor("list_children", bind=bind, key=list(_child_key(children[-1]))) if has_more else None
        )
        return Page(items=children, next_cursor=next_cursor)

    # --- write ---

    async def write(
        self,
        path: str,
        *,
        namespace_id: str,
        principal_id: str,
        data: bytes,
        expected_version: int | None = None,
    ) -> VersionMeta:
        """Write ``data`` to ``path`` as a new immutable version, and return that version.

        A write to a path that holds no file creates the file at version 1.  A write to a deleted
        file creates a new version after the deletion.

        With ``expected_version``, the write applies only while the path's current version number
        equals it.  Use ``0`` for a path that must not exist yet.  Without ``expected_version``,
        a race with another writer is retried.

        Raises:
            ValueError: ``path`` is not canonical or ends in ``/``, or lies in the trash prefix.
            PermissionDeniedError: the principal has no ``write`` grant on ``path``.
            ConflictError: ``expected_version`` does not match the current version number, or
                garbage collection kept reclaiming the content on every attempt.
            VersionCollisionError: another writer took the version number.
            DestinationExistsError: ``expected_version`` is set and another writer created the
                path first.

        Notes:
            A write with ``expected_version`` is not retried.  A write without it retries a race
            with another writer, and ``VersionCollisionError`` reaches the caller only when the
            retry budget runs out.

        See Also:
            copy: create a version from another file's content.
            rollback: create a version from an earlier version's content.
        """
        require_file_path(path)
        _require_writable(path)
        with self._op("write", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)) as span:
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="write")
            content_hash = blake3.blake3(data).hexdigest()
            await self._register_and_put_blob(content_hash, data=data)

            existing = await self._meta.get_file(namespace_id=namespace_id, path=path)
            file_meta = existing or _new_file_meta(path, namespace_id=namespace_id)

            # Native text search: decode content once (content is immutable across retries).
            nts = self._meta.native_text_search()
            nts_params_hash: str | None = None
            nts_text: str | None = None
            nts_unsupported: SearchArtifact | None = None
            if nts is not None:
                nts_params_hash = await self._indexing.serving_params_hash(nts)
                # Content that is not valid UTF-8 records an unsupported artifact; the write succeeds.
                nts_text, nts_unsupported = decode_for_index(
                    data,
                    nts=nts,
                    params_hash=nts_params_hash,
                    namespace_id=namespace_id,
                    path=path,
                    content_hash=content_hash,
                )

            # Retry on VersionCollisionError (a concurrent writer took the same version_number,
            # or made another version current first). Re-read current state each attempt so the
            # next try uses N+2 when N+1 was taken by a racing writer. CAS writes
            # (expected_version set) are not retried — the caller owns the conflict semantics.
            async def attempt(n: int) -> VersionMeta:
                nonlocal existing, file_meta
                if n > 0:
                    existing = await self._meta.get_file(namespace_id=namespace_id, path=path)
                    file_meta = existing or _new_file_meta(path, namespace_id=namespace_id)
                version_number = 1 if existing is None else existing.current_version_number + 1
                now = datetime.now(timezone.utc)
                version_id = str(ULID())
                # The text index, the file create, and the publish share one transaction,
                # so a rollback leaves no orphan text artifact, file row, or version row.
                async with self._meta.transaction():
                    await self._retouch_blob_or_raise(content_hash)
                    version_search_meta: dict = {}
                    if nts is not None:
                        if nts_text is not None:
                            nts_artifact = await nts.index_text(
                                version_id=version_id,
                                content_hash=content_hash,
                                params_hash=nts_params_hash,
                                text=nts_text,
                            )
                            version_search_meta = {nts.provider_key: nts_artifact.to_dict()}
                        else:
                            version_search_meta = {nts.provider_key: nts_unsupported.to_dict()}
                    version = VersionMeta(
                        id=version_id,
                        file_id=file_meta.id,
                        namespace_id=namespace_id,
                        version_number=version_number,
                        content_hash=content_hash,
                        size=len(data),
                        created_at=now,
                        created_by=principal_id,
                        search_meta=version_search_meta,
                    )
                    if existing is None:
                        await self._create_file(file_meta, expected_version=expected_version)
                    await self._publish(version, observed=file_meta, expected_version=expected_version)
                return version

            # GC may have reclaimed the bytes while the hash was fenced, so a fence retry stores them again.
            version = await self._publish_with_retries(
                attempt,
                content_hash=content_hash,
                refresh=lambda: self._register_and_put_blob(content_hash, data=data),
                expected_version=expected_version,
            )

            await audit_write(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                path=path,
                version_id=version.id,
                content_hash=version.content_hash,
                size=version.size,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            if span is not None:
                span.set_attributes(
                    {
                        "vfs.version_number": version.version_number,
                        "vfs.content_hash": version.content_hash,
                        "vfs.blob_size_bytes": version.size,
                    }
                )

        return version

    # --- read ---

    async def read(
        self,
        path: str,
        *,
        namespace_id: str,
        principal_id: str,
        version_number: int | None = None,
    ) -> bytes:
        """Return the content of the current version of ``path``, or of version ``version_number``.

        Raises:
            ValueError: ``path`` is not canonical or ends in ``/``.
            PermissionDeniedError: the principal has no ``read`` grant on ``path``.
            NotFoundError: no file holds ``path``, the version does not exist, or the version is
                a deletion.

        See Also:
            versions: list the versions of a file.
        """
        require_file_path(path)
        with self._op("read", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="read")
            file_meta = await self._meta.get_file(namespace_id=namespace_id, path=path)
            if file_meta is None:
                raise NotFoundError(f"File not found: {namespace_id}:{path}")
            ver = await self._meta.get_version(file_id=file_meta.id, version_number=version_number)
            if ver is None or ver.is_tombstone:
                raise NotFoundError(f"File not found: {namespace_id}:{path}")
            data = await self._blob.get(content_hash=ver.content_hash)
            return data

    # --- delete ---

    async def delete(self, path: str, *, namespace_id: str, principal_id: str) -> VersionMeta:
        """Mark the file at ``path`` deleted with a new tombstone version, and return that version.

        Earlier versions stay readable by :meth:`read` with ``version_number``.  A later
        :meth:`write` to ``path`` creates a version after the tombstone.  A race with another
        writer is retried.

        Raises:
            ValueError: ``path`` is not canonical or ends in ``/``.
            PermissionDeniedError: the principal has no ``delete`` grant on ``path``.
            NotFoundError: no file record exists at ``path``, or the file is already deleted,
                also when another delete published first.
            VersionCollisionError: another writer took the version number on every attempt.

        See Also:
            rollback: restore an earlier version.
        """
        require_file_path(path)
        with self._op("delete", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="delete")
            # Like ``rm``, a delete acts on whatever file holds the path when it runs, so a
            # retry after a version-number collision re-reads the path.
            for attempt in range(_MAX_PUBLISH_ATTEMPTS):
                existing = await self._meta.get_file(namespace_id=namespace_id, path=path)
                # A deleted file reads as absent, so deleting it again is a delete of nothing, as
                # ``rm`` of a missing file is; this also settles a retry that lost to another delete.
                if existing is None or existing.is_deleted:
                    raise NotFoundError(f"File not found: {namespace_id}:{path}")
                tombstone = _next_tombstone(existing, principal_id=principal_id)
                try:
                    await self._publish(tombstone, observed=existing)
                    break
                except VersionCollisionError:
                    if attempt == _MAX_PUBLISH_ATTEMPTS - 1:
                        raise

            await audit_delete(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                path=path,
                version_id=tombstone.id,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return tombstone

    # --- copy ---

    async def copy(
        self,
        *,
        src: str,
        dst: str,
        namespace_id: str,
        principal_id: str,
        expected_version: int | None = None,
    ) -> VersionMeta:
        """Copy the current content of ``src`` to ``dst`` in the same namespace, and return the new version.

        The copy shares the stored content with ``src`` and creates a new version of ``dst``.
        ``expected_version`` applies to ``dst`` as it does in :meth:`write`.  Without it, a race
        with another writer is retried.

        Raises:
            ValueError: a path is not canonical or ends in ``/``, or ``dst`` lies in the trash prefix.
            PermissionDeniedError: the principal has no ``read`` grant on ``src`` or no ``write``
                grant on ``dst``.
            NotFoundError: ``src`` holds no live file, or its content was reclaimed.
            ConflictError: ``expected_version`` does not match the current version number of
                ``dst``, or garbage collection kept reclaiming the content on every attempt.
            VersionCollisionError: another writer took the version number.
            DestinationExistsError: ``expected_version`` is set and another writer created
                ``dst`` first.

        Notes:
            A copy with ``expected_version`` is not retried.  A copy without it retries a race
            with another writer, and ``VersionCollisionError`` reaches the caller only when the
            retry budget runs out.

        See Also:
            move: rename a file without creating a version.
        """
        require_file_path(src)
        require_file_path(dst)
        _require_writable(dst)
        with self._op("copy", attrs=_op_attrs(f"{src}->{dst}", namespace_id=namespace_id, principal_id=principal_id)):
            await self._require_perm(src, principal_id=principal_id, namespace_id=namespace_id, operation="read")
            await self._require_perm(dst, principal_id=principal_id, namespace_id=namespace_id, operation="write")

            src_file = await self._meta.get_file(namespace_id=namespace_id, path=src)
            src_version = None if src_file is None else await self._meta.get_version(file_id=src_file.id)
            if src_version is None or src_version.is_tombstone:
                raise NotFoundError(f"Source not found: {namespace_id}:{src}")
            await self._touch_and_verify_existing_blob(src_version.content_hash)

            async def attempt(n: int) -> VersionMeta:
                dst_file = await self._meta.get_file(namespace_id=namespace_id, path=dst)
                dst_version_number = (dst_file.current_version_number + 1) if dst_file else 1
                dst_file = dst_file or _new_file_meta(dst, namespace_id=namespace_id)
                now = datetime.now(timezone.utc)
                version_id = str(ULID())
                async with self._meta.transaction():
                    await self._retouch_blob_or_raise(src_version.content_hash)
                    search_meta = await self._indexing.propagate_search_meta(
                        src_version, new_version_id=version_id, path=dst
                    )
                    new_version = VersionMeta(
                        id=version_id,
                        file_id=dst_file.id,
                        namespace_id=namespace_id,
                        version_number=dst_version_number,
                        content_hash=src_version.content_hash,
                        size=src_version.size,
                        created_at=now,
                        created_by=principal_id,
                        search_meta=search_meta,
                    )
                    if dst_file.current_version_number == 0:
                        await self._create_file(dst_file, expected_version=expected_version)
                    await self._publish(new_version, observed=dst_file, expected_version=expected_version)
                return new_version

            new_version = await self._publish_with_retries(
                attempt,
                content_hash=src_version.content_hash,
                refresh=lambda: self._touch_and_verify_existing_blob(src_version.content_hash),
                expected_version=expected_version,
            )

            await audit_copy(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                src_path=src,
                dst_path=dst,
                version_id=new_version.id,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return new_version

    # --- move ---

    async def move(
        self,
        *,
        src: str,
        dst: str,
        namespace_id: str,
        principal_id: str,
        replace: bool = False,
    ) -> VersionMeta:
        """Rename a file or a directory subtree without creating a version.

        ``src`` and ``dst`` are both file paths or both directory prefixes ending in ``/``.  The
        call returns the current version of the moved file.  For a directory, it returns the
        current version of one of the moved files; which one is unspecified.

        If a live file already holds a destination path, the move raises ``DestinationExistsError``.
        With ``replace=True`` it moves that file to the trash instead.  A deleted file at a
        destination path is moved to the trash without ``replace``.  Move a file out of the trash
        one file at a time.  A file moved out of the trash keeps its deleted state.

        Raises:
            ValueError: a path is not canonical; ``src`` and ``dst`` are not both files or both
                directories; a directory would move into itself; a trash directory would move
                whole; or ``dst``, or a moved file's new path, lies in the trash.
            PermissionDeniedError: for a file, the principal lacks ``read`` and ``delete`` on
                ``src``, or lacks ``write`` on ``dst``.  For a directory, the principal's grants
                do not give ``read`` and ``delete`` over the whole source subtree and ``write``
                over the whole destination subtree.
            NotFoundError: ``src`` holds no live file, ``src`` is a directory that holds no files,
                or ``src`` is a trash path the principal may not use.
            DestinationExistsError: a live file holds a destination path and ``replace`` is false.
            ConflictError: a path kept changing while the move ran, on any store; on a store that
                is not transactional, also a file that changed after the move read it, or a
                destination taken after the move kept a rename.
            RetryableTransactionError: the store's transaction failed on the last attempt.

        See Also:
            copy: create a new version at another path.
        """
        require_canonical(src)
        require_canonical(dst)
        _require_writable(dst)
        if src.endswith("/") != dst.endswith("/"):
            raise PathRefusedError(
                "move source and destination must both be directory prefixes (ending in '/') "
                f"or both be file paths: {src!r} -> {dst!r}"
            )
        # POSIX ``mv`` refuses this too; from ``/`` it would also carry ``/.trash/`` entries
        # out of the reserved prefix with their former paths still recorded.
        if src.endswith("/") and dst.startswith(src):
            raise PathRefusedError(f"move destination is inside its own source: {src!r} -> {dst!r}")
        # A trash entry is governed by its former path, which a grants-only subtree check
        # cannot see, so entries leave the trash one file at a time.
        if src.endswith("/") and src.startswith(TRASH_PREFIX):
            raise PathRefusedError(f"trash entries are restored one file at a time, not as a directory: {src!r}")
        with self._op("move", attrs=_op_attrs(f"{src}->{dst}", namespace_id=namespace_id, principal_id=principal_id)):
            if src.endswith("/"):
                await self._check_subtree_move_perm(
                    principal_id=principal_id, namespace_id=namespace_id, src=src, dst=dst
                )
            else:
                await self._require_perm(src, principal_id=principal_id, namespace_id=namespace_id, operation="read")
                await self._require_perm(src, principal_id=principal_id, namespace_id=namespace_id, operation="delete")
                await self._require_perm(dst, principal_id=principal_id, namespace_id=namespace_id, operation="write")

            for attempt in range(_MAX_MOVE_TRANSACTION_ATTEMPTS):
                plan = _MovePlan()
                try:
                    moved, displaced = await self._move_metadata_once(
                        namespace_id=namespace_id,
                        src=src,
                        dst=dst,
                        replace=replace,
                        plan=plan,
                    )
                    break
                except Exception as exc:
                    # A store without transactions keeps what the attempt changed, so audit it before
                    # anything else; on a transactional store the attempt rolled back and nothing is written.
                    renamed = await self._audit_partial_move(
                        plan, namespace_id=namespace_id, principal_id=principal_id, replace=replace
                    )
                    # A kept rename can leave a file under the source, where another attempt would move it again.
                    retryable = isinstance(exc, (RetryableTransactionError, _DestinationTakenDuringMoveError))
                    if retryable and not renamed and attempt < _MAX_MOVE_TRANSACTION_ATTEMPTS - 1:
                        await asyncio.sleep(0)
                        continue
                    if isinstance(exc, _DestinationTakenDuringMoveError):
                        raise ConflictError(f"{namespace_id}:{dst} changed during the move: {exc}") from exc
                    raise

            current_version = await self._meta.get_version(file_id=moved[0][0])
            if current_version is None:
                raise NotFoundError(f"Source version not found after move: {namespace_id}:{dst}")
            await audit_move(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                moved=moved,
                displaced=displaced,
                replace=replace,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return current_version

    async def _check_subtree_move_perm(self, *, principal_id: str, namespace_id: str, src: str, dst: str) -> None:
        """Raise unless the principal's grants allow the whole subtree move.

        Grants are path prefixes, so a move changes which grants govern each file. A move
        is therefore allowed only where the principal could copy and delete every file by
        hand: read and delete across the whole source subtree and write across the whole
        destination subtree. The decision reads the principal's grants, not the files, so
        a refusal reveals nothing about files the principal cannot read, and the error
        names no path below the two prefixes.
        """
        rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)
        if not _grants_uniform_over_subtree(
            rules, prefix=src, operations={"read", "delete"}
        ) or not _grants_uniform_over_subtree(rules, prefix=dst, operations={"write"}):
            raise PermissionDeniedError(
                f"Principal {principal_id!r} lacks read and delete across {namespace_id}:{src} "
                f"or write across {namespace_id}:{dst}"
            )

    async def _move_metadata_once(
        self,
        *,
        namespace_id: str,
        src: str,
        dst: str,
        replace: bool,
        plan: _MovePlan,
    ) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
        """Apply one transactional move attempt and return moved/displaced identities.

        ``plan`` is filled with every intended rename and displacement before the first
        write, so a caller can tell afterwards which of them persisted if the attempt fails.
        """
        async with self._meta.transaction():
            move_once = self._move_directory_once if src.endswith("/") else self._move_file_once
            return await move_once(namespace_id=namespace_id, src=src, dst=dst, replace=replace, plan=plan)

    async def _move_directory_once(
        self,
        *,
        namespace_id: str,
        src: str,
        dst: str,
        replace: bool,
        plan: _MovePlan,
    ) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
        """Move every file under the directory ``src`` inside the caller's transaction."""
        displaced: list[tuple[str, str, str]] = []
        sources, occupants = await self._directory_holders(src, namespace_id=namespace_id, dst=dst)
        if not sources:
            raise NotFoundError(f"Source not found: {namespace_id}:{src}")
        locked = await self._lock_files(file_ids=[file.id for file in [*sources, *occupants]])
        # The reads above ran before the lock.  Read the directory and its destinations again, lock
        # every file that holds one of those paths now, and decide from the locked records.  A file
        # whose locked record differs from the new read is locked again, which refreshes the record
        # on a store without row locks.
        sources, occupants = await self._directory_holders(src, namespace_id=namespace_id, dst=dst)
        unlocked = [file.id for file in [*sources, *occupants] if not _still_at(file, locked=locked)]
        if unlocked:
            locked.update(await self._lock_files(file_ids=unlocked))
        sources = [locked[file.id] for file in sources if _still_at(file, locked=locked)]
        sources = [file for file in sources if not file.is_deleted]
        if not sources:
            raise NotFoundError(f"Source not found: {namespace_id}:{src}")
        destinations = [(file, dst + file.path[len(src) :]) for file in sources]
        # Only an occupant of a remaining source's destination is displaced or refuses the move.
        destination_paths = {destination_path for _source, destination_path in destinations}
        occupants = [
            locked[file.id] for file in occupants if _still_at(file, locked=locked) and file.path in destination_paths
        ]
        # A nested ``.trash`` below the source lands in the reserved prefix when the
        # destination is the root, so each mapped path is checked, not only ``dst``.
        for _source, destination_path in destinations:
            _require_writable(destination_path)
        plan.renames = [(file.id, file.path, destination_path) for file, destination_path in destinations]
        plan.occupants = [(occupant.id, occupant.path) for occupant in occupants]
        for occupant in occupants:
            if not occupant.is_deleted and not replace:
                raise DestinationExistsError(f"Destination already exists: {occupant.path}")
            trashed = await self._meta.displace_to_trash(
                file_id=occupant.id, src=occupant.path, is_deleted=occupant.is_deleted
            )
            displaced.append((occupant.id, occupant.path, trashed.path))
        try:
            moved = await self._meta.rename_dir(namespace_id=namespace_id, src=src, dst=dst)
        except DestinationExistsError as exc:
            raise _DestinationTakenDuringMoveError(str(exc)) from exc
        # A store without row locks lists the directory again, so a source that was deleted or
        # moved after the decision is skipped there while its occupant is already displaced.
        renamed = {file_id for file_id, _, _ in moved}
        if any(file_id not in renamed for file_id, _, _ in plan.renames):
            raise ConflictError(f"{namespace_id}:{src} changed during the move")
        return moved, displaced

    async def _directory_holders(
        self, src: str, *, namespace_id: str, dst: str
    ) -> tuple[list[FileMeta], list[FileMeta]]:
        """Return the live files under the directory ``src``, and the other files that hold their destination paths."""
        sources: list[FileMeta] = []
        after = None
        while True:
            page, has_more = await self._meta.list_dir(
                namespace_id=namespace_id,
                directory=src,
                recursive=True,
                include_trash=True,
                after=after,
                limit=self._config.page_max,
            )
            sources.extend(page)
            if not has_more:
                break
            after = page[-1].path
        source_ids = {file.id for file in sources}
        occupants = []
        for file in sources:
            occupant = await self._meta.get_file(namespace_id=namespace_id, path=dst + file.path[len(src) :])
            if occupant is not None and occupant.id not in source_ids:
                occupants.append(occupant)
        return sources, occupants

    async def _move_file_once(
        self,
        *,
        namespace_id: str,
        src: str,
        dst: str,
        replace: bool,
        plan: _MovePlan,
    ) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
        """Move the file at ``src`` inside the caller's transaction."""
        displaced: list[tuple[str, str, str]] = []
        source_file = await self._meta.get_file(namespace_id=namespace_id, path=src)
        # A trash entry is movable out even when tombstoned; it keeps
        # its deleted state, and a later write to its new path revives it.
        if source_file is None or (source_file.is_deleted and not src.startswith(TRASH_PREFIX)):
            raise NotFoundError(f"Source not found: {namespace_id}:{src}")
        occupant = await self._meta.get_file(namespace_id=namespace_id, path=dst)
        lock_ids = [source_file.id]
        if occupant is not None and occupant.id != source_file.id:
            lock_ids.append(occupant.id)
        locked = await self._lock_files(file_ids=lock_ids)
        # Decide from the locked records of the files that hold each path now; another writer may
        # have moved, deleted, or replaced either file since the reads above.
        source_file = await self._locked_holder(src, namespace_id=namespace_id, locked=locked)
        if source_file is None or (source_file.is_deleted and not src.startswith(TRASH_PREFIX)):
            raise NotFoundError(f"Source not found: {namespace_id}:{src}")
        occupant = await self._locked_holder(dst, namespace_id=namespace_id, locked=locked)
        plan.renames = [(source_file.id, src, dst)]
        if occupant is not None and occupant.id != source_file.id:
            if not occupant.is_deleted and not replace:
                raise DestinationExistsError(f"Destination already exists: {dst}")
            plan.occupants = [(occupant.id, dst)]
            trashed = await self._meta.displace_to_trash(file_id=occupant.id, src=dst, is_deleted=occupant.is_deleted)
            displaced.append((occupant.id, dst, trashed.path))
        try:
            if src.startswith(TRASH_PREFIX):
                await self._meta.restore_from_trash(file_id=source_file.id, src=src, dst=dst)
            else:
                await self._meta.rename_file(file_id=source_file.id, src=src, dst=dst)
        except DestinationExistsError as exc:
            raise _DestinationTakenDuringMoveError(str(exc)) from exc
        moved = [(source_file.id, src, dst)]
        return moved, displaced

    async def _locked_holder(self, path: str, *, namespace_id: str, locked: dict[str, FileMeta]) -> FileMeta | None:
        """Return the locked record of the file that holds ``path`` now, or ``None`` when none does.

        A holder whose record in ``locked`` is missing or older than the read is locked and its
        record refreshed.  A holder that leaves ``path`` before its lock is taken makes the method
        read ``path`` again.

        Raises:
            ConflictError: ``path`` changed holder on every one of ``_MAX_HOLDER_READS`` reads.
        """
        for _ in range(_MAX_HOLDER_READS):
            holder = await self._meta.get_file(namespace_id=namespace_id, path=path)
            if holder is None:
                return None
            if not _still_at(holder, locked=locked):
                # Not locked yet, or a store without row locks returned an older record.
                locked.update(await self._lock_files(file_ids=[holder.id]))
            if _still_at(holder, locked=locked):
                return locked[holder.id]
        raise ConflictError(f"{namespace_id}:{path} changed holder during the move")

    async def _lock_files(self, *, file_ids: list[str]) -> dict[str, FileMeta]:
        """Lock the files in ``file_ids`` where the store can, and return their current records by id."""
        return {file.id: file for file in await self._meta.lock_files_for_update(file_ids=file_ids)}

    async def _audit_partial_move(
        self,
        plan: _MovePlan,
        *,
        namespace_id: str,
        principal_id: str,
        replace: bool,
    ) -> bool:
        """Audit the part of a failed move that persisted, if any did, and return whether a rename persisted.

        A transactional store rolled the attempt back, so nothing matches and no event is
        written; a best-effort store may have kept some renames and displacements.
        """
        moved = []
        for file_id, src, dst in plan.renames:
            file = await self._meta.get_file_by_id(file_id=file_id)
            if file is not None and file.path == dst:
                moved.append((file_id, src, dst))
        displaced = []
        for file_id, former_path in plan.occupants:
            file = await self._meta.get_file_by_id(file_id=file_id)
            if file is not None and file.path.startswith(TRASH_PREFIX) and file.former_path == former_path:
                displaced.append((file_id, former_path, file.path))
        if moved or displaced:
            await audit_move(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                moved=moved,
                displaced=displaced,
                replace=replace,
                audit_log_enabled=self._config.audit_log_enabled,
                partial=True,
            )
        return bool(moved)

    # --- versions / rollback ---

    async def versions(
        self,
        path: str,
        *,
        namespace_id: str,
        principal_id: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[VersionMeta]:
        """Return one page of the version history of the file at ``path``, newest first.

        Paging follows :meth:`list`.  A cursor works only with the same namespace, principal,
        and ``path``.

        Raises:
            ValueError: ``path`` is not canonical or ends in ``/``, ``limit`` is outside 1 to ``VFSConfig.page_max``,
                or ``cursor`` is malformed or came from a different call.
            PermissionDeniedError: the principal has no ``read`` grant on ``path``.
            NotFoundError: no file holds ``path``.

        Notes:
            A file that moved away while a caller paged its history raises ``NotFoundError``;
            its history is under its new path.

        See Also:
            iter_versions: consume every page.
            paging: how pages and cursors work.
        """
        require_file_path(path)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": path}
        after = decode_cursor(cursor, op="versions", bind=bind)[0] if cursor is not None else None
        with self._op("versions", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="read")
            file_meta = await self._meta.get_file(namespace_id=namespace_id, path=path)
            if file_meta is None:
                raise NotFoundError(f"Not found: {namespace_id}:{path}")
            result, has_more = await self._meta.list_versions(file_id=file_meta.id, after=after, limit=page_limit)
        next_cursor = encode_cursor("versions", bind=bind, key=[result[-1].version_number]) if has_more else None
        return Page(items=result, next_cursor=next_cursor)

    async def rollback(
        self,
        path: str,
        *,
        namespace_id: str,
        principal_id: str,
        target_version: int,
    ) -> VersionMeta:
        """Create a new version with the content of version ``target_version``, and return it.

        Earlier versions are not changed.  The new version records the restored version as its
        parent.  A rollback to a content version of a deleted file makes the file readable again.
        A rollback to a tombstone deletes the file as :meth:`delete` would: the new version is a
        tombstone, and the call needs ``delete`` as well as ``write``.  A race with another writer
        is retried.

        Raises:
            ValueError: ``path`` is not canonical or ends in ``/``, or lies in the trash prefix.
            PermissionDeniedError: the principal has no ``write`` grant on ``path``, or the version
                is a tombstone and the principal has no ``delete`` grant on ``path``.
            NotFoundError: no file holds ``path``, the version does not exist, the version's
                content was reclaimed, or the version is a tombstone and the file is already
                deleted.
            ConflictError: the path came to hold a different file during the retries, or
                garbage collection kept reclaiming the content on every attempt.
            VersionCollisionError: another writer took the version number on every attempt.

        Notes:
            The ``ValueError`` checks run before any storage access.

        See Also:
            versions: list the versions of a file.
        """
        require_file_path(path)
        _require_writable(path)
        with self._op("rollback", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="write")
            existing = await self._meta.get_file(namespace_id=namespace_id, path=path)
            target = (
                None
                if existing is None
                else await self._meta.get_version(file_id=existing.id, version_number=target_version)
            )
            if target is None:
                raise NotFoundError(f"Version {target_version} not found for {namespace_id}:{path}")
            if target.is_tombstone:
                new_version = await self._rollback_to_tombstone(
                    target, file_meta=existing, path=path, namespace_id=namespace_id, principal_id=principal_id
                )
                await audit_rollback(
                    self._meta,
                    namespace_id=namespace_id,
                    principal_id=principal_id,
                    path=path,
                    version_id=new_version.id,
                    target_version_id=target.id,
                    deletion=True,
                    audit_log_enabled=self._config.audit_log_enabled,
                )
                return new_version
            await self._touch_and_verify_existing_blob(target.content_hash)

            # Each retry re-reads the file, so a version number taken by a racing writer is
            # skipped. The target version belongs to this file, so a path that now holds a
            # different file is a conflict, not a file to restore into.
            async def attempt(n: int) -> VersionMeta:
                nonlocal existing
                if n > 0:
                    current = await self._meta.get_file(namespace_id=namespace_id, path=path)
                    if current is None or current.id != existing.id:
                        raise ConflictError(f"{namespace_id}:{path} no longer holds the file being rolled back")
                    existing = current
                version_id = str(ULID())
                async with self._meta.transaction():
                    await self._retouch_blob_or_raise(target.content_hash)
                    search_meta = await self._indexing.propagate_search_meta(
                        target, new_version_id=version_id, path=path
                    )
                    new_version = VersionMeta(
                        id=version_id,
                        file_id=existing.id,
                        namespace_id=namespace_id,
                        version_number=existing.current_version_number + 1,
                        content_hash=target.content_hash,
                        size=target.size,
                        created_at=datetime.now(timezone.utc),
                        created_by=principal_id,
                        parent_version_id=target.id,
                        search_meta=search_meta,
                    )
                    await self._publish(new_version, observed=existing)
                return new_version

            new_version = await self._publish_with_retries(
                attempt,
                content_hash=target.content_hash,
                refresh=lambda: self._touch_and_verify_existing_blob(target.content_hash),
                expected_version=None,
            )

            await audit_rollback(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                path=path,
                version_id=new_version.id,
                target_version_id=target.id,
                deletion=False,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return new_version

    async def _rollback_to_tombstone(
        self, target: VersionMeta, *, file_meta: FileMeta, path: str, namespace_id: str, principal_id: str
    ) -> VersionMeta:
        """Delete the file with a tombstone whose parent is ``target``, as :meth:`delete` would delete it.

        A tombstone has no content, so no blob is registered and no search artifact is carried.
        """
        if file_meta.is_deleted:
            raise NotFoundError(f"File not found: {namespace_id}:{path}")
        await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="delete")
        # Each retry re-reads the file: another delete that published first leaves nothing to delete.
        for attempt in range(_MAX_PUBLISH_ATTEMPTS):
            if attempt > 0:
                current = await self._meta.get_file(namespace_id=namespace_id, path=path)
                if current is None or current.id != file_meta.id:
                    raise ConflictError(f"{namespace_id}:{path} no longer holds the file being rolled back")
                if current.is_deleted:
                    raise NotFoundError(f"File not found: {namespace_id}:{path}")
                file_meta = current
            tombstone = _next_tombstone(file_meta, principal_id=principal_id, parent_version_id=target.id)
            try:
                await self._publish(tombstone, observed=file_meta)
            except VersionCollisionError:
                if attempt == _MAX_PUBLISH_ATTEMPTS - 1:
                    raise
            else:
                return tombstone
        raise AssertionError("the last attempt returns or raises")

    # --- search ---

    async def search(
        self,
        query: str,
        *,
        namespace_id: str,
        principal_id: str,
        scope: str,
        search_type: SearchType,
        find_predicates: FindPredicates | None = None,
        match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
        recursive: bool = True,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[SearchResult]:
        """Return one page of search results in ``scope``, leaving out what the principal cannot read.

        ``scope`` names a directory, so ``"/src"`` searches ``/src/`` and not ``/srcfoo/``.
        ``recursive=False`` searches only the files directly in ``scope``.  ``match_mode`` applies
        only to ``FULLTEXT``: ``ALL`` requires every term, and ``ANY`` ranks files by any term.
        ``find_predicates`` applies to ``FIND``.  ``limit`` defaults to ``VFSConfig.page_size``.
        A cursor works only with the same arguments except ``limit``.  For ``FULLTEXT``, it also
        works only while the same index profile serves the search.

        Each result is a ``SearchResult`` that names the file and its current version.
        ``line_number`` and ``match_context`` are set for ``REGEX`` only, and ``score`` ranks
        ``FULLTEXT`` hits (it is 1.0 for the other types).  A ``REGEX`` query that does not
        compile returns an empty page and does not raise.

        Raises:
            ValueError: ``scope`` is not canonical, ``limit`` is outside 1 to ``VFSConfig.page_max``,
                ``cursor`` is malformed or came from a different call, or a ``FULLTEXT`` query has
                more than 128 whitespace-separated terms.
                ``scope`` has no trailing slash and names a file the principal may read.
            ReindexRequiredError: the store has a native index and a file in ``scope`` lacks a fresh
                index entry.
            IndexUnavailableError: the store's native search index fails to answer a ``REGEX`` or
                ``FULLTEXT`` query.
            ReadBudgetExceededError: the store has no native index, a ``REGEX`` page read 10 files
                and none of them matched, and more files remain in ``scope``.
            SearchTypeUnsupportedError: ``FULLTEXT`` on a store without a native index.

        Notes:
            ``GLOB`` and ``FIND`` return paths in path order and read no file content.  ``REGEX``
            returns the matches of one file together and in line order; the order across files is
            unspecified.  ``FULLTEXT`` returns files by descending rank.  The work of a ``GLOB`` or
            ``FIND`` page follows the page size, not the size of ``scope``.  The work of a ``REGEX``
            or ``FULLTEXT`` page also follows how many files match the query.

            Without a native index, a ``REGEX`` page reads at most 10 files, in path order.  Such
            a page can hold fewer than ``limit`` results and still have a ``next_cursor``.

        See Also:
            iter_search: consume every page.
            paging: how pages and cursors work.

        Examples:
            ```python
            page = await vfs.search(
                "TODO",
                namespace_id=ns.id,
                principal_id=admin.id,
                scope="/src",
                search_type=SearchType.REGEX,
            )
            for hit in page.items:
                print(hit.path, hit.line_number, hit.match_context)
            ```
        """
        require_canonical(scope)
        named_path, scope = scope, dir_prefix(scope)
        page_limit = self._page_limit(limit)
        with self._op("search", attrs=_op_attrs(scope, namespace_id=namespace_id, principal_id=principal_id)):
            nts = self._native_search_for(search_type, query=query)
            bind = search_bind(
                namespace_id=namespace_id,
                principal_id=principal_id,
                query=query,
                scope=scope,
                search_type=search_type,
                match_mode=match_mode,
                find_predicates=find_predicates,
                recursive=recursive,
            )
            if search_type == SearchType.FULLTEXT:
                bind["params_hash"] = await self._indexing.serving_params_hash(nts)
            parent_dir = None if recursive else scope
            start = (
                validated_search_start(
                    decode_cursor(cursor, op="search", bind=bind),
                    search_type=search_type,
                    native=nts is not None,
                    scope=scope,
                    parent_dir=parent_dir,
                )
                if cursor is not None
                else None
            )
            if named_path != scope:
                await self._refuse_readable_file_scope(
                    named_path, namespace_id=namespace_id, principal_id=principal_id
                )
            run = SearchRun(
                namespace_id=namespace_id,
                query=query,
                scope=scope,
                search_type=search_type,
                find_predicates=find_predicates,
                match_mode=match_mode,
                parent_dir=parent_dir,
                read_rules=await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id),
                limit=page_limit,
                start=start,
            )
            await SearchPipeline(self._meta, blob=self._blob).dispatch(nts, run=run)
        items, next_key = run.page()
        next_cursor = encode_cursor("search", bind=bind, key=list(next_key)) if next_key is not None else None
        return Page(items=items, next_cursor=next_cursor)

    def _native_search_for(self, search_type: SearchType, *, query: str) -> NativeTextSearch | None:
        """Return the store's native text search for ``search_type``, refusing a search this VFS cannot serve.

        Returns ``None`` for GLOB and FIND, and for REGEX when the store lacks the capability.

        Raises:
            ValueError: the search type is unsupported, or a FULLTEXT query has too many terms.
            SearchTypeUnsupportedError: the search type is FULLTEXT and the store lacks the capability.
        """
        if search_type not in _SEARCH_TYPES:
            raise ValueError(
                f"search type {search_type.value!r} is not supported; "
                f"supported types: {sorted(t.value for t in _SEARCH_TYPES)}"
            )
        # Bound FULLTEXT ANY's per-term SQL growth before any backend query is built.
        if search_type == SearchType.FULLTEXT:
            term_count = len(query.split())
            if term_count > _MAX_FULLTEXT_TERMS:
                raise ValueError(
                    f"FULLTEXT query has too many terms ({term_count} > {_MAX_FULLTEXT_TERMS}); "
                    f"refine the query to at most {_MAX_FULLTEXT_TERMS} whitespace-separated terms."
                )
        nts = self._meta.native_text_search() if search_type in (SearchType.REGEX, SearchType.FULLTEXT) else None
        if search_type == SearchType.FULLTEXT and nts is None:
            raise SearchTypeUnsupportedError(
                "fulltext search requires the NativeTextSearch capability, which the active metadata store does not expose"
            )
        return nts

    async def _refuse_readable_file_scope(self, path: str, *, namespace_id: str, principal_id: str) -> None:
        """Refuse ``path``, a search scope given without a trailing slash, when it names a readable file.

        A file the principal may not read is not refused, so the search answers as it would
        for a path that holds nothing (``InvisiblePruning``).

        Raises:
            PathRefusedError: ``path`` names a live file the principal may read.
        """
        file_meta = await self._meta.get_file(namespace_id=namespace_id, path=path)
        if file_meta is None or file_meta.is_deleted:
            return
        try:
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="read")
        except (PermissionDeniedError, NotFoundError):
            return
        raise PathRefusedError(
            f"Search scope names the file {path!r}, not a directory; "
            f"search its directory {dir_prefix(posixpath.dirname(path))!r} or read the file"
        )

    # --- iterate all ---

    def iter_list(
        self, directory: str, *, namespace_id: str, principal_id: str, recursive: bool = False
    ) -> AsyncIterator[FileMeta]:
        """Yield every file that :meth:`list` returns across its pages, in the same order.

        The iterator fetches a page only when the caller asks for an item past the pages already
        fetched, so a caller that stops early causes no further reads.  The iterator has no total
        limit, and each page holds up to ``VFSConfig.page_size`` items.

        Raises:
            ValueError: ``directory`` is not canonical.  The error surfaces when iteration starts.

        See Also:
            list: fetch one page.
            paging: how pages and cursors work.
        """
        return self._iter_pages(
            lambda cursor: self.list(
                directory, namespace_id=namespace_id, principal_id=principal_id, recursive=recursive, cursor=cursor
            )
        )

    def iter_children(
        self, directory: str, *, namespace_id: str, principal_id: str
    ) -> AsyncIterator[FileMeta | DirectoryEntry]:
        """Yield every entry that :meth:`list_children` returns across its pages, in the same order.

        The iterator fetches a page only when the caller asks for an item past the pages already
        fetched, and it has no total limit.

        Raises:
            ValueError: ``directory`` is not canonical.  The error surfaces when iteration starts.

        See Also:
            list_children: fetch one page.
            paging: how pages and cursors work.
        """
        return self._iter_pages(
            lambda cursor: self.list_children(
                directory, namespace_id=namespace_id, principal_id=principal_id, cursor=cursor
            )
        )

    def iter_search(
        self,
        query: str,
        *,
        namespace_id: str,
        principal_id: str,
        scope: str,
        search_type: SearchType,
        find_predicates: FindPredicates | None = None,
        match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
        recursive: bool = True,
    ) -> AsyncIterator[SearchResult]:
        """Yield every result that :meth:`search` returns across its pages, in the same order.

        The iterator fetches a page only when the caller asks for an item past the pages already
        fetched, and it has no total limit.  The arguments are those of :meth:`search` except
        ``limit`` and ``cursor``.  The errors are those of :meth:`search` except the ``limit`` and
        ``cursor`` errors, and they surface when iteration starts or when a later page fails.

        See Also:
            search: fetch one page.
            paging: how pages and cursors work.
        """
        return self._iter_pages(
            lambda cursor: self.search(
                query,
                namespace_id=namespace_id,
                scope=scope,
                search_type=search_type,
                principal_id=principal_id,
                find_predicates=find_predicates,
                match_mode=match_mode,
                recursive=recursive,
                cursor=cursor,
            )
        )

    def iter_versions(self, path: str, *, namespace_id: str, principal_id: str) -> AsyncIterator[VersionMeta]:
        """Yield every version of the file at ``path``, newest first, one page at a time.

        Pages come from :meth:`versions`, and fetching follows :meth:`iter_list`.  A page is
        fetched only when the consumer asks for an item beyond the pages already fetched.

        Raises:
            ValueError: ``path`` is not canonical.
            PermissionDeniedError: the principal has no ``read`` grant on ``path``.
            NotFoundError: no file holds ``path``.

        See Also:
            versions: fetch one page.
            paging: how pages and cursors work.
        """
        return self._iter_pages(
            lambda cursor: self.versions(path, namespace_id=namespace_id, principal_id=principal_id, cursor=cursor)
        )

    @staticmethod
    async def _iter_pages(fetch: Callable[..., Awaitable[Page[_T]]]) -> AsyncIterator[_T]:
        """Yield the items of ``fetch(cursor=...)`` page by page, fetching a page only when needed."""
        cursor: str | None = None
        while True:
            page = await fetch(cursor=cursor)
            for item in page.items:
                yield item
            cursor = page.next_cursor
            if cursor is None:
                return

    # --- execute ---

    async def execute(
        self,
        code: str,
        *,
        namespace_id: str,
        principal_id: str,
        provider_name: str,
        timeout: float | None = None,
        resource_limits=None,
        cwd: str = "/",
    ):
        """Run ``code`` with the named sandbox provider, as the principal, starting in ``cwd``.

        ``cwd`` names a directory, with or without its trailing slash.

        Every error listed below is raised before any code runs.  After that, every failure comes back
        in the result: ``success`` is False, ``error_type`` names the kind, such as ``"timeout"``, and
        ``error_message`` is free of any traceback or host path that the VFS adds.  A Bash
        ``"nonzero_exit"`` message is the script's own stderr.  Without ``resource_limits``, the run uses
        the configured default timeout and operation budget; ``timeout`` overrides the timeout in
        ``resource_limits``.

        Raises:
            ValueError: ``cwd`` is not canonical or is in the trash, or ``provider_name`` is unknown.
            ImportError: the provider's optional dependency is not installed; the message names the extra to install.
            PermissionDeniedError: the principal may not execute in ``cwd``, or may not read it.

        Notes:
            With auditing enabled, each call that gets past the checks above records one audit event,
            whether the run succeeded or failed.  The event has operation ``execute`` and ``path`` set to
            ``cwd``.  Its ``detail`` holds ``provider``, ``outcome``, and, on failure, ``error_type``.

        See Also:
            Session.execute: run with a session's namespace, principal, and working directory.
            execution: the sandbox providers, their limits, and how errors come back.
        """
        # --- Tier 1: validate args and check permission (raises, never returns ExecutionResult) ---
        require_canonical(cwd)
        _require_runnable_cwd(cwd)

        # Resolve effective resource limits: config defaults → caller overrides.
        effective_limits: ResourceLimits
        if resource_limits is not None:
            effective_limits = resource_limits
        else:
            effective_limits = ResourceLimits(
                timeout_seconds=self._config.default_timeout_seconds,
                max_operations=self._config.default_max_operations,
            )

        effective_timeout = timeout if timeout is not None else effective_limits.timeout_seconds

        # Permission check on cwd (raises PermissionDeniedError — Tier 1).
        # Must precede provider construction so that no provider is instantiated
        # when the principal lacks execute permission.
        await self._require_perm(
            dir_prefix(cwd), principal_id=principal_id, namespace_id=namespace_id, operation="execute"
        )

        # Resolve provider after permission check (raises ValueError / ImportError — Tier 1).
        provider = registry.resolve_execution_provider(provider_name)

        # --- Tier 2: dispatch inside the execute span; translate all execution-time
        # exceptions to a structured result, then audit + record the invocation once
        # (success or failure).  The span parents the cwd check and the inner
        # file-operation spans, so the invocation and its inner operations form one trace.
        with self._op("execute", attrs=_op_attrs(cwd, namespace_id=namespace_id, principal_id=principal_id)):
            # --- Construct session, FsOperations, and the FS-port the provider mounts ---
            session = Session(self, namespace_id=namespace_id, principal_id=principal_id)
            # session.cd enforces read permission on cwd; it runs before the try, so a
            # denial is a caller-side error that propagates (Tier 1 boundary).
            await session.cd(cwd)
            # One budget shared by the injected verbs and the native-mount FS-port, so
            # native file I/O (the primary sandbox surface) is counted and size-capped
            # just like the injected verbs — not left ungoverned.
            counter = OperationCounter(effective_limits.max_operations)
            diagnostics = RunDiagnostics()
            fs_ops = fs_operations_for(
                session, resource_limits=effective_limits, counter=counter, diagnostics=diagnostics
            )
            fs_port = SessionFsPort(
                session, resource_limits=effective_limits, counter=counter, diagnostics=diagnostics
            )
            try:
                result = await _run_until_timeout(
                    provider.execute(code=code, fs_ops=fs_ops, fs_port=fs_port, resource_limits=effective_limits),
                    timeout=effective_timeout,
                    diagnostics=diagnostics,
                )
            except asyncio.TimeoutError:
                result = ExecutionResult(success=False, error_type="timeout", error_message="Execution timed out")
            except PermissionDeniedError:
                result = ExecutionResult(
                    success=False,
                    error_type="permission_denied",
                    error_message="Access denied to path",
                )
            except NotFoundError:
                result = ExecutionResult(success=False, error_type="not_found", error_message="File not found")
            except DestinationExistsError:
                result = ExecutionResult(
                    success=False,
                    error_type="destination_exists",
                    error_message="Destination already exists",
                )
            except RetryableTransactionError:
                result = ExecutionResult(
                    success=False,
                    error_type="conflict",
                    error_message="Transaction failed; retry",
                )
            except ConflictError:
                result = ExecutionResult(
                    success=False,
                    error_type="conflict",
                    error_message="Version conflict; re-read and retry",
                )
            except VersionCollisionError:
                result = ExecutionResult(
                    success=False,
                    error_type="conflict",
                    error_message="Concurrent write; retry",
                )
            except OperationBudgetExceededError:
                result = ExecutionResult(
                    success=False,
                    error_type="budget_exceeded",
                    error_message="Operation limit reached",
                )
            except ResourceLimitExceededError:
                result = ExecutionResult(
                    success=False,
                    error_type="budget_exceeded",
                    error_message=_LISTING_REFUSED if diagnostics.listing_refused else "Resource size limit exceeded",
                )
            except ReadBudgetExceededError:
                result = ExecutionResult(
                    success=False,
                    error_type="search_unavailable",
                    error_message="Search read budget exhausted; narrow the scope or the pattern",
                )
            except ReindexRequiredError:
                result = ExecutionResult(
                    success=False,
                    error_type="search_unavailable",
                    error_message="Index cold; run vfs.reindex()",
                )
            except IndexUnavailableError:
                result = ExecutionResult(
                    success=False,
                    error_type="search_unavailable",
                    error_message="Search index unavailable",
                )
            except UnsupportedOperationError:
                result = ExecutionResult(
                    success=False,
                    error_type="unsupported",
                    error_message="Operation not supported by the VFS",
                )
            except SearchTypeUnsupportedError:
                result = ExecutionResult(
                    success=False,
                    error_type="unsupported",
                    error_message="Search type not supported by this backend",
                )
            except Exception:  # noqa: BLE001
                _log.exception("Unexpected error during vfs.execute for principal %s", principal_id)
                result = ExecutionResult(success=False, error_type="internal_error", error_message="Execution error")
            result = _apply_run_diagnostics(result, diagnostics=diagnostics, provider=provider)

            # Invocation-level audit + metrics, distinct from the per-operation audit
            # events of any state-changing file operations the executed code performed.
            await audit_execute(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                path=cwd,
                provider=provider_name,
                success=result.success,
                error_type=result.error_type,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return result

    # --- Maintenance: GC, blob registry, search index ---

    async def run_gc(self, *, namespace_id: str | None = None):
        """Run one garbage collection sweep and return its ``GCResult``.

        With ``namespace_id``, the sweep reclaims versions only in that namespace.  Without it, the sweep
        covers every namespace.  The blob phase always covers every namespace.  Only one sweep runs
        at a time, so when another sweep is running, the call changes nothing and the result has
        ``skipped=True``.

        Raises:
            RuntimeError: the sweep could not renew its lease while it ran.

        See Also:
            gc: what a sweep reclaims, and the settings that control it.
            GCResult: the counts a sweep reports.
        """
        gc = GarbageCollector(self._meta, blob_store=self._blob, config=self._config)
        attrs = {"vfs.namespace": namespace_id} if namespace_id is not None else {}
        with self._op("gc", attrs=attrs, child_spans=False):
            result = await gc.run(namespace_id)
        return result

    async def repair_blob_registry(self) -> dict[str, list[str]]:
        """Compare the blobs in storage with the blobs in the metadata store's registry, and change nothing.

        Returns a dict with two sorted lists of content hashes.  ``"unregistered_blobs"`` holds
        hashes that are in blob storage and not in the registry.  ``"missing_blobs"`` holds hashes
        that are in the registry and not in blob storage.  Both lists are empty when the two agree.

        Notes:
            The call lists every blob hash in blob storage, so its cost grows with the number of blobs.
        """
        stored = {content_hash async for content_hash in self._blob.list_hashes()}
        registered = set(await self._meta.list_registered_blob_hashes())
        return {
            "unregistered_blobs": sorted(stored - registered),
            "missing_blobs": sorted(registered - stored),
        }

    async def reindex(self, namespace_id: str, *, scope: str = "/") -> int:
        """Bring the search index of the files under ``scope`` up to date; return the number of versions updated.

        An operator calls this after a search raises ``ReindexRequiredError``, and after an index
        profile migration, so that every file has an entry under the serving profile.  ``scope`` is a
        directory, with or without its trailing slash, and selects the files beneath it by whole path
        segments: ``/src`` covers ``/src/a.py`` and not ``/src2/b.py``.  The call checks the current
        version of each file under ``scope``.  A deleted file is skipped.  So is a file whose entry is
        fresh: ready, matching the current content, and under the serving profile.  A file that is not
        UTF-8 text gets an ``unsupported`` entry, and is skipped while its content and the serving
        profile are unchanged.  An entry under an older accepted profile, or one whose indexing
        ``failed``, is derived again and counted.  Files in the trash are skipped unless ``scope`` is
        in the trash.  The call checks no principal's grants.

        An interrupted run resumes after the last page it finished, under either slash form of
        ``scope``, if the serving index profile is unchanged.  A store without a native text index has
        nothing to update, and the count is 0.

        Raises:
            ValueError: ``scope`` is not canonical.

        Notes:
            The call reads every file under ``scope`` that needs an entry, so its cost grows with the
            number of such files.

        See Also:
            VFS.search: the call that raises ``ReindexRequiredError``.
            VFS.index_profile_migrate: change the serving index profile.
        """
        require_canonical(scope)
        with self._op("reindex", attrs={"vfs.namespace": namespace_id, "vfs.path": scope}, child_spans=False):
            count = await self._indexing.reindex(dir_prefix(scope), namespace_id=namespace_id)
        return count

    async def index_profile_migrate(self, provider_key: str, *, new_params_hash: str) -> None:
        """Make ``new_params_hash`` the serving index profile of ``provider_key``, and keep the old one readable.

        An operator calls this to start an index profile migration.  New writes are indexed under the
        new profile.  Searches accept entries under the new profile and under the profiles it replaced,
        so search keeps working while the migration runs.  A migration completes with :meth:`reindex`,
        which rewrites the older entries, and :meth:`index_profile_retire`, which retires the old profile.

        Raises:
            ValueError: the metadata store has no native text search for ``provider_key``.

        See Also:
            VFS.reindex: rewrite entries under the serving profile.
            VFS.index_profile_retire: retire a profile the migration replaced.
        """
        await self._indexing.migrate_profile(provider_key, new_params_hash=new_params_hash)

    async def index_profile_retire(self, provider_key: str, *, params_hash: str) -> None:
        """Retire the index profile ``params_hash`` of ``provider_key``, and delete its entries.

        An operator calls this at the end of an index profile migration, after :meth:`reindex` has
        rewritten the files under the serving profile.  Searches stop accepting entries under the
        retired profile.

        Raises:
            ValueError: ``params_hash`` is the serving profile, or the metadata store has no native
                text search for ``provider_key``.

        See Also:
            VFS.index_profile_migrate: start a migration.
        """
        await self._indexing.retire_profile(provider_key, params_hash=params_hash)

    # --- Namespaces and grants ---

    async def grant(
        self,
        *,
        grantor_id: str,
        grantee_id: str,
        namespace_id: str,
        path_prefix: str,
        operations: set[str],
    ) -> None:
        """Grant ``grantee_id`` the ``operations`` on ``path_prefix`` in a namespace.

        Only a principal whose deciding grant for ``path_prefix`` includes ``admin`` may call this as
        ``grantor_id``.  The deciding grant is the longest prefix that applies, so a narrower grant
        without ``admin`` overrides a wider one with it.  The ``admin`` operation manages grants.  It
        does not read or write files.  ``operations`` holds any of ``read``, ``write``, ``delete``,
        ``execute``, and ``admin``.  A trash entry keeps the access of the path it held before the
        move, so a grant on a trash path confers nothing and is refused.  A refused call writes no
        grant.  With auditing enabled, the call records an audit event.

        Raises:
            ValueError: ``operations`` names an operation outside the five, or ``path_prefix`` is not
                canonical or is in the trash.  Every ``ValueError`` is raised before any storage access.
            PermissionDeniedError: ``grantor_id``'s deciding grant for ``path_prefix`` lacks ``admin``.

        See Also:
            VFS.bootstrap_admin: give the first admin of a namespace its grant.
        """
        unknown = sorted(set(operations) - _OPERATION_TYPES)
        if unknown:
            raise ValueError(f"unknown operations {unknown}; operations must be among {sorted(_OPERATION_TYPES)}")
        require_canonical(path_prefix)
        _require_grantable(path_prefix)
        if not await self._meta.check_permission(
            principal_id=grantor_id, namespace_id=namespace_id, path=path_prefix, operation="admin"
        ):
            raise PermissionDeniedError(
                f"principal {grantor_id!r} lacks admin on {path_prefix!r} in namespace {namespace_id!r}"
            )
        perm = Permission(
            id=str(ULID()),
            principal_id=grantee_id,
            namespace_id=namespace_id,
            path_prefix=path_prefix,
            operations=operations,
            created_at=datetime.now(timezone.utc),
        )
        await self._meta.set_permission(permission=perm)
        await audit_permission_change(
            self._meta,
            namespace_id=namespace_id,
            grantor_id=grantor_id,
            grantee_id=grantee_id,
            path_prefix=path_prefix,
            operations=operations,
            audit_log_enabled=self._config.audit_log_enabled,
        )

    async def bootstrap_admin(self, *, principal_id: str, namespace_id: str) -> None:
        """Give ``principal_id`` the ``admin`` operation on ``/`` in a namespace that has no admin yet.

        This call checks no caller.  It succeeds once per namespace, and only while no principal
        holds ``admin`` in it; of concurrent calls on one namespace, one succeeds.  To give an admin to
        a namespace that has lost every admin, an operator writes an ``admin`` grant on ``/`` through
        the metadata store's ``set_permission``.
        Later grants go through :meth:`grant`.  The ``admin`` operation manages grants.  It does not
        read or write files.  With auditing enabled, the call records a ``bootstrap_admin`` audit event.

        Raises:
            PermissionDeniedError: the namespace was already bootstrapped, or a principal holds ``admin`` in it.

        See Also:
            VFS.grant: make later grants, which need an admin.
        """
        rejected = f"bootstrap_admin rejected: namespace {namespace_id!r} was already bootstrapped or has an admin"
        perm = Permission(
            id=str(ULID()),
            principal_id=principal_id,
            namespace_id=namespace_id,
            path_prefix="/",
            operations={"admin"},
            created_at=datetime.now(timezone.utc),
        )
        # The check for an admin and the grant have no record to lock, so the namespace is
        # first claimed through the set_name() uniqueness gate.  Each call claims under a new
        # entity id, so a second claim of the same namespace raises ConflictError.  The claim
        # is never released: bootstrap is single-use.  On a transactional store a failed
        # grant rolls the claim back with it.
        async with self._meta.transaction():
            try:
                await self._meta.set_name(
                    entity_type=_BOOTSTRAP_CLAIM, entity_id=str(ULID()), display_name=namespace_id
                )
            except ConflictError as exc:
                raise PermissionDeniedError(rejected) from exc
            if await self._meta.has_any_admin(namespace_id=namespace_id):
                raise PermissionDeniedError(rejected)
            await self._meta.set_permission(permission=perm)
        event = AuditEvent(
            event_id=str(ULID()),
            timestamp=datetime.now(timezone.utc),
            namespace_id=namespace_id,
            principal_id=principal_id,
            operation="bootstrap_admin",
            detail={"path_prefix": "/", "operations": ["admin"]},
        )
        await audit(self._meta, event=event, audit_log_enabled=self._config.audit_log_enabled)

    async def create_namespace(self, display_name: str, *, principal_id: str) -> Namespace:
        """Create a namespace named ``display_name`` and return its ``Namespace`` record.

        ``principal_id`` is recorded as the namespace's creator.  The call checks no grants, and it gives
        the creator none.  With auditing enabled, the call records a ``create_namespace`` audit event in
        the new namespace.

        Raises:
            ConflictError: another namespace has the name ``display_name``.

        See Also:
            VFS.bootstrap_admin: give a principal the first ``admin`` grant in the new namespace.
        """
        ns = Namespace(
            id=str(ULID()),
            display_name=display_name,
            created_at=datetime.now(timezone.utc),
            created_by=principal_id,
        )
        # set_name() is the uniqueness gate: a duplicate display_name raises ConflictError
        # and writes nothing, so claiming the name BEFORE persisting the namespace prevents
        # an orphan entity even on a no-op transaction() (every MongoDB deployment). On a
        # transactional store the whole block still rolls back atomically.
        async with self._meta.transaction():
            await self._meta.set_name(entity_type="namespace", entity_id=ns.id, display_name=display_name)
            await self._meta.put_namespace(namespace=ns)
            await audit_namespace_creation(
                self._meta,
                namespace_id=ns.id,
                principal_id=principal_id,
                display_name=display_name,
                audit_log_enabled=self._config.audit_log_enabled,
            )
        return ns

    async def create_principal(self, display_name: str, *, principal_type: str = "agent") -> Principal:
        """Create a principal named ``display_name`` and return its ``Principal`` record.

        The principal gets a random UUID4 as its ``id``.  ``principal_type`` is a free-form label.
        A new principal has no grants.

        Raises:
            ConflictError: another principal has the name ``display_name``.

        See Also:
            VFS.grant: give the principal access.
        """
        p = Principal(
            id=str(uuid.uuid4()),
            display_name=display_name,
            principal_type=principal_type,
            created_at=datetime.now(timezone.utc),
        )
        # set_name() is the uniqueness gate: a duplicate display_name raises ConflictError
        # and writes nothing, so claiming the name BEFORE persisting the principal prevents
        # an orphan entity even on a no-op transaction() (every MongoDB deployment). On a
        # transactional store the whole block still rolls back atomically.
        async with self._meta.transaction():
            await self._meta.set_name(entity_type="principal", entity_id=p.id, display_name=display_name)
            await self._meta.put_principal(principal=p)
        return p

    async def resolve_name(self, display_name: str, *, entity_type: str) -> str | None:
        """Return the id of the entity named ``display_name``, or ``None`` when no entity has that name.

        ``entity_type`` is ``"namespace"`` or ``"principal"``.  Names are unique within one type.

        See Also:
            VFS.create_namespace: create a namespace with a name.
            VFS.create_principal: create a principal with a name.
        """
        return await self._meta.resolve_name(entity_type=entity_type, display_name=display_name)
