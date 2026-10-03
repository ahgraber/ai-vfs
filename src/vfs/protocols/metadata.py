"""MetadataStore protocol definition."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, AsyncIterator, Protocol, runtime_checkable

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

if TYPE_CHECKING:
    from vfs.protocols.search import NativeTextSearch


@runtime_checkable
class MetadataStore(Protocol):
    """Metadata storage for files, versions, permissions, audit, and names."""

    async def initialize(self) -> None:
        """Set up storage backend (create tables, indices, etc.)."""
        ...

    # --- File operations ---

    async def put_file(self, file_meta: FileMeta) -> None:
        """Insert or update the record of file ``file_meta.id``.

        Raises ``DestinationExistsError`` when another file owns
        ``(file_meta.namespace_id, file_meta.path)``.
        """
        ...

    async def get_file(self, namespace_id: str, path: str) -> FileMeta | None:
        """Return the file record for the given namespace and path, or None."""
        ...

    async def get_file_by_id(self, file_id: str) -> FileMeta | None:
        """Return the file record for a stable identity, including tombstones, or None."""
        ...

    async def lock_files_for_update(self, file_ids: list[str]) -> list[FileMeta]:
        """Lock and return file rows in stable identity order when supported."""
        ...

    async def rename_file(self, file_id: str, src_path: str, dst_path: str) -> None:
        """Rename a file while its path still equals src_path."""
        ...

    async def rename_prefix(self, namespace_id: str, src_prefix: str, dst_prefix: str) -> list[tuple[str, str, str]]:
        """Rename live files below a prefix and return their identity/path changes."""
        ...

    async def displace_to_trash(self, file_id: str) -> FileMeta:
        """Move a path owner to its identity-scoped trash path."""
        ...

    async def restore_from_trash(self, file_id: str, src_path: str, dst_path: str) -> None:
        """Restore a displaced file and clear its former path.

        Compare-and-swap on ``src_path``, the trash path the caller observed: raises
        ``ConflictError`` when the file no longer holds it.
        """
        ...

    async def delete_file(self, namespace_id: str, path: str) -> None:
        """Remove the file record for the given namespace and path."""
        ...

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
        """Return up to ``limit`` live files after path ``after`` in byte order, and whether more follow.

        Every collection query shares this shape: ``after`` is the key of the last item of
        the previous page (``None`` for the first page), the result reports whether more
        entries follow, and ``read_rules``, when given, prune invisible entries inside the
        query so ``limit`` counts visible entries.
        """
        ...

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
        """Return the immediate children of ``path_prefix``: direct files and child directories.

        Entries are ordered by name in byte order, a file before a directory of the same
        name; the key is ``(name, is_dir)``.  Each child directory appears once.
        """
        ...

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
        """Return live files in ``scope`` with their non-tombstone current versions, in path order.

        ``parent_path`` restricts the selection to direct children of that directory
        (``/src/`` and ``/src`` are equivalent).  Trash entries are included only when
        ``scope`` is in the trash.
        """
        ...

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
        """Return the live files in ``scope`` whose current version has one of ``content_hashes``.

        Ordered by ``(content_hash, path)``; the key is that pair.  Scope, ``parent_path``,
        and trash rules match :meth:`list_search_files`.
        """
        ...

    # --- Version operations ---

    async def put_version(self, version: VersionMeta, *, expected_version: int | None = None) -> None:
        """Store a new version and make it the file's current version.

        With ``expected_version`` set, the current version advances only while the file's
        current version number equals it; otherwise ``ConflictError`` is raised.  A version
        number the file already has raises ``VersionCollisionError``, and a file that does not
        exist raises ``ConflictError``.  Either failure stores nothing.
        """
        ...

    async def get_version(self, file_id: str, version_number: int | None = None) -> VersionMeta | None:
        """Return a version for a stable file identity, or its current (newest) version by default."""
        ...

    async def list_versions(
        self,
        file_id: str,
        *,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], bool]:
        """Return versions of a stable file identity newest-first, and whether more follow.

        ``after`` is the version number of the last item of the previous page.
        """
        ...

    async def get_current_versions(self, namespace_id: str, file_ids: list[str]) -> dict[str, VersionMeta]:
        """Return the current version of each file in ``namespace_id`` among ``file_ids``, keyed by file id.

        Ids of no file in the namespace are absent from the result.
        """
        ...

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
        ...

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
        """Count visible live files in ``scope`` whose current artifact is not fresh.

        ``parent_path`` restricts the count to direct children of that directory, matching
        :meth:`list_search_files`.

        A file counts when its current version lacks an identity-current artifact under an
        accepted profile.  The scope and visibility match search enumeration: tombstones are excluded, trash
        entries only when ``scope`` is outside ``/.trash/``, and a trash entry is visible per
        its former path.  The count is set-based, with no per-file bind parameters.
        """
        ...

    # --- Permissions ---

    async def check_permission(self, principal_id: str, namespace_id: str, path: str, operation: str) -> bool:
        """Return True if the principal is allowed to perform operation on path."""
        ...

    async def get_permissions(self, principal_id: str, namespace_id: str) -> list[Permission]:
        """Return all permission rules for one principal and namespace."""
        ...

    async def set_permission(self, permission: Permission) -> None:
        """Insert or replace a permission record."""
        ...

    async def has_any_admin(self, namespace_id: str) -> bool:
        """Return True if any principal holds an `admin` operation grant in the namespace."""
        ...

    # --- Audit ---

    async def append_audit_event(self, event: AuditEvent) -> None:
        """Append an immutable audit event record."""
        ...

    # --- Search metadata ---

    async def update_search_meta(self, version_id: str, search_meta: dict) -> None:
        """Replace the whole ``search_meta`` manifest of a version record."""
        ...

    async def update_search_artifact(self, version_id: str, provider_key: str, artifact: SearchArtifact) -> None:
        """Set a single provider artifact in the ``search_meta`` manifest.

        Merges ``{provider_key: artifact.to_dict()}`` into the existing manifest
        for ``version_id``, preserving any other provider keys already present.
        A no-op if ``version_id`` does not exist.
        """
        ...

    def native_text_search(self) -> NativeTextSearch | None:
        """Return the :class:`~vfs.protocols.search.NativeTextSearch` capability, or ``None``.

        Stores that implement native text indexing (SQLite FTS5, PostgreSQL ``tsvector`` +
        ``pg_trgm``) return the capability object; stores without it return ``None``
        (MongoDB, and SQLite when FTS5 trigram support is unavailable).

        Returning ``None`` means regex search falls back to the ``DefaultSearchProvider``
        brute-force path, which reads content within a budget and raises
        ``ReadBudgetExceededError`` only when the budget runs out before any match, and
        fulltext search is rejected with :class:`~vfs.errors.SearchTypeUnsupportedError`.
        """
        ...

    # --- Name resolution ---

    async def set_name(self, entity_type: str, entity_id: str, display_name: str) -> None:
        """Register or update a display name for an entity.

        Raises ``ConflictError`` when another entity of the same type holds the name.
        """
        ...

    async def resolve_name(self, entity_type: str, display_name: str) -> str | None:
        """Return the entity ID for a display name, or None if not found."""
        ...

    # --- GC ---

    async def list_reclaimable_versions(
        self,
        policy: RetentionPolicy,
        namespace_id: str | None = None,
        *,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], str | None]:
        """Return one page of at most ``limit`` reclaimable versions and the next cursor.

        ``next_cursor`` is ``None`` on the last page.

        Files are visited in ``(namespace_id, id)`` order and each file's excess versions
        newest-first, so a page may stop inside one file's history; the opaque cursor resumes
        there. A call visits at most ``limit`` files, so its work is bounded whatever any
        history's length.
        """
        ...

    async def list_files_for_gc(
        self,
        namespace_id: str | None,
        *,
        after: str | None,
        limit: int,
    ) -> tuple[list[FileMeta], str | None]:
        """Return files, live or deleted, in stable identity order for resumable GC."""
        ...

    def iter_versions_for_gc(
        self,
        namespace_id: str,
        file_id: str,
        *,
        after: tuple[datetime, int] | None = None,
    ) -> AsyncIterator[VersionMeta]:
        """Yield a file's non-tombstone versions ordered by (created_at, version_number), after ``after``."""
        ...

    async def delete_versions(self, version_ids: list[str]) -> None:
        """Permanently remove the given version records."""
        ...

    async def has_version_references(self, content_hash: str) -> bool:
        """Return True if any version record references the given content hash."""
        ...

    async def touch_blob(self, content_hash: str) -> bool:
        """Register or refresh a blob unless a live reclaim fence owns it."""
        ...

    async def retouch_blob_in_txn(self, content_hash: str) -> bool:
        """Refresh a registered blob within the caller's transaction."""
        ...

    async def list_reclaimable_blobs(
        self,
        grace: timedelta,
        *,
        after: str | None,
        limit: int,
    ) -> list[str]:
        """Return reclaimable content hashes in stable keyset order."""
        ...

    async def claim_blob_for_reclaim(
        self,
        content_hash: str,
        owner: str,
        ttl: timedelta,
        *,
        grace: timedelta,
    ) -> bool:
        """Claim an old unreferenced blob for reclamation."""
        ...

    async def verify_and_renew_reclaim(self, content_hash: str, owner: str, ttl: timedelta) -> bool:
        """Verify and renew a live reclaim fence."""
        ...

    async def clear_reclaim(self, content_hash: str, owner: str) -> None:
        """Clear an owned reclaim fence."""
        ...

    async def delete_blob_row_if_owner(self, content_hash: str, owner: str) -> bool:
        """Delete a blob registry row only while its reclaim fence is owned."""
        ...

    async def list_registered_blob_hashes(self) -> list[str]:
        """Return every blob-registry hash for consistency repair."""
        ...

    async def acquire_gc_lease(self, name: str, owner: str, ttl: timedelta) -> bool:
        """Acquire an absent, expired, or already-owned GC lease."""
        ...

    async def renew_gc_lease(self, name: str, owner: str, ttl: timedelta) -> bool:
        """Renew an owned, live GC lease."""
        ...

    async def release_gc_lease(self, name: str, owner: str) -> None:
        """Release an owned GC lease."""
        ...

    async def get_gc_cursor(self, name: str) -> str | None:
        """Return a persisted GC cursor."""
        ...

    async def set_gc_cursor(self, name: str, cursor: str | None) -> None:
        """Persist a GC cursor."""
        ...

    async def get_reindex_cursor(self, key: str) -> str | None:
        """Return a persisted reindex cursor."""
        ...

    async def set_reindex_cursor(self, key: str, cursor: str | None) -> None:
        """Persist a reindex cursor."""
        ...

    async def clear_reindex_cursor(self, key: str) -> None:
        """Remove a completed reindex cursor."""
        ...

    async def get_index_profile(self, provider_key: str) -> tuple[str, set[str]] | None:
        """Return serving and accepted parameter hashes for a provider."""
        ...

    async def set_index_profile(self, provider_key: str, serving: str, accepted: set[str]) -> None:
        """Persist serving and accepted parameter hashes for a provider."""
        ...

    # --- Entity persistence ---

    async def put_namespace(self, namespace: Namespace) -> None:
        """Persist a namespace record."""
        ...

    async def put_principal(self, principal: Principal) -> None:
        """Persist a principal record."""
        ...

    # --- Transactions ---

    def transaction(self) -> AsyncIterator[None]:
        """Return an async context manager that wraps operations in a transaction."""
        ...
