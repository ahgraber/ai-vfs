"""VFS orchestrator — the main entry point for file system operations."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import importlib
import importlib.util
import inspect
import logging
import math
import posixpath
import tempfile
import time
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar
import uuid

import blake3
import setproctitle
from ulid import ULID

from vfs._paths import in_trash, parent_key
from vfs.access.evaluate import allowed, prefix_matches
from vfs.config import VFSConfig
from vfs.errors import (
    ConflictError,
    DestinationExistsError,
    IndexUnavailableError,
    NotFoundError,
    OperationBudgetExceededError,
    PermissionDeniedError,
    ReadBudgetExceededError,
    ReindexRequiredError,
    ResourceLimitExceededError,
    SearchTypeUnsupportedError,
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
    record_search_candidates,
    vfs_span,
)
from vfs.paging import DEFAULT_PAGE_SIZE, Page, decode_cursor, encode_cursor
from vfs.protocols.blob import BlobStore
from vfs.protocols.execution import ExecutionProvider, ExecutionResult, ResourceLimits
from vfs.protocols.metadata import MetadataStore
from vfs.protocols.search import (
    FindPredicates,
    NativeTextSearch,
    SearchLimits,
    SearchMetaEntry,
    SearchProvider,
    SearchRequest,
)
from vfs.search._literal import mandatory_literal
from vfs.search._regex import RegexCompileError, compile_line_regex
from vfs.search.default import DefaultSearchProvider
from vfs.search.reader import ContentReader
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


class _BlobFenceConflictError(Exception):
    """Internal signal that GC fenced a hash between registration and publication."""


@dataclass
class _MovePlan:
    """The renames ``(file_id, src, dst)`` and occupants ``(file_id, path)`` a move intends."""

    renames: list[tuple[str, str, str]] = field(default_factory=list)
    occupants: list[tuple[str, str]] = field(default_factory=list)


def _load_optional_adapter(scheme: str, spec: tuple[str, str, str, str]) -> type:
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


_MAX_WRITE_RETRIES: int = 5
"""Maximum publication attempts for write/copy/rollback after a version-number collision or a
GC fence taking the hash between registration and publication."""

_MAX_MOVE_TRANSACTION_ATTEMPTS: int = 3
"""Maximum relational move attempts after serialization or deadlock failures."""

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


def _require_canonical(path: str) -> None:
    """Reject paths that are not absolute or not in canonical form.

    A canonical path starts with ``/`` and, after stripping at most one trailing ``/``
    (the root ``/`` is exempt from stripping), equals ``posixpath.normpath(path)``.
    This accepts the root ``/``, bare absolute paths like ``/foo``, and directory-style
    paths like ``/foo/``.  It rejects paths with ``..``, ``.`` segments, or repeated
    slashes anywhere in the path.

    Raises ValueError immediately, before any permission check or storage access.
    """
    if not path.startswith("/"):
        raise ValueError(f"path must be absolute, got {path!r}")
    check = path[:-1] if (path.endswith("/") and path != "/") else path
    if check != posixpath.normpath(check):
        raise ValueError(f"path must be canonical (no '..' or '.' segments, no repeated slashes); got {path!r}")


def _require_public_destination(path: str) -> None:
    """Reject caller-selected paths in the reserved trash namespace."""
    if in_trash(path):
        raise ValueError(f"destination path uses the reserved trash prefix: {path!r}")


def _decode_error_artifact(provider_key: str, params_hash: str, content_hash: str) -> SearchArtifact:
    """Return the ``unsupported`` artifact recorded for content that is not valid UTF-8."""
    return SearchArtifact(
        status="unsupported",
        schema_version=1,
        provider_key=provider_key,
        provider_version="2",
        params_hash=params_hash,
        content_hash=content_hash,
        created_at=datetime.now(timezone.utc),
        storage="inline",
        error_code="decode_error",
        error_message="content is not valid UTF-8",
    )


def _new_file_meta(namespace_id: str, path: str) -> FileMeta:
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


def _grants_uniform_over_subtree(rules: list[Permission], prefix: str, operations: set[str]) -> bool:
    """Return whether every path under ``prefix`` allows ``operations``.

    Holds when the rule governing ``prefix`` allows them and no narrower rule below it
    takes any of them away.
    """
    if not all(allowed(rules, prefix, operation) for operation in operations):
        return False
    return all(
        operations <= rule.operations
        for rule in rules
        if rule.path_prefix.rstrip("/") != prefix.rstrip("/") and prefix_matches(prefix, rule.path_prefix)
    )


#: Content candidates a native REGEX page verifies per store query.  Each candidate carries its
#: whole indexed text, so this bounds the texts held in memory at once.
_REGEX_CANDIDATE_BATCH: int = 64


_T = TypeVar("_T")


#: The error message of a run that failed because a directory listing exceeded the ceiling.
_LISTING_REFUSED = "Directory listing exceeded max_result_items; list a subdirectory or narrow the path"


def _apply_run_diagnostics(
    result: ExecutionResult, diagnostics: RunDiagnostics, provider: ExecutionProvider
) -> ExecutionResult:
    """Return ``result`` with the run's truncation flag, failing a bash run whose listing was refused.

    A bash command can catch the FS-port's listing refusal (``du`` does) and still exit 0,
    which would turn a refused listing into a partial result that looks complete.  A
    Python run keeps the ordinary contract: code that catches the error handled it.
    """
    result = replace(result, output_truncated=result.output_truncated or diagnostics.output_truncated)
    if (
        diagnostics.listing_refused
        and (result.success or result.error_type == "nonzero_exit")
        and provider.capabilities().language == "bash"
    ):
        result = replace(result, success=False, error_type="budget_exceeded", error_message=_LISTING_REFUSED)
    return result


def _is_line_number(value: Any) -> bool:
    return type(value) is int and value >= 1


#: The check each field of a search cursor key must pass.
_SEARCH_KEY_FIELDS: dict[str, Callable[[Any], bool]] = {
    "path": lambda value: isinstance(value, str),
    "content_hash": lambda value: isinstance(value, str),
    "line": _is_line_number,
    "line_or_none": lambda value: value is None or _is_line_number(value),
    "score": lambda value: type(value) in (int, float) and math.isfinite(value),
}


def _search_start(
    key: list[Any], search_type: SearchType, *, native: bool, scope: str, parent_path: str | None
) -> tuple[Any, ...]:
    """Return a decoded search cursor key as the page's start position.

    The key shape follows the search type: ``(path,)`` for GLOB and FIND, ``(content_hash,
    path, line)`` for native REGEX, ``(path, line or None)`` for brute-force REGEX, and
    ``(score, content_hash, path)`` for FULLTEXT.  Its path must be one the minting query
    selects: in ``scope``, directly under ``parent_path`` when set, and outside the trash
    unless ``scope`` is in it.  A page fetches the cursor's path on its own to resume
    inside it, so this check keeps a forged key inside the caller's query.

    Raises ``ValueError("invalid cursor")`` for any other key.
    """
    if search_type == SearchType.FULLTEXT:
        shape: tuple[str, ...] = ("score", "content_hash", "path")
    elif search_type == SearchType.REGEX:
        shape = ("content_hash", "path", "line") if native else ("path", "line_or_none")
    else:
        shape = ("path",)
    if len(key) != len(shape) or not all(_SEARCH_KEY_FIELDS[name](value) for name, value in zip(shape, key)):
        raise ValueError("invalid cursor")
    path = key[shape.index("path")]
    if (
        not path.startswith(scope)
        or (parent_path is not None and (posixpath.dirname(path) or "/") != parent_key(parent_path))
        or (in_trash(path) and not in_trash(scope))
    ):
        raise ValueError("invalid cursor")
    return tuple(key)


@dataclass
class _SearchRun:
    """State of one search page: its arguments, the cursor position, and the results collected.

    ``collected`` holds ``(key, result)`` pairs in result order; the page stops once it
    holds ``limit + 1``, the look-ahead that decides whether more results follow.
    ``stop_key`` is set when a brute-force page ends on a file boundary: its read budget
    ran out, or its look-ahead result lies in a later file than its last result.  The next
    page then resumes after that file instead of reading it again.
    """

    namespace_id: str
    query: str
    scope: str
    search_type: SearchType
    find_predicates: FindPredicates | None
    match_mode: FullTextMatchMode
    parent_path: str | None
    read_rules: list[Permission]
    limit: int
    start: tuple[Any, ...] | None
    collected: list[tuple[tuple[Any, ...], SearchResult]] = field(default_factory=list)
    examined: int = 0
    stop_key: tuple[Any, ...] | None = None
    provider_key: str | None = None
    accepted_params_hashes: set[str] = field(default_factory=set)

    @property
    def full(self) -> bool:
        """Whether the page holds its results plus the look-ahead result."""
        return len(self.collected) > self.limit

    def _position(self, key: tuple[Any, ...]) -> tuple[Any, ...]:
        """Return ``key`` as a value that sorts in result order (FULLTEXT ranks descending)."""
        if self.search_type == SearchType.FULLTEXT:
            return (-key[0], *key[1:])
        return key

    def decided_non_match(self, version: VersionMeta) -> bool:
        """Whether ``version``'s native index artifact confirms it cannot match a text query.

        An identity-current ``unsupported`` or ``failed`` artifact (binary or un-indexable
        content) is a decided non-match and is excluded without further work, even when
        another version holding the same content was indexed ``ready``.
        """
        if self.provider_key is None:
            return False
        artifact = version.search_meta.get(self.provider_key)
        if not isinstance(artifact, dict):
            return False
        return (
            artifact.get("status") in ("unsupported", "failed")
            and artifact.get("content_hash") == version.content_hash
            and artifact.get("params_hash") in self.accepted_params_hashes
        )

    def add(self, key: tuple[Any, ...], result: SearchResult) -> None:
        """Collect ``result`` unless its key is at or before the cursor position."""
        if self.start is None or self._position(key) > self._position(self.start):
            self.collected.append((key, result))


def _search_entry(file: FileMeta, version: VersionMeta) -> SearchMetaEntry:
    """Return the provider-facing entry for one visible file and its current version."""
    return SearchMetaEntry(
        version_id=version.id,
        path=file.path,
        content_hash=version.content_hash,
        size=version.size,
        updated_at=file.updated_at,
        version_number=version.version_number,
        is_deleted=file.is_deleted,
        search_meta=version.search_meta,
    )


def _find_predicates_bind(predicates: FindPredicates | None) -> dict[str, Any] | None:
    """Return ``predicates`` as JSON values for a search cursor's binding."""
    if predicates is None:
        return None
    return {
        name: value.isoformat() if isinstance(value, datetime) else value for name, value in asdict(predicates).items()
    }


def _child_key(child: FileMeta | DirectoryEntry) -> tuple[str, bool]:
    """Return the ``(name, is_dir)`` position of a ``list_children`` entry."""
    if isinstance(child, DirectoryEntry):
        return child.name, True
    return posixpath.basename(child.path), False


def _is_retryable_move_transaction_error(exc: BaseException) -> bool:
    """Return whether an exception chain contains a serialization/deadlock SQLSTATE."""
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "sqlstate", None) in {"40001", "40P01"}:
            return True
        if getattr(current, "pgcode", None) in {"40001", "40P01"}:
            return True
        for nested in (
            getattr(current, "orig", None),
            current.__cause__,
            current.__context__,
        ):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return False


class VFS:
    """Virtual file system orchestrator."""

    def __init__(self, config: VFSConfig | None = None) -> None:
        self._config = config or VFSConfig()
        self._meta = self._resolve_metadata_store()
        self._blob = self._resolve_blob_store()
        self._search = DefaultSearchProvider()
        # Store and provider calls made inside an operation get child spans; the native
        # text search capability exists only after initialize(), which instruments it.
        if self._config.otel_enabled:
            instrument_calls(self._meta, "metadata", MetadataStore)
            instrument_calls(self._blob, "blob", BlobStore)
            instrument_calls(self._search, "search", SearchProvider)

    def _resolve_metadata_store(self):
        uri = self._config.metadata_store_uri
        for scheme, cls in _METADATA_SCHEMES.items():
            if uri.startswith(scheme):
                return cls(uri[len(scheme) :], pool_size=1)
        for scheme, spec in _METADATA_OPTIONAL.items():
            if uri.startswith(scheme):
                adapter = _load_optional_adapter(scheme, spec)
                if scheme.startswith("postgresql"):
                    return adapter(uri, pool_size=self._config.metadata_pool_size)
                return adapter(uri)
        supported = ", ".join([*_METADATA_SCHEMES, *_METADATA_OPTIONAL])
        raise ValueError(f"Unsupported metadata URI {uri!r}. Supported: {supported}")

    def _resolve_blob_store(self):
        uri = self._config.blob_store_uri
        for scheme, cls in _BLOB_SCHEMES.items():
            if uri.startswith(scheme):
                return self._maybe_wrap_cache(cls(uri[len(scheme) :]), uri)
        for scheme, spec in _BLOB_OPTIONAL.items():
            if uri.startswith(scheme):
                store = _load_optional_adapter(scheme, spec)(uri)
                return self._maybe_wrap_cache(store, uri)
        supported = ", ".join([*_BLOB_SCHEMES, *_BLOB_OPTIONAL])
        raise ValueError(f"Unsupported blob URI {uri!r}. Supported: {supported}")

    def _maybe_wrap_cache(self, store, uri: str):
        cache_enabled = self._config.blob_cache_enabled
        if cache_enabled is None:
            if uri.startswith("file:///"):
                return store
            cache_enabled = True
        if not cache_enabled:
            return store
        cache_dir = self._config.blob_cache_dir or tempfile.mkdtemp(prefix="vfs-cache-")
        return CachedBlobStore(store, cache_dir, self._config.blob_cache_max_size_mb)

    async def initialize(self, *, set_proc_title: bool = False) -> None:
        """Initialize storage backends and optionally set the process title."""
        await self._meta.initialize()
        nts = self._meta.native_text_search()
        if self._config.otel_enabled and nts is not None:
            instrument_calls(nts, "search", NativeTextSearch)
        if set_proc_title:
            setproctitle.setproctitle("ai-vfs: service")

    async def close(self) -> None:
        """Close the metadata store and blob stores."""
        await self._meta.close()
        inner = self._blob._inner if isinstance(self._blob, CachedBlobStore) else self._blob
        # The inner store is released before the disk-cache wrapper, so a remote adapter's
        # connection pool is torn down while the cache wrapper is still intact. Its close()
        # may be sync, async, or absent (LocalFSBlobStore).
        closer = getattr(inner, "close", None)
        if closer is not None:
            result = closer()
            if inspect.isawaitable(result):
                await result
        if isinstance(self._blob, CachedBlobStore):
            self._blob.close()

    async def repair_blob_registry(self) -> dict[str, list[str]]:
        """Report divergence between blob storage and the registry without deleting data."""
        stored = {content_hash async for content_hash in self._blob.list_hashes()}
        registered = set(await self._meta.list_registered_blob_hashes())
        return {
            "unregistered_blobs": sorted(stored - registered),
            "missing_blobs": sorted(registered - stored),
        }

    # --- Permission helper ---

    async def _check_perm(self, principal_id: str, namespace_id: str, path: str, operation: str) -> None:
        """Raise unless ``principal_id`` may perform ``operation`` on ``path``.

        A trash entry is governed by the path it held before displacement, so a grant on
        ``/.trash/`` alone never exposes a displaced file. Deciding
        that needs the entry itself, so a trash path the principal may not use and one that
        does not exist both raise the same ``NotFoundError``; a different error would reveal
        which entries exist.
        """
        if path.startswith("/.trash/"):
            entry = await self._meta.get_file(namespace_id, path)
            if entry is None or not await self._meta.check_permission(
                principal_id, namespace_id, entry.former_path or path, operation
            ):
                raise NotFoundError(f"Not found: {namespace_id}:{path}")
            return
        if not await self._meta.check_permission(principal_id, namespace_id, path, operation):
            raise PermissionDeniedError(f"Principal {principal_id!r} lacks {operation!r} on {namespace_id}:{path}")

    async def _check_subtree_move_perm(self, principal_id: str, namespace_id: str, src: str, dst: str) -> None:
        """Raise unless the principal's grants allow the whole subtree move.

        Grants are path prefixes, so a move changes which grants govern each file. A move
        is therefore allowed only where the principal could copy and delete every file by
        hand: read and delete across the whole source subtree and write across the whole
        destination subtree. The decision reads the principal's grants, not the files, so
        a refusal reveals nothing about files the principal cannot read, and the error
        names no path below the two prefixes.
        """
        rules = await self._meta.get_permissions(principal_id, namespace_id)
        if not _grants_uniform_over_subtree(rules, src, {"read", "delete"}) or not _grants_uniform_over_subtree(
            rules, dst, {"write"}
        ):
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
        while not await self._meta.touch_blob(content_hash):
            if waited >= _FENCE_WAIT_BUDGET_SECONDS:
                raise ConflictError(f"content hash is fenced for reclamation: {content_hash}")
            await asyncio.sleep(delay)
            waited += delay
            delay = min(delay * 2, _FENCE_WAIT_MAX_DELAY_SECONDS)

    async def _register_and_put_blob(self, content_hash: str, content: bytes) -> None:
        """Register a hash before storing bytes, waiting out a GC fence within the budget."""
        await self._touch_within_fence_wait_budget(content_hash)
        await self._blob.put(content_hash, content)
        record_blob_size(len(content), otel_enabled=self._config.otel_enabled)

    async def _retouch_blob_or_raise(self, content_hash: str) -> None:
        """Retouch a hash in the active transaction or signal a fence conflict."""
        if not await self._meta.retouch_blob_in_txn(content_hash):
            raise _BlobFenceConflictError

    async def _touch_existing_blob(self, content_hash: str) -> None:
        """Refresh an already referenced blob before publishing another reference.

        GC may have reclaimed the hash after the caller read the version that references it;
        the touch then re-registers the hash without bytes. The fresh touch keeps GC from
        claiming the hash again within the grace window, so a byte check made after it holds
        until the new version publishes.
        """
        await self._touch_within_fence_wait_budget(content_hash)
        if not await self._blob.exists(content_hash):
            raise NotFoundError(f"content was reclaimed before it could be referenced again: {content_hash}")

    async def _serving_params_hash(self, nts: NativeTextSearch) -> str:
        """Return the params hash new artifacts use: the stored profile's, else the store default."""
        profile = await self._meta.get_index_profile(nts.provider_key)
        return nts.params_hash if profile is None else profile[0]

    async def _require_index_profile(self, provider_key: str) -> tuple[NativeTextSearch, str, set[str]]:
        """Return the native capability with its serving and accepted params hashes.

        Raises ``ValueError`` when the store has no native capability for ``provider_key``.
        """
        nts = self._meta.native_text_search()
        if nts is None or nts.provider_key != provider_key:
            raise ValueError(f"native search provider is unavailable: {provider_key}")
        profile = await self._meta.get_index_profile(provider_key)
        serving, accepted = (nts.params_hash, set()) if profile is None else profile
        return nts, serving, accepted

    async def _propagate_search_meta(self, source: VersionMeta, new_version_id: str) -> dict:
        """Copy an accepted manifest or derive the native artifact under the serving profile."""
        nts = self._meta.native_text_search()
        if nts is None:
            return source.search_meta
        accepted = await nts.accepted_params_hashes()
        artifact_dict = source.search_meta.get(nts.provider_key)
        if artifact_dict is not None:
            try:
                artifact = SearchArtifact.from_dict(artifact_dict)
            except (TypeError, ValueError):
                pass
            else:
                if artifact.content_hash == source.content_hash and artifact.params_hash in accepted:
                    return source.search_meta
        serving = await self._serving_params_hash(nts)
        content = await self._blob.get(source.content_hash)
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            derived = _decode_error_artifact(nts.provider_key, serving, source.content_hash)
        else:
            derived = await nts.index_text(new_version_id, source.content_hash, serving, text)
        return {**source.search_meta, nts.provider_key: derived.to_dict()}

    # --- stat / list ---

    async def stat(self, namespace_id: str, path: str, *, principal_id: str) -> FileMeta:
        """Return file metadata. Raises PermissionDeniedError or NotFoundError."""
        _require_canonical(path)
        t0 = time.monotonic()
        with vfs_span(
            "stat",
            {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            await self._check_perm(principal_id, namespace_id, path, "read")
            meta = await self._meta.get_file(namespace_id, path)
            if meta is None:
                raise NotFoundError(f"File not found: {namespace_id}:{path}")
            record_op(
                "stat",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return meta

    async def list(
        self,
        namespace_id: str,
        path_prefix: str,
        *,
        principal_id: str,
        recursive: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[FileMeta]:
        """Return one page of visible files under ``path_prefix``, in byte order of path.

        ``limit`` defaults to ``VFSConfig.page_size``.  ``next_cursor`` is ``None`` exactly
        on the last page, and a cursor is accepted only by ``list`` with the same namespace,
        principal, path, and ``recursive``.  The cursor holds the path of the last file the
        principal was shown, so it names no path the principal cannot read.
        """
        _require_canonical(path_prefix)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": path_prefix, "recursive": recursive}
        after = decode_cursor(cursor, "list", bind)[0] if cursor is not None else None
        t0 = time.monotonic()
        with vfs_span(
            "list",
            {"vfs.namespace": namespace_id, "vfs.path": path_prefix, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            rules = await self._meta.get_permissions(principal_id, namespace_id)
            result, has_more = await self._meta.list_dir(
                namespace_id,
                path_prefix,
                recursive=recursive,
                after=after,
                limit=page_limit,
                read_rules=rules,
            )
            next_cursor = encode_cursor("list", bind, [result[-1].path]) if has_more else None
            record_op(
                "list",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return Page(items=result, next_cursor=next_cursor)

    async def list_children(
        self,
        namespace_id: str,
        path_prefix: str,
        *,
        principal_id: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[FileMeta | DirectoryEntry]:
        """Return one page of the visible direct files and child directories of ``path_prefix``.

        Files and directories interleave by name in byte order, a file before a directory
        of the same name.  A child directory is listed once, and only when it holds a file
        the principal may read.  Paging and cursor binding follow :meth:`list`.
        """
        _require_canonical(path_prefix)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": path_prefix}
        after = tuple(decode_cursor(cursor, "list_children", bind)) if cursor is not None else None
        t0 = time.monotonic()
        with vfs_span(
            "list_children",
            {"vfs.namespace": namespace_id, "vfs.path": path_prefix, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            rules = await self._meta.get_permissions(principal_id, namespace_id)
            children, has_more = await self._meta.list_children(
                namespace_id, path_prefix, after=after, limit=page_limit, read_rules=rules
            )
            record_op(
                "list_children",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
        next_cursor = encode_cursor("list_children", bind, list(_child_key(children[-1]))) if has_more else None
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
        namespace_id: str,
        path: str,
        content: bytes,
        *,
        principal_id: str,
        expected_version: int | None = None,
    ) -> VersionMeta:
        """Write content and create a new immutable version. Raises ConflictError on CAS mismatch."""
        _require_canonical(path)
        _require_public_destination(path)
        t0 = time.monotonic()

        with vfs_span(
            "write",
            {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ) as span:
            await self._check_perm(principal_id, namespace_id, path, "write")
            content_hash = blake3.blake3(content).hexdigest()
            await self._register_and_put_blob(content_hash, content)

            # Non-native providers may return a SearchArtifact from index(); the default
            # provider returns None.
            existing = await self._meta.get_file(namespace_id, path)
            file_meta = existing or _new_file_meta(namespace_id, path)
            _artifact = await self._search.index(path, content, file_meta)
            # External boundary: SearchProvider.index() must return SearchArtifact | None.
            # Any other return (e.g. a raw dict) is out of contract; fail here with a clear
            # TypeError rather than an AttributeError deep in the call chain.
            if _artifact is not None and not isinstance(_artifact, SearchArtifact):
                raise TypeError(
                    f"SearchProvider.index() must return SearchArtifact | None; "
                    f"{type(self._search).__name__!r} returned {type(_artifact).__name__!r}. "
                    "Update the provider to return SearchArtifact or None."
                )
            base_search_meta: dict = {}
            if _artifact is not None:
                base_search_meta = {_artifact.provider_key: _artifact.to_dict()}

            # Native text search: decode content once (content is immutable across retries).
            nts = self._meta.native_text_search()
            nts_params_hash: str | None = None
            nts_text: str | None = None
            nts_unsupported_meta: dict | None = None
            if nts is not None:
                nts_params_hash = await self._serving_params_hash(nts)
                try:
                    nts_text = content.decode("utf-8")
                except UnicodeDecodeError:
                    # Content-level failure: record an unsupported artifact; write succeeds.
                    _log.warning(
                        "Content is not valid UTF-8; indexed as unsupported: namespace=%s path=%s content_hash=%s",
                        namespace_id,
                        path,
                        content_hash,
                    )
                    _unsupported = _decode_error_artifact(nts.provider_key, nts_params_hash, content_hash)
                    nts_unsupported_meta = {nts.provider_key: _unsupported.to_dict()}

            # Retry on VersionCollisionError (concurrent no-CAS write took the same
            # version_number). Re-read current state each attempt so the next try uses N+2
            # when N+1 was taken by a racing writer. CAS writes (expected_version set) are
            # not retried — the caller owns the conflict semantics.
            version: VersionMeta | None = None
            restart_blob = False
            for attempt in range(_MAX_WRITE_RETRIES):
                if attempt > 0:
                    if restart_blob:
                        await self._register_and_put_blob(content_hash, content)
                        restart_blob = False
                    existing = await self._meta.get_file(namespace_id, path)
                    file_meta = existing or _new_file_meta(namespace_id, path)
                version_number = 1 if existing is None else existing.current_version_number + 1
                now = datetime.now(timezone.utc)
                version_id = str(ULID())

                try:
                    # index_text and put_version share one transaction so a rollback
                    # of either leaves no orphan text artifact or version row.
                    async with self._meta.transaction():
                        await self._retouch_blob_or_raise(content_hash)
                        version_search_meta = base_search_meta
                        if nts is not None:
                            if nts_text is not None:
                                nts_artifact = await nts.index_text(
                                    version_id, content_hash, nts_params_hash, nts_text
                                )
                                version_search_meta = {
                                    **base_search_meta,
                                    nts.provider_key: nts_artifact.to_dict(),
                                }
                            else:
                                version_search_meta = {**base_search_meta, **(nts_unsupported_meta or {})}
                        version = VersionMeta(
                            id=version_id,
                            file_id=file_meta.id,
                            namespace_id=namespace_id,
                            version_number=version_number,
                            content_hash=content_hash,
                            size=len(content),
                            created_at=now,
                            created_by=principal_id,
                            search_meta=version_search_meta,
                        )
                        if existing is None:
                            await self._meta.put_file(file_meta)
                        await self._meta.put_version(version, expected_version=expected_version)
                    break
                except _BlobFenceConflictError as exc:
                    if attempt == _MAX_WRITE_RETRIES - 1:
                        raise ConflictError(
                            f"content hash remained fenced during publication: {content_hash}"
                        ) from exc
                    restart_blob = True
                except VersionCollisionError:
                    if expected_version is not None or attempt == _MAX_WRITE_RETRIES - 1:
                        raise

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

            duration_ms = (time.monotonic() - t0) * 1000
            record_op(
                "write",
                duration_ms,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )

        return version

    # --- read ---

    async def read(
        self,
        namespace_id: str,
        path: str,
        *,
        principal_id: str,
        version_number: int | None = None,
    ) -> bytes:
        """Return blob content for the current version, or a specific version if version_number is given."""
        _require_canonical(path)
        t0 = time.monotonic()
        with vfs_span(
            "read",
            {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            await self._check_perm(principal_id, namespace_id, path, "read")
            file_meta = await self._meta.get_file(namespace_id, path)
            if file_meta is None:
                raise NotFoundError(f"File not found: {namespace_id}:{path}")
            ver = await self._meta.get_version(file_meta.id, version_number)
            if ver is None or ver.is_tombstone:
                raise NotFoundError(f"File not found: {namespace_id}:{path}")
            data = await self._blob.get(ver.content_hash)
            record_op(
                "read",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return data

    # --- delete ---

    async def delete(self, namespace_id: str, path: str, *, principal_id: str) -> VersionMeta:
        """Create a tombstone version marking the file deleted; preserves prior versions."""
        _require_canonical(path)
        t0 = time.monotonic()
        with vfs_span(
            "delete",
            {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            await self._check_perm(principal_id, namespace_id, path, "delete")
            # Like ``rm``, a delete acts on whatever file holds the path when it runs, so a
            # retry after a version-number collision re-reads the path.
            for attempt in range(_MAX_WRITE_RETRIES):
                existing = await self._meta.get_file(namespace_id, path)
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
                    await self._meta.put_version(tombstone)
                    break
                except VersionCollisionError:
                    if attempt == _MAX_WRITE_RETRIES - 1:
                        raise

            await audit_delete(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                path=path,
                version_id=tombstone.id,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            record_op(
                "delete",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return tombstone

    # --- copy ---

    async def copy(
        self,
        namespace_id: str,
        src: str,
        dst: str,
        *,
        principal_id: str,
        expected_version: int | None = None,
    ) -> VersionMeta:
        """Copy src to dst within the same namespace, sharing the underlying blob."""
        _require_canonical(src)
        _require_canonical(dst)
        _require_public_destination(dst)
        t0 = time.monotonic()
        with vfs_span(
            "copy",
            {"vfs.namespace": namespace_id, "vfs.path": f"{src}->{dst}", "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            await self._check_perm(principal_id, namespace_id, src, "read")
            await self._check_perm(principal_id, namespace_id, dst, "write")

            src_file = await self._meta.get_file(namespace_id, src)
            src_version = None if src_file is None else await self._meta.get_version(src_file.id)
            if src_version is None or src_version.is_tombstone:
                raise NotFoundError(f"Source not found: {namespace_id}:{src}")
            await self._touch_existing_blob(src_version.content_hash)

            new_version: VersionMeta | None = None
            for attempt in range(_MAX_WRITE_RETRIES):
                dst_file = await self._meta.get_file(namespace_id, dst)
                dst_version_number = (dst_file.current_version_number + 1) if dst_file else 1
                dst_file = dst_file or _new_file_meta(namespace_id, dst)
                now = datetime.now(timezone.utc)
                version_id = str(ULID())
                try:
                    async with self._meta.transaction():
                        await self._retouch_blob_or_raise(src_version.content_hash)
                        search_meta = await self._propagate_search_meta(src_version, version_id)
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
                            await self._meta.put_file(dst_file)
                        await self._meta.put_version(new_version, expected_version=expected_version)
                    break
                except _BlobFenceConflictError as exc:
                    if attempt == _MAX_WRITE_RETRIES - 1:
                        raise ConflictError(
                            f"content hash remained fenced during publication: {src_version.content_hash}"
                        ) from exc
                    await self._touch_existing_blob(src_version.content_hash)
                except VersionCollisionError:
                    if expected_version is not None or attempt == _MAX_WRITE_RETRIES - 1:
                        raise

            await audit_copy(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                src_path=src,
                dst_path=dst,
                version_id=new_version.id,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            record_op(
                "copy",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return new_version

    # --- move ---

    async def _move_metadata_once(
        self,
        namespace_id: str,
        src: str,
        dst: str,
        *,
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
                        namespace_id, src, recursive=True, include_trash=True, after=after, limit=self._config.page_max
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
                    _require_public_destination(destination_path)
                occupants = []
                for _source, destination_path in destinations:
                    occupant = await self._meta.get_file(namespace_id, destination_path)
                    if occupant is not None and occupant.id not in source_ids:
                        occupants.append(occupant)
                await self._meta.lock_files_for_update(
                    [file.id for file in source_files] + [occupant.id for occupant in occupants]
                )
                plan.renames = [(file.id, file.path, destination_path) for file, destination_path in destinations]
                plan.occupants = [(occupant.id, occupant.path) for occupant in occupants]
                for occupant in occupants:
                    if not occupant.is_deleted and not replace:
                        raise DestinationExistsError(f"Destination already exists: {occupant.path}")
                    trashed = await self._meta.displace_to_trash(occupant.id)
                    displaced.append((occupant.id, occupant.path, trashed.path))
                moved = await self._meta.rename_prefix(namespace_id, src, dst)
            else:
                source_file = await self._meta.get_file(namespace_id, src)
                # A trash entry is movable out even when tombstoned; it keeps
                # its deleted state, and a later write to its new path revives it.
                if source_file is None or (source_file.is_deleted and not src.startswith("/.trash/")):
                    raise NotFoundError(f"Source not found: {namespace_id}:{src}")
                occupant = await self._meta.get_file(namespace_id, dst)
                lock_ids = [source_file.id]
                if occupant is not None and occupant.id != source_file.id:
                    lock_ids.append(occupant.id)
                await self._meta.lock_files_for_update(lock_ids)
                source_file = await self._meta.get_file(namespace_id, src)
                if source_file is None:
                    raise NotFoundError(f"Source not found: {namespace_id}:{src}")
                occupant = await self._meta.get_file(namespace_id, dst)
                plan.renames = [(source_file.id, src, dst)]
                if occupant is not None and occupant.id != source_file.id:
                    if not occupant.is_deleted and not replace:
                        raise DestinationExistsError(f"Destination already exists: {dst}")
                    plan.occupants = [(occupant.id, dst)]
                    trashed = await self._meta.displace_to_trash(occupant.id)
                    displaced.append((occupant.id, dst, trashed.path))
                if src.startswith("/.trash/"):
                    await self._meta.restore_from_trash(source_file.id, src, dst)
                else:
                    await self._meta.rename_file(source_file.id, src, dst)
                moved = [(source_file.id, src, dst)]
        return moved, displaced

    async def _audit_partial_move(
        self,
        namespace_id: str,
        principal_id: str,
        plan: _MovePlan,
        *,
        replace: bool,
    ) -> None:
        """Audit the part of a failed move that persisted, if any did.

        A transactional store rolled the attempt back, so nothing matches and no event is
        written; a best-effort store may have kept some renames and displacements.
        """
        moved = []
        for file_id, src, dst in plan.renames:
            file = await self._meta.get_file_by_id(file_id)
            if file is not None and file.path == dst:
                moved.append((file_id, src, dst))
        displaced = []
        for file_id, former_path in plan.occupants:
            file = await self._meta.get_file_by_id(file_id)
            if file is not None and file.path.startswith("/.trash/") and file.former_path == former_path:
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
        namespace_id: str,
        src: str,
        dst: str,
        *,
        principal_id: str,
        replace: bool = False,
    ) -> VersionMeta:
        """Rename a file or subtree without creating a version."""
        _require_canonical(src)
        _require_canonical(dst)
        _require_public_destination(dst)
        if src.endswith("/") != dst.endswith("/"):
            raise ValueError(
                "move source and destination must both be directory prefixes (ending in '/') "
                f"or both be file paths: {src!r} -> {dst!r}"
            )
        # POSIX ``mv`` refuses this too; from ``/`` it would also carry ``/.trash/`` entries
        # out of the reserved prefix with their former paths still recorded.
        if src.endswith("/") and dst.startswith(src):
            raise ValueError(f"move destination is inside its own source: {src!r} -> {dst!r}")
        # A trash entry is governed by its former path, which a grants-only subtree check
        # cannot see, so entries leave the trash one file at a time.
        if src.endswith("/") and src.startswith("/.trash/"):
            raise ValueError(f"trash entries are restored one file at a time, not as a directory: {src!r}")
        t0 = time.monotonic()
        with vfs_span(
            "move",
            {"vfs.namespace": namespace_id, "vfs.path": f"{src}->{dst}", "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            if src.endswith("/"):
                await self._check_subtree_move_perm(principal_id, namespace_id, src, dst)
            else:
                await self._check_perm(principal_id, namespace_id, src, "read")
                await self._check_perm(principal_id, namespace_id, src, "delete")
                await self._check_perm(principal_id, namespace_id, dst, "write")

            for attempt in range(_MAX_MOVE_TRANSACTION_ATTEMPTS):
                plan = _MovePlan()
                try:
                    moved, displaced = await self._move_metadata_once(
                        namespace_id,
                        src,
                        dst,
                        replace=replace,
                        plan=plan,
                    )
                    break
                except Exception as exc:
                    retryable = _is_retryable_move_transaction_error(exc)
                    if retryable and attempt < _MAX_MOVE_TRANSACTION_ATTEMPTS - 1:
                        await asyncio.sleep(0)
                        continue
                    await self._audit_partial_move(namespace_id, principal_id, plan, replace=replace)
                    if retryable:
                        raise ConflictError("move transaction failed after three attempts") from exc
                    raise

            current_version = await self._meta.get_version(moved[0][0])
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
            record_op(
                "move",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return current_version

    # --- versions / rollback ---

    async def versions(
        self,
        namespace_id: str,
        path: str,
        *,
        principal_id: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[VersionMeta]:
        """Return one page of the version history of the file at ``path``, newest first.

        Paging and cursor binding follow :meth:`list`; the cursor is bound to ``path`` and
        holds the number of the last version returned.  A path no file owns has an empty
        history.
        """
        _require_canonical(path)
        page_limit = self._page_limit(limit)
        bind = {"namespace": namespace_id, "principal": principal_id, "path": path}
        after = decode_cursor(cursor, "versions", bind)[0] if cursor is not None else None
        t0 = time.monotonic()
        with vfs_span(
            "versions",
            {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            await self._check_perm(principal_id, namespace_id, path, "read")
            file_meta = await self._meta.get_file(namespace_id, path)
            if file_meta is None:
                result, has_more = [], False
            else:
                result, has_more = await self._meta.list_versions(file_meta.id, after=after, limit=page_limit)
            record_op(
                "versions",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            next_cursor = encode_cursor("versions", bind, [result[-1].version_number]) if has_more else None
            return Page(items=result, next_cursor=next_cursor)

    async def rollback(
        self,
        namespace_id: str,
        path: str,
        target_version: int,
        *,
        principal_id: str,
    ) -> VersionMeta:
        """Create a new version restoring target_version's content."""
        _require_canonical(path)
        t0 = time.monotonic()
        with vfs_span(
            "rollback",
            {"vfs.namespace": namespace_id, "vfs.path": path, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            await self._check_perm(principal_id, namespace_id, path, "write")
            existing = await self._meta.get_file(namespace_id, path)
            target = None if existing is None else await self._meta.get_version(existing.id, target_version)
            if target is None:
                raise NotFoundError(f"Version {target_version} not found for {namespace_id}:{path}")
            await self._touch_existing_blob(target.content_hash)

            # Each retry re-reads the file, so a version number taken by a racing writer is
            # skipped. The target version belongs to this file, so a path that now holds a
            # different file is a conflict, not a file to restore into.
            for attempt in range(_MAX_WRITE_RETRIES):
                if attempt > 0:
                    current = await self._meta.get_file(namespace_id, path)
                    if current is None or current.id != existing.id:
                        raise ConflictError(f"{namespace_id}:{path} no longer holds the file being rolled back")
                    existing = current
                version_id = str(ULID())
                try:
                    async with self._meta.transaction():
                        await self._retouch_blob_or_raise(target.content_hash)
                        search_meta = await self._propagate_search_meta(target, version_id)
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
                        await self._meta.put_version(new_version)
                    break
                except _BlobFenceConflictError as exc:
                    if attempt == _MAX_WRITE_RETRIES - 1:
                        raise ConflictError(
                            f"content hash remained fenced during publication: {target.content_hash}"
                        ) from exc
                    await self._touch_existing_blob(target.content_hash)
                except VersionCollisionError:
                    if attempt == _MAX_WRITE_RETRIES - 1:
                        raise

            await audit_rollback(
                self._meta,
                namespace_id=namespace_id,
                principal_id=principal_id,
                path=path,
                version_id=new_version.id,
                target_version_id=target.id,
                audit_log_enabled=self._config.audit_log_enabled,
            )
            record_op(
                "rollback",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return new_version

    # --- search ---

    async def search(
        self,
        namespace_id: str,
        query: str,
        scope: str,
        search_type: SearchType,
        *,
        principal_id: str,
        find_predicates: FindPredicates | None = None,
        match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
        recursive: bool = True,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Page[SearchResult]:
        """Return one page of search results in ``scope``, silently pruning what the principal cannot read.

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
        - ``GLOB`` / ``FIND``: :class:`~vfs.search.default.DefaultSearchProvider` over
          metadata, with no blob reads.
        - ``REGEX`` / ``FULLTEXT``: the store's ``NativeTextSearch`` capability when present;
          every page first checks that the files it covers are freshly indexed and raises
          :class:`~vfs.errors.ReindexRequiredError` otherwise.
        - Without the capability, ``REGEX`` reads files in path order through the guarded
          reader, at most ``SearchLimits.max_content_reads`` per page, and ``FULLTEXT``
          raises :class:`~vfs.errors.SearchTypeUnsupportedError`.
        """
        _require_canonical(scope)
        page_limit = self._page_limit(limit)
        supported = {SearchType.GLOB, SearchType.FIND, SearchType.REGEX, SearchType.FULLTEXT}
        if search_type not in supported:
            raise ValueError(
                f"No search provider supports {search_type.value!r}. Available: {sorted(t.value for t in supported)}"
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
                f"fulltext search requires the NativeTextSearch capability; "
                f"the active metadata store ({type(self._meta).__name__}) does not "
                f"expose it. Use a SQLite or PostgreSQL store for fulltext support."
            )
        bind: dict[str, Any] = {
            "namespace": namespace_id,
            "principal": principal_id,
            "query": query,
            "scope": scope,
            "search_type": search_type.value,
            "match_mode": match_mode.value,
            "find_predicates": _find_predicates_bind(find_predicates),
            "recursive": recursive,
        }
        if search_type == SearchType.FULLTEXT:
            bind["params_hash"] = await self._serving_params_hash(nts)
        parent_path = None if recursive else scope
        start = (
            _search_start(
                decode_cursor(cursor, "search", bind),
                search_type,
                native=nts is not None,
                scope=scope,
                parent_path=parent_path,
            )
            if cursor is not None
            else None
        )
        t0 = time.monotonic()
        with vfs_span(
            "search",
            {"vfs.namespace": namespace_id, "vfs.path": scope, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            run = _SearchRun(
                namespace_id=namespace_id,
                query=query,
                scope=scope,
                search_type=search_type,
                find_predicates=find_predicates,
                match_mode=match_mode,
                parent_path=parent_path,
                read_rules=await self._meta.get_permissions(principal_id, namespace_id),
                limit=page_limit,
                start=start,
            )
            if nts is not None:
                await self._require_fresh_index(nts, run)
                if search_type == SearchType.REGEX:
                    await self._search_native_regex(nts, run)
                else:
                    await self._search_fulltext(nts, run)
            elif search_type == SearchType.REGEX:
                await self._search_brute_force_regex(run)
            else:
                await self._search_metadata(run)
            record_search_candidates(
                run.examined,
                {"vfs.namespace": namespace_id, "vfs.search_type": search_type.value},
                otel_enabled=self._config.otel_enabled,
            )
            record_op(
                "search",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            items = [result for _key, result in run.collected[:page_limit]]
            next_key = run.stop_key if run.stop_key is not None or not run.full else run.collected[page_limit - 1][0]
            next_cursor = encode_cursor("search", bind, list(next_key)) if next_key is not None else None
            return Page(items=items, next_cursor=next_cursor)

    async def _search_files(self, run: _SearchRun, *, after: str | None, limit: int) -> tuple[list[Any], bool]:
        """Return a path-ordered batch of the run's visible, live search files after ``after``."""
        return await self._meta.list_search_files(
            run.namespace_id,
            run.scope,
            parent_path=run.parent_path,
            read_rules=run.read_rules,
            after=after,
            limit=limit,
        )

    async def _search_file_at(self, run: _SearchRun, path: str) -> tuple[FileMeta, VersionMeta] | None:
        """Return the visible, live search file at exactly ``path``, or ``None``.

        ``path`` is a cursor path, which ``_search_start`` has already confined to the
        run's query.  Scoping the selection to ``path`` itself makes the exact path the
        first row, since a path sorts before every longer path it prefixes.
        """
        rows, _ = await self._meta.list_search_files(
            run.namespace_id,
            path,
            parent_path=posixpath.dirname(path) or "/",
            read_rules=run.read_rules,
            limit=1,
        )
        return rows[0] if rows and rows[0][0].path == path else None

    def _search_request(self, run: _SearchRun, entries: list[SearchMetaEntry], reader: ContentReader) -> SearchRequest:
        return SearchRequest(
            query=run.query,
            scope=run.scope,
            search_type=run.search_type,
            search_metas=entries,
            read_content=reader,
            limits=SearchLimits(),
            find_predicates=run.find_predicates,
            match_mode=run.match_mode,
        )

    async def _search_metadata(self, run: _SearchRun) -> None:
        """Serve GLOB or FIND from path-ordered batches of visible files; key ``(path,)``."""
        after = run.start[0] if run.start else None
        while not run.full:
            rows, has_more = await self._search_files(run, after=after, limit=max(run.limit + 1, DEFAULT_PAGE_SIZE))
            run.examined += len(rows)
            entries = [_search_entry(file, version) for file, version in rows]
            reader = ContentReader(entries=entries, blob=self._blob, max_reads=0)
            response = await self._search.search(self._search_request(run, entries, reader))
            for result in response.results:
                run.add((result.path,), result)
            if not has_more:
                return
            after = rows[-1][0].path

    async def _search_brute_force_regex(self, run: _SearchRun) -> None:
        """Serve REGEX by reading visible files in path order within one read budget per page.

        Key ``(path, line)``.  A cursor inside a file re-reads that file and skips the lines
        already returned.  A page that ends on a file boundary records the position
        ``(path, None)`` of the last file it read completely, so the next page starts after
        it: on a budget stop after at least one result, the last file read; when the
        look-ahead result lies in a later file than the page's last result, the file read
        just before the look-ahead's file.
        """
        try:
            compile_line_regex(run.query)
        except RegexCompileError:
            return
        budget = SearchLimits().max_content_reads
        after: str | None = None
        pending: list[tuple[FileMeta, VersionMeta]] = []
        if run.start is not None:
            start_path, start_line = run.start
            after = start_path
            if start_line is not None:
                resumed = await self._search_file_at(run, start_path)
                pending = [resumed] if resumed is not None else []
        last_read: str | None = None
        while not run.full:
            if pending:
                rows, has_more = pending, True
                pending = []
            else:
                # One row past the remaining budget, so a spent budget ends the page in the loop.
                rows, has_more = await self._search_files(run, after=after, limit=budget + 1)
            for file, version in rows:
                if budget == 0:
                    if not run.collected:
                        raise ReadBudgetExceededError(
                            f"Content read budget ({SearchLimits().max_content_reads}) exhausted before any "
                            f"match in scope {run.scope!r}; narrow the scope or the pattern."
                        )
                    run.stop_key = (last_read, None)
                    return
                entry = _search_entry(file, version)
                reader = ContentReader(entries=[entry], blob=self._blob, max_reads=budget)
                response = await self._search.search(self._search_request(run, [entry], reader))
                budget -= reader.reads_done
                run.examined += 1
                previous_read, last_read = last_read, file.path
                for result in response.results:
                    run.add((result.path, result.line_number), result)
                if run.full:
                    if run.collected[run.limit - 1][0][0] != file.path:
                        # Every file before this one is fully read, so the next page starts here.
                        run.stop_key = (previous_read, None)
                    return
            if not has_more:
                return
            after = rows[-1][0].path

    async def _search_native_regex(self, nts: Any, run: _SearchRun) -> None:
        """Serve REGEX from native candidates verified with RE2; key ``(content_hash, path, line)``.

        Candidates start inclusively at the cursor's content hash, so a cursor inside a
        content group finishes that content before moving on.
        """
        try:
            compiled = compile_line_regex(run.query)
        except RegexCompileError:
            return
        literal = mandatory_literal(run.query)
        start_at = run.start[0] if run.start else None
        finished: str | None = None
        while not run.full:
            candidates = await self._index_query(
                run,
                nts.regex_candidates(
                    run.namespace_id,
                    run.scope,
                    literal,
                    read_rules=run.read_rules,
                    parent_path=run.parent_path,
                    start_at=start_at,
                    batch=_REGEX_CANDIDATE_BATCH,
                ),
            )
            for content_hash, text in candidates:
                if content_hash == finished:
                    continue
                finished = content_hash
                run.examined += 1
                matches = [
                    (number, line.strip())
                    for number, line in enumerate(text.splitlines(), start=1)
                    if compiled.search(line)
                ]
                if not matches:
                    continue

                def line_results(path: str, version: VersionMeta, content_hash=content_hash, matches=matches):
                    return [
                        (
                            (content_hash, path, number),
                            SearchResult(
                                path=path,
                                version_number=version.version_number,
                                line_number=number,
                                match_context=context,
                            ),
                        )
                        for number, context in matches
                    ]

                resume_path = run.start[1] if run.start and run.start[0] == content_hash else None
                await self._emit_occurrences(run, content_hash, line_results, resume_path=resume_path, reopen=True)
                if run.full:
                    return
            if len(candidates) < _REGEX_CANDIDATE_BATCH:
                return
            start_at = candidates[-1][0]

    async def _search_fulltext(self, nts: Any, run: _SearchRun) -> None:
        """Serve FULLTEXT from store-ranked candidates; key ``(score, content_hash, path)``.

        Candidates start inclusively at the cursor's ``(score, content_hash)``, so a cursor
        inside a content group finishes that content's occurrences before moving on.
        """
        start_at = (run.start[0], run.start[1]) if run.start else None
        finished: tuple[float, str] | None = None
        while not run.full:
            candidates = await self._index_query(
                run,
                nts.fulltext_candidates(
                    run.namespace_id,
                    run.scope,
                    run.query,
                    run.match_mode,
                    read_rules=run.read_rules,
                    parent_path=run.parent_path,
                    start_at=start_at,
                    limit=run.limit + 1,
                ),
            )
            run.examined += len(candidates)
            for content_hash, score in candidates:
                if (score, content_hash) == finished:
                    continue
                finished = (score, content_hash)

                def ranked_result(path: str, version: VersionMeta, content_hash=content_hash, score=score):
                    return [
                        (
                            (score, content_hash, path),
                            SearchResult(path=path, version_number=version.version_number, score=score),
                        )
                    ]

                on_cursor = run.start is not None and (run.start[0], run.start[1]) == (score, content_hash)
                await self._emit_occurrences(
                    run, content_hash, ranked_result, resume_path=run.start[2] if on_cursor else None
                )
                if run.full:
                    return
            if len(candidates) < run.limit + 1:
                return
            start_at = (candidates[-1][1], candidates[-1][0])

    async def _index_query(self, run: _SearchRun, query: Awaitable[Any]) -> Any:
        """Await a native candidate query, reporting an infrastructure failure as an index outage."""
        try:
            return await query
        except (ReindexRequiredError, ValueError):
            raise
        except Exception as exc:
            raise IndexUnavailableError(
                f"The native search index is unavailable. "
                f"Run vfs.reindex({run.namespace_id!r}) after resolving the store issue. "
                f"Cause: {exc}"
            ) from exc

    async def _emit_occurrences(
        self,
        run: _SearchRun,
        content_hash: str,
        results_for: Callable[[str, VersionMeta], list[tuple[tuple[Any, ...], SearchResult]]],
        *,
        resume_path: str | None = None,
        reopen: bool = False,
    ) -> None:
        """Add the results of the visible occurrences of ``content_hash`` in path order.

        ``results_for(path, version)`` returns the ``(key, result)`` pairs of one occurrence.
        When the cursor points into this content at ``resume_path``, the walk continues
        after that path, so earlier occurrences are not read again.  With ``reopen`` (an
        occurrence yields several results, and the cursor may sit inside them),
        ``resume_path`` is first fetched on its own for its results after the cursor.
        """
        after: tuple[str, str] | None = None
        if resume_path is not None:
            after = (content_hash, resume_path)
        if resume_path is not None and reopen:
            resumed = await self._search_file_at(run, resume_path)
            if (
                resumed is not None
                and resumed[1].content_hash == content_hash
                and not run.decided_non_match(resumed[1])
            ):
                for key, result in results_for(resume_path, resumed[1]):
                    run.add(key, result)
        while not run.full:
            rows, has_more = await self._meta.visible_occurrences(
                run.namespace_id,
                run.scope,
                [content_hash],
                parent_path=run.parent_path,
                read_rules=run.read_rules,
                after=after,
                limit=run.limit + 1,
            )
            for file, version in rows:
                if run.decided_non_match(version):
                    continue
                for key, result in results_for(file.path, version):
                    run.add(key, result)
                if run.full:
                    return
            if not has_more:
                return
            after = (content_hash, rows[-1][0].path)

    async def _require_fresh_index(self, nts: Any, run: _SearchRun) -> None:
        """Fail loud when a file this page covers lacks an identity-current index artifact.

        A fresh native index is authoritative; a stale one is repaired by ``vfs.reindex()``
        over the search scope, never verified or approximated at query time.  The check is
        one aggregate query over the visible scope (only its direct files when the search
        is not recursive) and runs on every page, so a straggler that appears between
        pages fails the next one.
        """
        run.provider_key = nts.provider_key
        run.accepted_params_hashes = await nts.accepted_params_hashes()
        straggler_count = await self._meta.count_search_stragglers(
            run.namespace_id,
            run.scope,
            run.read_rules,
            nts.provider_key,
            run.accepted_params_hashes,
            parent_path=run.parent_path,
        )
        if straggler_count:
            raise ReindexRequiredError(
                f"{straggler_count} file(s) in scope {run.scope!r} lack a fresh index "
                f"artifact. Run vfs.reindex({run.namespace_id!r}, scope={run.scope!r}) to "
                f"rebuild the index for that subtree."
            )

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
        self, namespace_id: str, path_prefix: str, *, principal_id: str, recursive: bool = False
    ) -> AsyncIterator[FileMeta]:
        """Yield every file :meth:`list` pages through, in the same order, one page at a time.

        A page is fetched only when the consumer asks for an item beyond the pages already
        fetched, so stopping early costs no further requests.  There is no total cap.
        """
        return self._iter_pages(
            lambda cursor: self.list(
                namespace_id, path_prefix, principal_id=principal_id, recursive=recursive, cursor=cursor
            )
        )

    def iter_children(
        self, namespace_id: str, path_prefix: str, *, principal_id: str
    ) -> AsyncIterator[FileMeta | DirectoryEntry]:
        """Yield every entry :meth:`list_children` pages through; fetching follows :meth:`iter_list`."""
        return self._iter_pages(
            lambda cursor: self.list_children(namespace_id, path_prefix, principal_id=principal_id, cursor=cursor)
        )

    def iter_search(
        self,
        namespace_id: str,
        query: str,
        scope: str,
        search_type: SearchType,
        *,
        principal_id: str,
        find_predicates: FindPredicates | None = None,
        match_mode: FullTextMatchMode = FullTextMatchMode.ALL,
        recursive: bool = True,
    ) -> AsyncIterator[SearchResult]:
        """Yield every result :meth:`search` pages through; fetching follows :meth:`iter_list`."""
        return self._iter_pages(
            lambda cursor: self.search(
                namespace_id,
                query,
                scope,
                search_type,
                principal_id=principal_id,
                find_predicates=find_predicates,
                match_mode=match_mode,
                recursive=recursive,
                cursor=cursor,
            )
        )

    def iter_versions(self, namespace_id: str, path: str, *, principal_id: str) -> AsyncIterator[VersionMeta]:
        """Yield every version :meth:`versions` pages through, newest first; fetching follows :meth:`iter_list`."""
        return self._iter_pages(
            lambda cursor: self.versions(namespace_id, path, principal_id=principal_id, cursor=cursor)
        )

    # --- execute ---

    async def execute(
        self,
        code: str,
        namespace_id: str,
        principal_id: str,
        provider_name: str,
        *,
        timeout: float | None = None,
        resource_limits=None,
        cwd: str = "/",
    ):
        """Execute ``code`` in a sandboxed provider, returning an ``ExecutionResult``.

        Two-tier error contract
        -----------------------
        **Tier 1** — raises before any session, FsOperations, or provider is constructed:

        - ``ValueError`` for malformed arguments (non-canonical ``cwd``) or unknown
          provider name.
        - ``ImportError`` (actionable "install ai-vfs[extra]") when the provider's
          optional dependency is absent.
        - ``PermissionDeniedError`` when the principal lacks ``execute`` permission on
          ``cwd`` — consistent with every other VFS operation.

        **Tier 2** — all exceptions arising *after* dispatch begins are translated to
        ``ExecutionResult(success=False, ...)``; no raw traceback, host path, or
        adapter-internal detail appears in ``error_message``.
        """
        # --- Tier 1: validate args and check permission (raises, never returns ExecutionResult) ---
        _require_canonical(cwd)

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
        await self._check_perm(principal_id, namespace_id, cwd, "execute")

        # Resolve provider after permission check (raises ValueError / ImportError — Tier 1).
        provider = registry.resolve_execution_provider(provider_name, self._config)

        # --- Construct session, FsOperations, and the FS-port the provider mounts ---
        session = Session(self, namespace_id, principal_id)
        # session.cd enforces read permission on cwd; permission denied here is a
        # caller-side error, so let it propagate (Tier 1 boundary).
        await session.cd(cwd)
        # One budget shared by the injected verbs and the native-mount FS-port, so
        # native file I/O (the primary sandbox surface) is counted and size-capped
        # just like the injected verbs — not left ungoverned.
        counter = OperationCounter(effective_limits.max_operations)
        diagnostics = RunDiagnostics()
        fs_ops = fs_operations_for(session, effective_limits, counter, diagnostics)
        fs_port = SessionFsPort(session, effective_limits, counter, diagnostics)

        # --- Tier 2: dispatch inside the execute span; translate all execution-time
        # exceptions to a structured result, then audit + record the invocation once
        # (success or failure).  The span parents the inner file-operation spans, so
        # the invocation and its inner operations form one trace.
        t0 = time.monotonic()
        with vfs_span(
            "execute",
            {"vfs.namespace": namespace_id, "vfs.path": cwd, "vfs.principal_id": principal_id},
            otel_enabled=self._config.otel_enabled,
        ):
            try:
                result = await asyncio.wait_for(
                    provider.execute(code, fs_ops, fs_port, effective_limits),
                    timeout=effective_timeout,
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
            except Exception:  # noqa: BLE001
                _log.exception("Unexpected error during vfs.execute for principal %s", principal_id)
                result = ExecutionResult(success=False, error_type="internal_error", error_message="Execution error")
            result = _apply_run_diagnostics(result, diagnostics, provider)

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
            record_op(
                "execute",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
            return result

    # --- GC / reindex ---

    async def run_gc(self, namespace_id: str | None = None):
        """Run garbage collection and return a GCResult."""
        gc = GarbageCollector(self._meta, self._blob, self._config)
        attrs = {"vfs.namespace": namespace_id} if namespace_id is not None else {}
        t0 = time.monotonic()
        with vfs_span("gc", attrs, otel_enabled=self._config.otel_enabled, child_spans=False):
            result = await gc.run(namespace_id)
            record_op("gc", (time.monotonic() - t0) * 1000, attrs, otel_enabled=self._config.otel_enabled)
        return result

    async def reindex(self, namespace_id: str, provider_name: str = "default", scope: str = "/") -> int:
        """Backfill search metadata for files in scope; returns the count of versions updated.

        With the store's ``NativeTextSearch`` capability, each file's text artifact and
        ``search_meta`` update commit together, and binary (non-UTF-8) files receive an
        ``unsupported`` artifact.  Without it, the search provider indexes each file; the
        default provider indexes nothing, so the count is then 0.
        """
        _require_canonical(scope)
        t0 = time.monotonic()
        with vfs_span(
            "reindex",
            {"vfs.namespace": namespace_id, "vfs.path": scope},
            otel_enabled=self._config.otel_enabled,
            child_spans=False,
        ):
            count = await self._reindex(namespace_id, provider_name, scope)
            record_op(
                "reindex",
                (time.monotonic() - t0) * 1000,
                {"vfs.namespace": namespace_id},
                otel_enabled=self._config.otel_enabled,
            )
        return count

    async def _reindex(self, namespace_id: str, provider_name: str, scope: str) -> int:
        nts = self._meta.native_text_search()
        serving_params_hash = await self._serving_params_hash(nts) if nts is not None else None
        # Reindex converges on the serving profile: an artifact under an accepted previous
        # profile still serves searches, but reindex rewrites it so the old profile can retire.
        serving_only = {serving_params_hash}
        # A saved position is only valid for the profile it was indexing toward: after the
        # serving profile changes, files before it may be stale again.
        cursor_key = f"{namespace_id}:{scope}:{provider_name}:{serving_params_hash}"
        cursor = await self._meta.get_reindex_cursor(cursor_key)
        count = 0
        while True:
            files = await self._meta.list_files_for_reindex(
                namespace_id,
                scope,
                after=cursor,
                limit=DEFAULT_PAGE_SIZE,
            )
            if not files:
                await self._meta.clear_reindex_cursor(cursor_key)
                return count
            for file in files:
                ver = await self._meta.get_version(file.id)
                if ver is None or ver.is_tombstone:
                    continue
                if nts is not None:
                    artifact_dict = ver.search_meta.get(nts.provider_key)
                    if artifact_dict is not None:
                        try:
                            existing_artifact = SearchArtifact.from_dict(artifact_dict)
                        except (TypeError, ValueError):
                            pass
                        else:
                            if existing_artifact.is_usable(
                                current_content_hash=ver.content_hash,
                                accepted_params_hashes=serving_only,
                            ):
                                continue
                content = await self._blob.get(ver.content_hash)
                if nts is not None:
                    try:
                        text = content.decode("utf-8")
                        async with self._meta.transaction():
                            artifact = await nts.index_text(ver.id, ver.content_hash, serving_params_hash, text)
                            await self._meta.update_search_artifact(ver.id, nts.provider_key, artifact)
                    except UnicodeDecodeError:
                        _log.warning(
                            "Content is not valid UTF-8; indexed as unsupported: namespace=%s path=%s content_hash=%s",
                            namespace_id,
                            file.path,
                            ver.content_hash,
                        )
                        unsupported = _decode_error_artifact(nts.provider_key, serving_params_hash, ver.content_hash)
                        await self._meta.update_search_artifact(ver.id, nts.provider_key, unsupported)
                    count += 1
                else:
                    artifact = await self._search.index(file.path, content, file)
                    if artifact is not None:
                        await self._meta.update_search_artifact(ver.id, artifact.provider_key, artifact)
                        count += 1
            cursor = files[-1].id
            await self._meta.set_reindex_cursor(cursor_key, cursor)
            if len(files) < DEFAULT_PAGE_SIZE:
                await self._meta.clear_reindex_cursor(cursor_key)
                return count

    async def index_profile_migrate(self, provider_key: str, new_params_hash: str) -> None:
        """Begin a dual-profile migration with ``new_params_hash`` serving new writes."""
        _, serving, accepted = await self._require_index_profile(provider_key)
        # The accepted set holds only previously serving profiles still honored; readers add
        # the serving profile themselves, so an empty set means no migration is in progress.
        await self._meta.set_index_profile(provider_key, new_params_hash, (accepted | {serving}) - {new_params_hash})

    async def index_profile_retire(self, provider_key: str, params_hash: str) -> None:
        """Retire a non-serving profile and sweep its derived text artifacts."""
        nts, serving, accepted = await self._require_index_profile(provider_key)
        if params_hash == serving:
            raise ValueError("cannot retire the serving index profile")
        await self._meta.set_index_profile(provider_key, serving, accepted - {params_hash})
        await nts.delete_text_artifacts([], [params_hash])

    # --- Namespace / permission helpers ---

    async def grant(
        self,
        granter_id: str,
        target_principal_id: str,
        namespace_id: str,
        path_prefix: str,
        operations: set[str],
    ) -> None:
        """Grant `target_principal_id` the given operations on `path_prefix`.

        The `granter_id` principal MUST hold the `admin` operation on
        `path_prefix` (or a less-specific prefix that covers it) within the
        namespace; otherwise `PermissionDeniedError` is raised and no permission
        row is written.
        """
        _require_canonical(path_prefix)
        if not await self._meta.check_permission(granter_id, namespace_id, path_prefix, "admin"):
            raise PermissionDeniedError(
                f"principal {granter_id!r} lacks admin on {path_prefix!r} in namespace {namespace_id!r}"
            )
        perm = Permission(
            id=str(ULID()),
            principal_id=target_principal_id,
            namespace_id=namespace_id,
            path_prefix=path_prefix,
            operations=operations,
            created_at=datetime.now(timezone.utc),
        )
        await self._meta.set_permission(perm)
        await audit_permission_change(
            self._meta,
            namespace_id=namespace_id,
            principal_id=granter_id,
            target_principal_id=target_principal_id,
            path_prefix=path_prefix,
            operations=operations,
            audit_log_enabled=self._config.audit_log_enabled,
        )

    async def bootstrap_admin(self, principal_id: str, namespace_id: str) -> None:
        """One-time grant of `admin` on `/` to the first admin in an empty namespace.

        Rejected with `PermissionDeniedError` if any principal already holds
        admin in this namespace — the bootstrap door closes as soon as the
        first admin exists. Subsequent grants must go through the gated
        `grant()` path.
        """
        if await self._meta.has_any_admin(namespace_id):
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
        await self._meta.set_permission(perm)
        event = AuditEvent(
            event_id=str(ULID()),
            timestamp=datetime.now(timezone.utc),
            namespace_id=namespace_id,
            principal_id=principal_id,
            operation="bootstrap_admin",
            detail={"path_prefix": "/", "operations": ["admin"]},
        )
        await audit(self._meta, event, audit_log_enabled=self._config.audit_log_enabled)

    async def create_namespace(self, display_name: str, created_by: str) -> Namespace:
        """Create and register a namespace, returning the Namespace record."""
        ns = Namespace(
            id=str(ULID()),
            display_name=display_name,
            created_at=datetime.now(timezone.utc),
            created_by=created_by,
        )
        # set_name() is the uniqueness gate: a duplicate display_name raises ConflictError
        # and writes nothing, so claiming the name BEFORE persisting the namespace prevents
        # an orphan entity even on a no-op transaction() (every MongoDB deployment). On a
        # transactional store the whole block still rolls back atomically.
        async with self._meta.transaction():
            await self._meta.set_name("namespace", ns.id, display_name)
            await self._meta.put_namespace(ns)
            await audit_namespace_creation(
                self._meta,
                namespace_id=ns.id,
                principal_id=created_by,
                display_name=display_name,
                audit_log_enabled=self._config.audit_log_enabled,
            )
        return ns

    async def create_principal(self, display_name: str, principal_type: str = "agent") -> Principal:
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
            await self._meta.set_name("principal", p.id, display_name)
            await self._meta.put_principal(p)
        return p

    async def resolve_name(self, entity_type: str, display_name: str) -> str | None:
        """Return the entity ID for a display name, or None."""
        return await self._meta.resolve_name(entity_type, display_name)
