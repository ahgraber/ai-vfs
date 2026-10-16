"""VFS orchestrator — the main entry point for file system operations."""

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
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, Protocol, TypeVar
import uuid

import blake3
import setproctitle
from ulid import ULID

from vfs._paths import TRASH_PREFIX, dir_prefix, in_trash, require_canonical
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

#: Built-in adapters with no optional dependency, mapping URI scheme to class.
_METADATA_SCHEMES = {
    "sqlite:///": SQLiteMetadataStore,
}
_BLOB_SCHEMES = {
    "file:///": LocalFSBlobStore,
}

#: Adapters resolved lazily because they require an installable extra.
#: scheme -> (extra_name, driver_module, adapter_module, class_name).
#: Driver-backed adapters receive the full URI (asyncpg/motor/aiobotocore parse it themselves).
_METADATA_OPTIONAL = {
    "postgresql://": ("postgres", "asyncpg", "vfs.stores.postgres_metadata", "PostgresMetadataStore"),
    "mongodb://": ("mongo", "motor", "vfs.stores.mongo_metadata", "MongoMetadataStore"),
}
_BLOB_OPTIONAL = {
    "s3://": ("s3", "aiobotocore", "vfs.stores.s3_blob", "S3BlobStore"),
}


def _op_attrs(path: str, *, namespace_id: str, principal_id: str) -> dict[str, str]:
    """Return the span attributes of an operation on ``path`` in a namespace."""
    return {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id}


class _BlobFenceConflictError(Exception):
    """Internal signal that GC fenced a hash between registration and publication."""


@dataclass(kw_only=True)
class _MovePlan:
    """The renames ``(file_id, src, dst)`` and occupants ``(file_id, path)`` a move intends."""

    renames: list[tuple[str, str, str]] = field(default_factory=list)
    occupants: list[tuple[str, str]] = field(default_factory=list)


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


_MAX_PUBLISH_ATTEMPTS: int = 5
"""Attempts, the first included, that write, copy, rollback, and delete make to publish a version.

An attempt is repeated when another writer made a different version current after the attempt
read the file, took the same version number, or created the path first, and (write, copy,
rollback) when GC fenced the content hash before publication.

``stat``, ``stat_many``, and ``lookup`` use the same budget to bound how many times they read a path whose
record and current version disagree: a reader only needs to outlast the writers' own retries.
"""

_MAX_MOVE_TRANSACTION_ATTEMPTS: int = 3
"""Attempts, the first included, that a move makes while its transaction fails with ``RetryableTransactionError``."""

_FENCE_WAIT_BUDGET_SECONDS: float = 5.0
"""Total time a writer backs off on a live GC reclaim fence before raising ``ConflictError``."""

_FENCE_WAIT_INITIAL_SECONDS: float = 0.01
"""First backoff delay while a GC reclaim fence holds a hash; doubles per retry."""

_FENCE_WAIT_MAX_DELAY_SECONDS: float = 0.5
"""Largest single backoff delay while waiting on a GC reclaim fence."""

_MAX_FULLTEXT_TERMS: int = 128
"""Maximum whitespace-split term count accepted for a FULLTEXT query.

ALL mode binds the whole query as one parameter regardless of count, but ANY mode grows one
SQL expression + bind parameter per term on both backends; this cap bounds that growth and
stays well below the PostgreSQL ~32767 bind-parameter ceiling that ANY would otherwise approach.
"""

_OPERATION_TYPES: frozenset[str] = frozenset({"read", "write", "delete", "execute", "admin"})
"""The operation types of a permission rule (``OperationGranularity``), which ``require_permission`` checks."""

_SEARCH_TYPES: frozenset[SearchType] = frozenset(
    {SearchType.GLOB, SearchType.FIND, SearchType.REGEX, SearchType.FULLTEXT}
)
"""The search types ``VFS.search`` serves."""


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


class _ReadableCheck(Protocol):
    """Return whether the principal may read the file ``meta`` describes at ``path``."""

    def __call__(self, *, path: str, meta: FileMeta) -> bool: ...


def _governing_path(path: str, *, meta: FileMeta) -> str:
    """Return the path whose rules govern access to ``meta`` at ``path``.

    A trash entry is governed by the path it held before displacement, which every displacement
    records, so a rule on the trash prefix never exposes a displaced file.
    """
    return (meta.former_path or path) if in_trash(path) else path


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


_T = TypeVar("_T")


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

    A bash command can catch the FS-port's listing refusal (``du`` does) and still exit 0,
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


def _child_key(child: FileMeta | DirectoryEntry) -> tuple[str, bool]:
    """Return the ``(name, is_dir)`` position of a ``list_children`` entry."""
    if isinstance(child, DirectoryEntry):
        return child.name, True
    return posixpath.basename(child.path), False


class VFS:
    """Virtual file system orchestrator."""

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
        for scheme, cls in _METADATA_SCHEMES.items():
            if uri.startswith(scheme):
                return cls(uri[len(scheme) :], pool_size=1)
        for scheme, spec in _METADATA_OPTIONAL.items():
            if uri.startswith(scheme):
                adapter = _load_optional_adapter(scheme, spec=spec)
                if scheme.startswith("postgresql"):
                    return adapter(uri, pool_size=self._config.metadata_pool_size)
                return adapter(uri)
        supported = ", ".join([*_METADATA_SCHEMES, *_METADATA_OPTIONAL])
        raise ValueError(f"Unsupported metadata URI {uri!r}. Supported: {supported}")

    def _resolve_blob_store(self):
        uri = self._config.blob_store_uri
        for scheme, cls in _BLOB_SCHEMES.items():
            if uri.startswith(scheme):
                return self._maybe_wrap_cache(cls(uri[len(scheme) :]), uri=uri)
        for scheme, spec in _BLOB_OPTIONAL.items():
            if uri.startswith(scheme):
                store = _load_optional_adapter(scheme, spec=spec)(uri)
                return self._maybe_wrap_cache(store, uri=uri)
        supported = ", ".join([*_BLOB_SCHEMES, *_BLOB_OPTIONAL])
        raise ValueError(f"Unsupported blob URI {uri!r}. Supported: {supported}")

    def _maybe_wrap_cache(self, store, *, uri: str):
        cache_enabled = self._config.blob_cache_enabled
        if cache_enabled is None:
            if uri.startswith("file:///"):
                return store
            cache_enabled = True
        if not cache_enabled:
            return store
        cache_dir = self._config.blob_cache_dir or tempfile.mkdtemp(prefix="vfs-cache-")
        return CachedBlobStore(store, cache_dir=cache_dir, max_size_mb=self._config.blob_cache_max_size_mb)

    async def initialize(self, *, set_proc_title: bool = False) -> None:
        """Initialize storage backends and optionally set the process title."""
        await self._meta.initialize()
        nts = self._meta.native_text_search()
        if self._config.otel_enabled and nts is not None:
            instrument_calls(nts, prefix="search", protocol=NativeTextSearch)
        if set_proc_title:
            setproctitle.setproctitle("ai-vfs: service")

    async def close(self) -> None:
        """Close the metadata store, then the blob store."""
        await self._meta.close()
        await self._blob.close()

    async def repair_blob_registry(self) -> dict[str, list[str]]:
        """Report divergence between blob storage and the registry without deleting data."""
        stored = {content_hash async for content_hash in self._blob.list_hashes()}
        registered = set(await self._meta.list_registered_blob_hashes())
        return {
            "unregistered_blobs": sorted(stored - registered),
            "missing_blobs": sorted(registered - stored),
        }

    # --- Telemetry helper ---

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

    # --- Permission check ---

    async def require_permission(self, path: str, *, namespace_id: str, principal_id: str, operation: str) -> None:
        """Return when ``principal_id`` may perform ``operation`` on ``path``; raise the error an operation would.

        The decision is the one a VFS operation of that type makes on that single path, so
        ``execute`` also needs ``read`` on ``path``, the run's ``cwd``:
        ``PermissionDeniedError``, or ``NotFoundError`` for a trash path the principal may not
        use or that no file holds.  ``write``, ``execute``, and ``admin`` on a trash path
        raise the ``ValueError`` that writing into the trash, running code there, and granting
        on it raise.  An ``operation`` outside the grantable types, or a non-canonical
        ``path``, raises ``ValueError``.  Every ``ValueError`` is raised before any storage access.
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
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation=operation)
            if operation == "execute":
                # A run also reads its cwd: execute binds its session there with cd, which checks read.
                await self._require_perm(
                    dir_prefix(path), principal_id=principal_id, namespace_id=namespace_id, operation="read"
                )

    async def _require_perm(self, path: str, *, principal_id: str, namespace_id: str, operation: str) -> None:
        """Raise unless ``principal_id`` may perform ``operation`` on ``path``.

        A trash entry is governed by the path it held before displacement, so a rule on the
        trash prefix never exposes a displaced file. Deciding
        that needs the entry itself, so a trash path the principal may not use and one that
        does not exist both raise the same ``NotFoundError``; a different error would reveal
        which entries exist. The trash root itself is readable by every principal; listing it
        shows only the entries the principal may read.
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

    async def _register_and_put_blob(self, content_hash: str, *, data: bytes) -> None:
        """Register a hash before storing bytes, waiting out a GC fence within the budget."""
        await self._touch_within_fence_wait_budget(content_hash)
        await self._blob.put(content_hash=content_hash, data=data)
        record_blob_size(len(data), otel_enabled=self._config.otel_enabled)

    async def _publish(self, version: VersionMeta, *, observed: FileMeta, expected_version: int | None = None) -> None:
        """Publish ``version`` and make it current only while the file is still at a known version.

        ``observed`` is the file record this attempt read (a new record at version 0 for a
        file it creates).  With ``expected_version`` the caller's value is the condition, and
        a mismatch raises ``ConflictError``.  Without it the condition is the observed current
        version number: a mismatch means another version became current first, or the file is
        gone, and it raises ``VersionCollisionError`` so the caller's retry loop re-reads the
        path.  A stale publish therefore never replaces a newer current version, even when GC
        has reclaimed the version number it reuses.  ``RetryableTransactionError`` from the
        store reaches the caller unchanged: it reports a failed transaction, not a version race.
        """
        if expected_version is not None:
            await self._meta.put_version(version=version, expected_version=expected_version)
            return
        observed_number = observed.current_version_number
        try:
            await self._meta.put_version(version=version, expected_version=observed_number)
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

    async def _retouch_blob_or_raise(self, content_hash: str) -> None:
        """Retouch a hash in the active transaction or signal a fence conflict."""
        if not await self._meta.retouch_blob_in_txn(content_hash=content_hash):
            raise _BlobFenceConflictError

    async def _touch_and_verify_existing_blob(self, content_hash: str) -> None:
        """Refresh an already referenced blob before publishing another reference.

        GC may have reclaimed the hash after the caller read the version that references it;
        the touch then re-registers the hash without bytes. The fresh touch keeps GC from
        claiming the hash again within the grace window, so a byte check made after it holds
        until the new version publishes.
        """
        await self._touch_within_fence_wait_budget(content_hash)
        if not await self._blob.exists(content_hash=content_hash):
            raise NotFoundError(f"content was reclaimed before it could be referenced again: {content_hash}")

    @property
    def _indexing(self) -> IndexMaintenance:
        """Native text index maintenance over this instance's stores."""
        return IndexMaintenance(self._meta, blob=self._blob)

    # --- stat / list ---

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

    async def stat(self, path: str, *, namespace_id: str, principal_id: str) -> FileStat:
        """Return the file record and its current version's size, reading no blob.

        Raises ``PermissionDeniedError``, or ``NotFoundError`` when no file holds ``path`` or
        its file has no current version yet.  ``ConflictError`` reports a file that kept
        changing while it was read.
        """
        require_canonical(path)
        with self._op("stat", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            return await self._file_stat(path, namespace_id=namespace_id, principal_id=principal_id)

    async def _file_stat(self, path: str, *, namespace_id: str, principal_id: str) -> FileStat:
        """Return ``stat``'s result inside the caller's span; raises as ``stat`` does."""
        await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="read")
        stats = await self._current_stats([path], namespace_id=namespace_id, readable=lambda *, path, meta: True)
        if path not in stats:
            raise NotFoundError(f"File not found: {namespace_id}:{path}")
        return stats[path]

    async def lookup(self, path: str, *, namespace_id: str, principal_id: str) -> FileStat | DirectoryEntry | None:
        """Return what is at ``path``: the file's ``FileStat``, a ``DirectoryEntry``, or ``None``.

        Absence the principal may observe is ``None``, not an error.  Without a trailing ``/``
        a live file at ``path`` wins over a directory there; with one, only a directory is
        reported.  A file follows ``stat``, except that a deleted file is nothing.  A path
        without a trailing ``/`` that the principal may not read raises
        ``PermissionDeniedError``, whether or not a file holds it, unless the principal may
        read a directory at that path, which is then reported; a trash path the principal may
        not use is ``None``.  A directory is reported only when the principal may read a live
        file beneath it, and the root and the trash root are directories for every principal.
        A non-canonical path raises ``ValueError`` before any storage access.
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

    async def stat_many(self, paths: list[str], *, namespace_id: str, principal_id: str) -> dict[str, FileStat]:
        """Return ``stat`` of each path the principal may read, keyed by path, as one operation.

        A path that is missing or that the principal may not read is absent, so the result
        tells the two apart no more than ``list`` does.  More than ``VFSConfig.page_max``
        paths, or a non-canonical path, raises ``ValueError`` before any storage access.
        The principal's rules are read once; each path costs one record read, and the current
        versions are read in one batch.
        """
        if len(paths) > self._config.page_max:
            raise ValueError(f"stat_many accepts at most {self._config.page_max} paths, got {len(paths)}")
        for path in paths:
            require_canonical(path)
        common = dir_prefix(posixpath.commonpath([posixpath.dirname(path) for path in paths])) if paths else "/"
        with self._op("stat_many", attrs=_op_attrs(common, namespace_id=namespace_id, principal_id=principal_id)):
            rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)

            def readable(*, path: str, meta: FileMeta) -> bool:
                return allowed(rules, path=_governing_path(path, meta=meta), operation="read")

            return await self._current_stats(paths, namespace_id=namespace_id, readable=readable)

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
        """Return one page of visible files under ``directory``, in byte order of path.

        ``limit`` defaults to ``VFSConfig.page_size``.  ``next_cursor`` is ``None`` exactly
        on the last page, and a cursor is accepted only by ``list`` with the same namespace,
        principal, path, and ``recursive``.  The cursor holds the path of the last file the
        principal was shown, so it names no path the principal cannot read.
        """
        require_canonical(directory)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": directory, "recursive": recursive}
        after = decode_cursor(cursor, op="list", bind=bind)[0] if cursor is not None else None
        with self._op("list", attrs=_op_attrs(directory, namespace_id=namespace_id, principal_id=principal_id)):
            rules = await self._meta.get_permissions(principal_id=principal_id, namespace_id=namespace_id)
            result, has_more = await self._meta.list_dir(
                namespace_id=namespace_id,
                directory=directory,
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
        """Return one page of the visible direct files and child directories of ``directory``.

        Files and directories interleave by name in byte order, a file before a directory
        of the same name.  A child directory is listed once, and only when it holds a file
        the principal may read.  Paging and cursor binding follow :meth:`list`.
        """
        require_canonical(directory)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": directory}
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

    def _page_limit(self, limit: int | None) -> int:
        """Return the page size for a collection call, refusing a limit outside 1..page_max."""
        page_limit = self._config.page_size if limit is None else limit
        if page_limit < 1 or page_limit > self._config.page_max:
            raise ValueError(f"limit must be between 1 and {self._config.page_max}")
        return page_limit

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
        """Write content and create a new immutable version.

        With ``expected_version``, the write applies only while the path's current version
        number equals it (``0`` for a path that must not exist yet): a mismatch raises
        ``ConflictError``, another writer taking the version number raises
        ``VersionCollisionError``, and another writer creating the path first raises
        ``DestinationExistsError``; none is retried.
        Without ``expected_version``, a race with another writer is retried; ``VersionCollisionError``
        reaches the caller only when the retry budget runs out.  ``ConflictError`` also reports
        content that stayed fenced by GC for the whole budget.
        """
        require_canonical(path)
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
        """Return blob content for the current version, or a specific version if version_number is given."""
        require_canonical(path)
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
        """Create a tombstone version marking the file deleted; preserves prior versions.

        Raises ``NotFoundError`` when the path holds no file.  A race with another writer
        is retried; ``VersionCollisionError`` reaches the caller only when the retry budget
        runs out.
        """
        require_canonical(path)
        with self._op("delete", attrs=_op_attrs(path, namespace_id=namespace_id, principal_id=principal_id)):
            await self._require_perm(path, principal_id=principal_id, namespace_id=namespace_id, operation="delete")
            # Like ``rm``, a delete acts on whatever file holds the path when it runs, so a
            # retry after a version-number collision re-reads the path.
            for attempt in range(_MAX_PUBLISH_ATTEMPTS):
                existing = await self._meta.get_file(namespace_id=namespace_id, path=path)
                if existing is None:
                    raise NotFoundError(f"File not found: {namespace_id}:{path}")
                tombstone = VersionMeta(
                    id=str(ULID()),
                    file_id=existing.id,
                    namespace_id=namespace_id,
                    version_number=existing.current_version_number + 1,
                    content_hash="",
                    size=0,
                    created_at=datetime.now(timezone.utc),
                    created_by=principal_id,
                    is_tombstone=True,
                )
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
        """Copy src to dst within the same namespace, sharing the underlying blob.

        Raises ``NotFoundError`` when ``src`` holds no live file.  ``expected_version`` applies
        to ``dst`` as in :meth:`write`: a mismatch raises ``ConflictError``, another writer
        taking the version number raises ``VersionCollisionError``, and another writer
        creating ``dst`` first raises ``DestinationExistsError``; none is retried.
        Without ``expected_version``, a race with another writer is retried; ``VersionCollisionError``
        reaches the caller only when the retry budget runs out.  ``ConflictError`` also reports
        content that stayed fenced by GC for the whole budget.
        """
        require_canonical(src)
        require_canonical(dst)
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
        moved: list[tuple[str, str, str]] = []
        displaced: list[tuple[str, str, str]] = []
        async with self._meta.transaction():
            if src.endswith("/"):
                source_files: list[FileMeta] = []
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
                    source_files.extend(page)
                    if not has_more:
                        break
                    after = page[-1].path
                if not source_files:
                    raise NotFoundError(f"Source not found: {namespace_id}:{src}")
                source_ids = {file.id for file in source_files}
                destinations = [(file, dst + file.path[len(src) :]) for file in source_files]
                # A nested ``.trash`` below the source lands in the reserved prefix when the
                # destination is the root, so each mapped path is checked, not only ``dst``.
                for _source, destination_path in destinations:
                    _require_writable(destination_path)
                occupants = []
                for _source, destination_path in destinations:
                    occupant = await self._meta.get_file(namespace_id=namespace_id, path=destination_path)
                    if occupant is not None and occupant.id not in source_ids:
                        occupants.append(occupant)
                await self._meta.lock_files_for_update(
                    file_ids=[file.id for file in source_files] + [occupant.id for occupant in occupants]
                )
                plan.renames = [(file.id, file.path, destination_path) for file, destination_path in destinations]
                plan.occupants = [(occupant.id, occupant.path) for occupant in occupants]
                for occupant in occupants:
                    if not occupant.is_deleted and not replace:
                        raise DestinationExistsError(f"Destination already exists: {occupant.path}")
                    trashed = await self._meta.displace_to_trash(file_id=occupant.id)
                    displaced.append((occupant.id, occupant.path, trashed.path))
                moved = await self._meta.rename_dir(namespace_id=namespace_id, src=src, dst=dst)
            else:
                source_file = await self._meta.get_file(namespace_id=namespace_id, path=src)
                # A trash entry is movable out even when tombstoned; it keeps
                # its deleted state, and a later write to its new path revives it.
                if source_file is None or (source_file.is_deleted and not src.startswith(TRASH_PREFIX)):
                    raise NotFoundError(f"Source not found: {namespace_id}:{src}")
                occupant = await self._meta.get_file(namespace_id=namespace_id, path=dst)
                lock_ids = [source_file.id]
                if occupant is not None and occupant.id != source_file.id:
                    lock_ids.append(occupant.id)
                await self._meta.lock_files_for_update(file_ids=lock_ids)
                source_file = await self._meta.get_file(namespace_id=namespace_id, path=src)
                if source_file is None:
                    raise NotFoundError(f"Source not found: {namespace_id}:{src}")
                occupant = await self._meta.get_file(namespace_id=namespace_id, path=dst)
                plan.renames = [(source_file.id, src, dst)]
                if occupant is not None and occupant.id != source_file.id:
                    if not occupant.is_deleted and not replace:
                        raise DestinationExistsError(f"Destination already exists: {dst}")
                    plan.occupants = [(occupant.id, dst)]
                    trashed = await self._meta.displace_to_trash(file_id=occupant.id)
                    displaced.append((occupant.id, dst, trashed.path))
                if src.startswith(TRASH_PREFIX):
                    await self._meta.restore_from_trash(file_id=source_file.id, src=src, dst=dst)
                else:
                    await self._meta.rename_file(file_id=source_file.id, src=src, dst=dst)
                moved = [(source_file.id, src, dst)]
        return moved, displaced

    async def _audit_partial_move(
        self,
        plan: _MovePlan,
        *,
        namespace_id: str,
        principal_id: str,
        replace: bool,
    ) -> None:
        """Audit the part of a failed move that persisted, if any did.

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

    async def move(
        self,
        *,
        src: str,
        dst: str,
        namespace_id: str,
        principal_id: str,
        replace: bool = False,
    ) -> VersionMeta:
        """Rename a file or subtree without creating a version.

        Raises ``ValueError`` before any storage access when ``src`` and ``dst`` are not both
        files or both directories, when a directory would move into itself, when a trash
        directory would move whole, or when ``dst`` is in the trash.  The store's transaction
        is retried on ``RetryableTransactionError``, which reaches the caller only after the
        last attempt fails.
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
                    if isinstance(exc, RetryableTransactionError) and attempt < _MAX_MOVE_TRANSACTION_ATTEMPTS - 1:
                        await asyncio.sleep(0)
                        continue
                    await self._audit_partial_move(
                        plan, namespace_id=namespace_id, principal_id=principal_id, replace=replace
                    )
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

        Paging and cursor binding follow :meth:`list`; the cursor is bound to ``path`` and
        holds the number of the last version returned.

        Raises ``NotFoundError`` when no file owns ``path``, including a file that moved
        away while a caller paged its history; its history is under its new path.
        """
        require_canonical(path)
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
        """Create a new version restoring target_version's content.

        Raises ``NotFoundError`` when the path or the version does not exist, and
        ``ConflictError`` when the path comes to hold a different file during the retries.
        A race with another writer is retried; ``VersionCollisionError`` reaches the caller
        only when the retry budget runs out.  ``ConflictError`` also reports content that
        stayed fenced by GC for the whole budget.  A path in the trash prefix raises
        ``ValueError`` before any storage access: a trash entry's content does not change.
        """
        require_canonical(path)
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
                audit_log_enabled=self._config.audit_log_enabled,
            )
            return new_version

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
        """Return one page of search results in ``scope``, silently pruning what the principal cannot read.

        ``scope`` names a directory: ``"/src"`` searches ``/src/``, never a sibling such as
        ``/srcfoo/``.  A scope without a trailing slash that names a file the principal may
        read raises ``ValueError``; one that names a file the principal may not read answers
        as a path that holds nothing would.
        ``recursive=False`` searches only the files directly under ``scope``.
        ``match_mode`` applies only to ``FULLTEXT`` (``ALL`` = strict-AND, ``ANY`` =
        ranked-OR).  Paging follows :meth:`list`; the cursor is bound to every argument other
        than ``limit`` and, for ``FULLTEXT``, to the index profile serving the search.

        Results are ordered by type: GLOB and FIND by path; REGEX in ``grep -r`` order (the
        matches of one path contiguous and in line order); FULLTEXT by descending rank.

        Each page reads only what it needs: the store selects files, candidates, and
        occurrences a batch at a time, from the cursor up to the first result after the
        page.

        Dispatch
        --------
        - ``GLOB`` / ``FIND``: the built-in search over metadata, with no blob reads.
        - ``REGEX`` / ``FULLTEXT``: the store's ``NativeTextSearch`` capability when present;
          every page first checks that the files it covers are freshly indexed and raises
          :class:`~vfs.errors.ReindexRequiredError` otherwise.
        - Without the capability, ``REGEX`` reads the files the principal may read in path
          order, at most 10 per page, and ``FULLTEXT`` raises :class:`~vfs.errors.SearchTypeUnsupportedError`.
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

    async def _refuse_readable_file_scope(self, path: str, *, namespace_id: str, principal_id: str) -> None:
        """Raise ``ValueError`` when ``path``, a scope given without a trailing slash, names a readable file.

        A file the principal may not read is not refused, so the search answers as it would
        for a path that holds nothing (``InvisiblePruning``).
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

    def _native_search_for(self, search_type: SearchType, *, query: str) -> NativeTextSearch | None:
        """Return the store's native text search for ``search_type``, refusing a search this VFS cannot serve.

        Returns ``None`` for GLOB and FIND, and for REGEX when the store lacks the capability.
        Raises ``ValueError`` for an unsupported search type or a FULLTEXT query with too
        many terms, and ``SearchTypeUnsupportedError`` for FULLTEXT without the capability.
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

    # --- iterate all ---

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

    def iter_list(
        self, directory: str, *, namespace_id: str, principal_id: str, recursive: bool = False
    ) -> AsyncIterator[FileMeta]:
        """Yield every file :meth:`list` pages through, in the same order, one page at a time.

        A page is fetched only when the consumer asks for an item beyond the pages already
        fetched, so stopping early costs no further requests.  There is no total cap.
        """
        return self._iter_pages(
            lambda cursor: self.list(
                directory, namespace_id=namespace_id, principal_id=principal_id, recursive=recursive, cursor=cursor
            )
        )

    def iter_children(
        self, directory: str, *, namespace_id: str, principal_id: str
    ) -> AsyncIterator[FileMeta | DirectoryEntry]:
        """Yield every entry :meth:`list_children` pages through; fetching follows :meth:`iter_list`."""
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
        """Yield every result :meth:`search` pages through; fetching follows :meth:`iter_list`."""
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
        """Yield every version :meth:`versions` pages through, newest first; fetching follows :meth:`iter_list`."""
        return self._iter_pages(
            lambda cursor: self.versions(path, namespace_id=namespace_id, principal_id=principal_id, cursor=cursor)
        )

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
        """Execute ``code`` in a sandboxed provider, returning an ``ExecutionResult``.

        Two-tier error contract
        -----------------------
        **Tier 1** — raises before the provider runs:

        - ``ValueError`` for malformed arguments (non-canonical ``cwd``), a ``cwd`` in the
          trash prefix, or an unknown provider name.
        - ``ImportError`` (actionable "install ai-vfs[extra]") when the provider's
          optional dependency is absent.
        - ``PermissionDeniedError`` when the principal lacks ``execute`` permission on
          ``cwd`` (before any session or provider is constructed), or ``read`` permission
          on ``cwd`` (raised by the session's ``cd`` inside the execute span) — consistent
          with every other VFS operation.

        **Tier 2** — all exceptions arising *after* dispatch begins are translated to
        ``ExecutionResult(success=False, ...)``; no raw traceback, host path, or
        adapter-internal detail appears in ``error_message``.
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
        await self._require_perm(cwd, principal_id=principal_id, namespace_id=namespace_id, operation="execute")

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

    # --- GC / reindex ---

    async def run_gc(self, *, namespace_id: str | None = None):
        """Run garbage collection and return a GCResult."""
        gc = GarbageCollector(self._meta, blob_store=self._blob, config=self._config)
        attrs = {"vfs.namespace": namespace_id} if namespace_id is not None else {}
        with self._op("gc", attrs=attrs, child_spans=False):
            result = await gc.run(namespace_id)
        return result

    async def reindex(self, namespace_id: str, *, scope: str = "/") -> int:
        """Backfill search metadata for files in scope; returns the count of versions updated.

        With the store's ``NativeTextSearch`` capability, each file's text artifact and
        ``search_meta`` update commit together, and binary (non-UTF-8) files receive an
        ``unsupported`` artifact.  Without it there is no index to repair, and the count is 0.
        An interrupted run resumes after the last page it finished, while the serving
        index profile is unchanged.
        """
        require_canonical(scope)
        with self._op("reindex", attrs={"vfs.namespace": namespace_id, "vfs.path": scope}, child_spans=False):
            count = await self._indexing.reindex(scope, namespace_id=namespace_id)
        return count

    async def index_profile_migrate(self, provider_key: str, *, new_params_hash: str) -> None:
        """Begin a dual-profile migration with ``new_params_hash`` serving new writes."""
        await self._indexing.migrate_profile(provider_key, new_params_hash=new_params_hash)

    async def index_profile_retire(self, provider_key: str, *, params_hash: str) -> None:
        """Retire a non-serving profile and sweep its derived text artifacts."""
        await self._indexing.retire_profile(provider_key, params_hash=params_hash)

    # --- Namespace / permission helpers ---

    async def grant(
        self,
        *,
        grantor_id: str,
        grantee_id: str,
        namespace_id: str,
        path_prefix: str,
        operations: set[str],
    ) -> None:
        """Grant `grantee_id` the given operations on `path_prefix`.

        The `grantor_id` principal MUST hold the `admin` operation on
        `path_prefix` (or a less-specific prefix that covers it) within the
        namespace; otherwise `PermissionDeniedError` is raised and no permission
        row is written.

        A `path_prefix` in the trash prefix raises `ValueError` before the admin
        check or any storage access: a trash entry keeps the access of the path
        it held before displacement, so a grant there could confer nothing.
        """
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
        """One-time grant of `admin` on `/` to the first admin in an empty namespace.

        Rejected with `PermissionDeniedError` if any principal already holds
        admin in this namespace — the bootstrap door closes as soon as the
        first admin exists. Subsequent grants must go through the gated
        `grant()` path.
        """
        if await self._meta.has_any_admin(namespace_id=namespace_id):
            raise PermissionDeniedError(
                f"bootstrap_admin rejected: namespace {namespace_id!r} already has at least one admin"
            )
        perm = Permission(
            id=str(ULID()),
            principal_id=principal_id,
            namespace_id=namespace_id,
            path_prefix="/",
            operations={"admin"},
            created_at=datetime.now(timezone.utc),
        )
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
        """Create and register a namespace, returning the Namespace record.

        ``principal_id`` is recorded as the namespace's creator.
        Raises ``ConflictError`` when ``display_name`` is taken.  With auditing enabled,
        records a ``create_namespace`` audit event in the new namespace.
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
        """Create and register a principal (UUID4 id), returning the Principal record."""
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
        """Return the entity ID for a display name, or None."""
        return await self._meta.resolve_name(entity_type=entity_type, display_name=display_name)
