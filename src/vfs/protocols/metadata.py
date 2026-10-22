"""Metadata store: the protocol a database adapter implements to hold the VFS's records.

A metadata store holds every record the VFS keeps apart from file content: files (a path in a
namespace, and a pointer to the current version), versions, permission grants, audit events,
display names, search metadata, and the bookkeeping that garbage collection and reindexing
need.  File content lives in a blob store.

The VFS calls the store, and a store author implements :class:`MetadataStore`.  The protocol is structural: a class
needs no base class, only the methods.  The package ships SQL stores (SQLite and PostgreSQL) and a MongoDB store.

Start with :class:`MetadataStore`, which states the contract that applies to every method.

Notes:
    A store that cannot roll back a transaction still satisfies the protocol.  The VFS
    orders its writes so that a partial failure on such a store destroys nothing.

See Also:
    BlobStore: the protocol for file content.
    NativeTextSearch: the optional text-search capability a metadata store can offer.
    stores: the shipped implementations.
"""

from __future__ import annotations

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
    """Storage for the VFS's records: files, versions, permissions, audit events, and names.

    Implementing the protocol means implementing every method.  Every method takes every
    parameter by keyword, with the names shown, and the VFS never passes one by position.
    All methods are ``async`` except :meth:`native_text_search`, :meth:`iter_versions_for_gc`,
    and :meth:`transaction`.

    A file has a stable ``id`` and, at any time, one ``(namespace_id, path)``.  A path belongs
    to at most one file in a namespace.  Paths are absolute and canonical, and a directory path
    ends in ``/``.  Every ordering by path is in byte order, not locale order.  A file whose
    path starts with ``/.trash/`` is in the trash, where the VFS keeps files displaced by a move.

    The errors the VFS handles are in ``vfs.errors``.  A write that loses a compare-and-swap
    raises ``ConflictError``, and a write onto a path another file owns raises
    ``DestinationExistsError``.  A store that can tell a serialization failure or a deadlock
    from other failures raises ``RetryableTransactionError`` in place of the driver's error.

    The VFS wraps each multi-step write in :meth:`transaction`.  A store with transactions rolls
    a failed write back as a unit.  A store without them yields from :meth:`transaction` and
    makes no write atomic as a group.  The compare-and-swap of each conditional write
    (:meth:`put_version` with ``expected_version``, :meth:`rename_file`,
    :meth:`restore_from_trash`) is atomic on its own in both kinds of store.
    """

    async def initialize(self) -> None:
        """Prepare the store for use: open its connections and create the tables or indexes it needs.

        The VFS calls this once, before any other method.
        """
        ...

    async def close(self) -> None:
        """Release the connections and other resources the store holds.

        Safe to call on a store that was never initialized.
        """
        ...

    # --- File operations ---

    async def put_file(self, *, file: FileMeta) -> None:
        """Insert the record of file ``file.id``, or update it when the id exists.

        An update replaces the current-version pointer (``current_version_id`` and ``current_version_number``),
        ``updated_at``, ``is_deleted``, and ``former_path``.  It keeps the stored ``created_at``.  The call never
        changes the path of an existing file; :meth:`rename_file` does.  The call stores no version;
        :meth:`put_version` does.  Of two calls that create one path at the same time, one succeeds and the
        other raises ``DestinationExistsError``.  A refused call changes nothing.

        Raises:
            DestinationExistsError: another file owns ``(file.namespace_id, file.path)``.
            ConflictError: file ``file.id`` exists at a path other than ``file.path``, also when
                another file owns ``file.path``.
        """
        ...

    async def get_file(self, *, namespace_id: str, path: str) -> FileMeta | None:
        """Return the file record at ``path`` in ``namespace_id``, or ``None`` when no file has that path.

        A tombstoned file (``is_deleted`` true) is returned like any other.
        """
        ...

    async def get_file_by_id(self, *, file_id: str) -> FileMeta | None:
        """Return the file record with identity ``file_id``, or ``None`` when no file has it.

        A tombstoned file is returned, and so is a file in the trash.
        """
        ...

    async def lock_files_for_update(self, *, file_ids: list[str]) -> list[FileMeta]:
        """Return the records of the files in ``file_ids``, ordered by file id, and lock them where the store can.

        A store with row locks holds them until the enclosing :meth:`transaction` ends, so that
        a concurrent move cannot interleave.  A store without row locks returns the records
        and locks nothing.  Each record is the file's state once the lock is held, newer than
        any read the caller made before the call, so a caller decides from these records.  An
        id that no file has is absent from the result, and an empty ``file_ids`` gives an
        empty list.
        """
        ...

    async def rename_file(self, *, file_id: str, src: str, dst: str) -> None:
        """Change the path of file ``file_id`` from ``src`` to ``dst``, only while the file is live and still at ``src``.

        The call changes the path and nothing else.  A deleted file is moved only by
        ``displace_to_trash`` and ``restore_from_trash``.

        Raises:
            ConflictError: the file is not at ``src``, the file is deleted, or no file has the id.
            DestinationExistsError: another file owns ``dst``.
        """
        ...

    async def rename_dir(self, *, namespace_id: str, src: str, dst: str) -> list[tuple[str, str, str]]:
        """Move every live file below the directory ``src`` to the same place below the directory ``dst``.

        ``src`` and ``dst`` both end in ``/``.  A file at ``src + rest`` moves to ``dst + rest``.
        Tombstoned files stay where they are.  The result holds one ``(file_id, old_path,
        new_path)`` per moved file, in no required order, and is empty when no live file lies
        below ``src``.

        The call checks every destination before it moves a file, so a refused call moves
        nothing.  A destination that is the old path of another file the call moves is free: when
        ``dst`` is an ancestor of ``src``, ``/a/b/b/c`` moving to ``/a/b/c`` while ``/a/b/c`` moves
        to ``/a/c`` succeeds.

        Raises:
            DestinationExistsError: a destination path is owned by a file that is not itself moving.
            ConflictError: a file moved from under the call (see :meth:`rename_file`).

        Notes:
            A store without transactions moves the files one at a time, and a failure partway
            leaves the files already moved in place.
        """
        ...

    async def displace_to_trash(self, *, file_id: str, src: str, is_deleted: bool) -> FileMeta:
        """Move file ``file_id`` from ``src`` to its own path in the trash, and return the updated record.

        The move applies only while the file is at ``src`` and its ``is_deleted`` equals the
        value given, the state the caller observed; the check and the move are one atomic step.
        The new path is ``/.trash/<file_id>/<basename>``, which no other file can own.  The
        record's ``former_path`` is set to ``src``; its other fields stay.  The VFS calls this to
        free a path before it moves another file onto it.

        Raises:
            ConflictError: no file has the id, or the file is no longer at ``src`` in that state;
                nothing changes.
        """
        ...

    async def restore_from_trash(self, *, file_id: str, src: str, dst: str) -> None:
        """Move file ``file_id`` out of the trash, from ``src`` to ``dst``, and clear its ``former_path``.

        ``src`` is the trash path the caller observed.  The move happens only while the file
        is still at ``src``.

        Raises:
            ConflictError: the file is not at ``src``, or no file has the id.
            DestinationExistsError: another file owns ``dst``.
        """
        ...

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
        """Return one page of the live files in ``directory`` in path order, and whether more follow.

        ``directory`` ends in ``/``.  With ``recursive`` false, the files are the direct
        children of ``directory``; with it true, every file below it.  A tombstoned file is
        never listed.  Files in the trash are listed only when ``include_trash`` is true or
        ``directory`` is itself in the trash.

        The listing methods share one paging shape.  A page holds at most ``limit`` items.
        ``after`` is the key of the last item of the previous page, here a path, and the page
        starts after it; ``None`` gives the first page.  The second value of the result is
        true when items remain beyond the page.  ``read_rules``, when given, lists the
        grants to check.  The store leaves out every entry that the rules do not let the
        principal read.  It does this before it applies ``limit``, so a page holds up to
        ``limit`` readable entries.  ``None`` applies no filter.
        """
        ...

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
        """Return one page of the immediate children of ``directory``: its files and its child directories.

        A file child is its :class:`FileMeta`.  A child directory is a :class:`DirectoryEntry`
        whose path ends in ``/``, and it exists only while a live, readable file lies below it.
        Each child directory appears once, however many files it holds.

        Entries are in byte order of name, a file before a directory of the same name.  The
        key that ``after`` carries is ``(name, is_dir)`` of the last entry of the previous
        page, with ``is_dir`` false for a file.  ``include_trash``, ``read_rules``, and the
        page result follow :meth:`list_dir`.
        """
        ...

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
        """Return one page of ``(file, current version)`` pairs for the files that a search reads, in path order.

        ``scope`` is a directory that ends in ``/``; every file below it is a candidate.  A
        file is returned when it is live and its current version is not a tombstone.
        ``parent_dir``, when given, keeps only the direct children of that directory (``/src/``
        and ``/src`` are equivalent).  Files in the trash are returned only when ``scope`` is
        in the trash.  ``after`` (a path), ``limit``, ``read_rules``, and the page result
        follow :meth:`list_dir`.
        """
        ...

    # --- Version operations ---

    async def put_version(
        self, *, version: VersionMeta, expected_version: int | None = None, expected_path: str | None = None
    ) -> None:
        """Store ``version`` and make it the current version of file ``version.file_id``.

        The file must already exist (see :meth:`put_file`).  The call sets the file's
        current-version pointer to the new version, its ``updated_at`` to
        ``version.created_at``, and its ``is_deleted`` to ``version.is_tombstone``.  With
        ``expected_version`` set, the call does this only while the file's current version
        number equals it.  With ``None``, it does this unconditionally.  With ``expected_path``
        set, the call also does this only while the file is at that path, the path the caller
        resolved to find the file.

        Raises:
            ConflictError: the file does not exist, or ``expected_version`` differs from the
                file's current version number.
            VersionCollisionError: the file already has a version with ``version.version_number``,
                or it is no longer at ``expected_path``.

        Notes:
            The checks of ``expected_version`` and ``expected_path`` and the pointer update are
            one atomic step, so two writers with the same ``expected_version`` cannot both
            succeed.  After the update fails, the store reads the file's path to choose the error:
            ``VersionCollisionError`` when the file is at another path then, otherwise
            ``ConflictError``.  A move that puts the file back at ``expected_path`` before that read
            therefore yields ``ConflictError``.  A store without transactions can show a version
            briefly before a failed call removes it.
        """
        ...

    async def get_version(self, *, file_id: str, version_number: int | None = None) -> VersionMeta | None:
        """Return version ``version_number`` of file ``file_id``, or ``None`` when there is none.

        When ``version_number`` is ``None``, return the version with the highest number.  A
        tombstone version is returned like any other.
        """
        ...

    async def list_versions(
        self,
        *,
        file_id: str,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], bool]:
        """Return one page of the versions of file ``file_id``, highest version number first.

        ``after`` is the version number of the last item of the previous page, and the page
        holds only lower numbers; ``None`` gives the first page.  Tombstone versions are
        included.  The second value of the result is true when lower versions remain.
        """
        ...

    async def get_current_versions(self, *, namespace_id: str, file_ids: list[str]) -> dict[str, VersionMeta]:
        """Return the current version of each file in ``file_ids``, keyed by file id.

        The current version is the one the file's record points to.  An id that no file in
        ``namespace_id`` has is absent from the result, so a file of another namespace is
        absent.

        Notes:
            ``file_ids`` can be long; a store may query it in chunks.
        """
        ...

    async def list_files_for_reindex(
        self,
        *,
        namespace_id: str,
        scope: str,
        after: str | None,
        limit: int,
    ) -> list[FileMeta]:
        """Return up to ``limit`` live files below ``scope``, ordered by file id, for a resumable reindex.

        ``scope`` is a directory that ends in ``/``.  ``after`` is the id of the last file of
        the previous batch, and the batch holds only greater ids; ``None`` starts at the
        beginning.  The result is a plain list: the caller knows it has the last batch when
        it holds fewer than ``limit`` files.  Files in the trash are included exactly when
        ``scope`` is in the trash, the same set that ``NativeTextSearch.count_search_stragglers``
        checks for that scope.
        """
        ...

    # --- Permissions ---

    async def check_permission(self, *, principal_id: str, namespace_id: str, path: str, operation: str) -> bool:
        """Return whether the principal's grants allow ``operation`` on ``path`` in ``namespace_id``.

        Of the principal's grants in the namespace, only those whose ``path_prefix`` equals
        ``path`` or contains it at a segment boundary apply.  A prefix in directory form
        (``/a/``) does not apply to ``/a``.  The applying grant with the longest
        ``path_prefix`` decides: the result is true when its ``operations`` include
        ``operation``.  A shorter grant does not add to it.  The result is false when no
        grant applies, including for a principal or namespace the store has no record of.
        """
        ...

    async def get_permissions(self, *, principal_id: str, namespace_id: str) -> list[Permission]:
        """Return every grant of ``principal_id`` in ``namespace_id``, in no required order.

        The result is empty when the principal has no grant there.
        """
        ...

    async def set_permission(self, *, permission: Permission) -> None:
        """Store ``permission``, replacing the principal's grant on the same prefix.

        A grant is identified by ``(principal_id, namespace_id, path_prefix)``.  When one
        exists, the call replaces its ``id``, ``operations``, and ``created_at``.  Otherwise
        it inserts the grant.  ``permission.operations`` replaces the earlier set; it is not
        merged with it.  ``permission.id`` belongs to one grant: a call that gives it to a grant
        on another key changes nothing.

        Raises:
            ValueError: ``permission.path_prefix`` is not absolute and canonical.
            ConflictError: a grant on another principal, namespace, or prefix holds ``permission.id``.
        """
        ...

    async def has_any_admin(self, *, namespace_id: str) -> bool:
        """Return whether any grant in ``namespace_id``, to any principal, lists ``admin`` among its operations."""
        ...

    # --- Audit ---

    async def append_audit_event(self, *, event: AuditEvent) -> None:
        """Append ``event`` to the audit log.

        The store keeps every field of ``event``, including ``detail`` and ``trace_id``, and
        never changes or removes a stored event.  The call does not check whether
        ``event.namespace_id`` or ``event.principal_id`` exists.  ``event.event_id`` must be
        unique; a repeated id fails.
        """
        ...

    # --- Search metadata ---

    async def update_search_artifact(self, *, version_id: str, provider_key: str, artifact: SearchArtifact) -> None:
        """Store ``artifact`` under ``provider_key`` in the ``search_meta`` of version ``version_id``.

        The call sets ``search_meta[provider_key]`` to ``artifact.to_dict()``.  It keeps the
        entries of other provider keys and replaces an earlier entry of the same key, also when
        calls for other keys on the same version run at the same time.  When no version has the
        id, the call does nothing and raises no error.
        """
        ...

    def native_text_search(self) -> NativeTextSearch | None:
        """Return the store's :class:`NativeTextSearch` capability, or ``None`` when it has none.

        The capability is optional.  A store with no text index returns ``None``.  The method
        is synchronous.

        With ``None``, a REGEX search reads file content within a read budget and raises
        ``ReadBudgetExceededError`` only when the budget runs out before any match.  A FULLTEXT
        search raises ``SearchTypeUnsupportedError``.
        """
        ...

    # --- Name resolution ---

    async def set_name(self, *, entity_type: str, entity_id: str, display_name: str) -> None:
        """Set the display name of entity ``entity_id`` of type ``entity_type`` to ``display_name``.

        An entity has at most one name.  The call replaces the entity's earlier name.  A
        name is unique within an ``entity_type``.  A rejected call changes nothing.  The VFS
        uses the types ``"namespace"``, ``"principal"``, and ``"bootstrap"`` (one claim per namespace).

        Raises:
            ConflictError: another entity of the same type holds ``display_name``.
        """
        ...

    async def resolve_name(self, *, entity_type: str, display_name: str) -> str | None:
        """Return the id of the entity of type ``entity_type`` named ``display_name``, or ``None`` when none is."""
        ...

    # --- GC ---

    async def list_reclaimable_versions(
        self,
        *,
        policy: RetentionPolicy,
        namespace_id: str | None = None,
        after: str | None = None,
        limit: int,
    ) -> tuple[list[VersionMeta], str | None]:
        """Return one page of at most ``limit`` versions that the count rule of ``policy`` does not keep, and a cursor.

        Only content versions are listed; a tombstone version is never reclaimable.  The page
        applies the count rule of :class:`RetentionPolicy` with its ``max_recent_versions`` and
        ``keep_first_version``, always keeps each file's newest content version, and ignores
        ``policy.tiers``.  A
        file with no more content versions than the rule keeps has none to list.  ``namespace_id``
        limits the listing to one namespace, and ``None`` covers every namespace.

        Files are visited in ``(namespace_id, id)`` order, deleted files included, and each
        file's versions newest first.  A page can end inside one file's history.  The second
        value is a cursor for the next page, and ``None`` on the last page.  A page can hold fewer
        than ``limit`` versions, or none, and still return a cursor, so the caller continues
        until the cursor is ``None``.  The caller passes the cursor back as ``after``.  A cursor
        must stay valid across restarts and after the versions it covers are deleted.

        Notes:
            A call examines at most ``limit`` files, so its cost stays bounded however long one
            file's history is.

        See Also:
            RetentionPolicy: the rules that decide which versions are kept.
            delete_versions: remove the listed versions.
        """
        ...

    async def list_files_for_gc(
        self,
        *,
        namespace_id: str | None,
        after: str | None,
        limit: int,
    ) -> tuple[list[FileMeta], str | None]:
        """Return one page of at most ``limit`` files, live or deleted, in ``(namespace_id, id)`` order.

        ``namespace_id`` limits the page to one namespace, and ``None`` covers every namespace.
        The page holds the files after the position ``after``, and ``None`` starts at the
        beginning.  The second value is a cursor for the next page.  It is ``None`` when the
        page holds fewer than ``limit`` files.  A full page returns a cursor even when no file
        remains, so the next page can be empty.

        ``after`` is either a cursor this method returned or a cursor the VFS built to resume
        a tier sweep: a JSON array of two strings, ``[namespace_id, file_id]``.  Both mean
        "after that whole file", and the store must accept both.

        See Also:
            iter_versions_for_gc: read one file's versions.
        """
        ...

    def iter_versions_for_gc(
        self,
        *,
        namespace_id: str,
        file_id: str,
        after: tuple[datetime, int] | None = None,
    ) -> AsyncIterator[VersionMeta]:
        """Return an async iterator over a file's content versions, oldest first.

        The iterator yields every version of ``file_id`` that is not a tombstone, ordered by
        ``(created_at, version_number)``.  With ``after``, it yields only the versions that sort
        after the pair ``(created_at, version_number)``; the pair itself is not yielded.

        The method is synchronous, and the caller consumes the result with ``async for``.  The
        iterator yields versions lazily and does not load the whole history.  The caller may
        delete yielded versions while it iterates.

        See Also:
            RetentionPolicy: the tier rule that the VFS applies to these versions.
        """
        ...

    async def delete_versions(self, *, version_ids: list[str]) -> int:
        """Remove the version records whose ids are in ``version_ids``, except each file's current and newest content versions, and return how many it removed.

        The call never removes the version a file record points at, or the version with the
        highest number among a file's versions that are not tombstones; it skips those ids,
        including for a version published after the caller chose the ids.  An id that no
        version has is ignored, and an empty list does nothing.  The call removes only version
        records.  It does not check retention, change any file record, or touch blob content;
        the blob phase of garbage collection reclaims content later.
        """
        ...

    async def has_version_references(self, *, content_hash: str) -> bool:
        """Return whether any version record has ``content_hash``.

        The result is true if one or more versions of any file in any namespace reference the
        hash.  The VFS calls this after it claims a blob, so a version published after the claim
        keeps the blob.
        """
        ...

    async def touch_blob(self, *, content_hash: str) -> bool:
        """Register the blob ``content_hash`` or refresh its touch time; report whether it is registered and unfenced.

        A hash that is not registered is registered with the current time.  A registered hash
        gets a new last-touched time, and a reclaim fence that has expired is cleared.  The
        grace window of garbage collection counts from the last-touched time.

        The result is true when the hash is registered and not fenced.  It is false when a live
        reclaim fence owns the hash (see :meth:`claim_blob_for_reclaim`), and the call changes
        nothing.  A caller treats false as retryable.

        Notes:
            A store may also return false when a concurrent writer registers the same hash.

        See Also:
            retouch_blob_in_txn: refresh a hash that is already registered.
        """
        ...

    async def retouch_blob_in_txn(self, *, content_hash: str) -> bool:
        """Refresh the touch time of the blob ``content_hash``; report whether it is registered and unfenced.

        The call does not register a hash.  The result is true when the hash is registered and
        no live reclaim fence owns it; the call then sets a new last-touched time and clears an
        expired fence.  The result is false, and nothing changes, when the hash is not
        registered or a live fence owns it.  The VFS treats false as a conflict and retries.

        The VFS calls this inside :meth:`transaction`, in the write that publishes a version
        that references the hash.

        See Also:
            touch_blob: register a hash that may be new.
        """
        ...

    async def list_reclaimable_blobs(
        self,
        *,
        grace: timedelta,
        after: str | None,
        limit: int,
    ) -> list[str]:
        """Return up to ``limit`` hashes of registered blobs that garbage collection may try to reclaim.

        A hash qualifies when its last-touched time is older than ``grace``, no live reclaim
        fence owns it, and no version references it.  The hashes come in ascending order of the
        hash (lowercase hex), and only hashes greater than ``after`` are returned; ``None`` starts at the beginning.
        The caller continues with ``after`` set to the last hash of a full page and treats a page
        shorter than ``limit`` as the last.

        The list holds candidates only.  Another writer can reference a hash after the call, so
        the caller claims each hash with :meth:`claim_blob_for_reclaim` before it deletes
        anything.
        """
        ...

    async def claim_blob_for_reclaim(
        self,
        *,
        content_hash: str,
        owner: str,
        ttl: timedelta,
        grace: timedelta,
    ) -> bool:
        """Set a reclaim fence on ``content_hash`` for ``owner`` for ``ttl``, and report whether it was set.

        The fence is the right to delete the blob.  While it is live, :meth:`touch_blob` and
        :meth:`retouch_blob_in_txn` return false for the hash, so a writer cannot start to
        reference content that is being deleted.  The fence is set only when the hash is
        registered, its last-touched time is older than ``grace``, and no live fence owns it.
        The call sets the owner and an expiry of ``ttl`` after the current time in one atomic
        step, so of several callers that claim the same hash at the same time, one gets true.
        The result is false otherwise, and nothing changes.  A fence that has expired does not
        block a new claim.

        The claim alone does not make the blob safe to delete.  The VFS calls
        :meth:`has_version_references` after a successful claim and clears the fence when a
        version references the hash.  A store may also refuse the claim while a version
        references the hash; the VFS does not rely on it.

        See Also:
            verify_and_renew_reclaim: confirm and extend the fence before the delete.
            clear_reclaim: give the fence up.
        """
        ...

    async def verify_and_renew_reclaim(self, *, content_hash: str, owner: str, ttl: timedelta) -> bool:
        """Extend the reclaim fence of ``owner`` on ``content_hash`` to ``ttl`` from now, if it is still live.

        The result is true when ``owner`` holds a fence on the hash that has not expired; the
        expiry then moves to ``ttl`` after the current time.  The result is false, and nothing
        changes, when another owner holds the fence, the fence has expired, or the hash has no
        fence or no row.  The VFS deletes the blob content only after a true result.  When the
        store has native text search, the VFS checks again before it removes the text artifacts
        of the blob.

        See Also:
            claim_blob_for_reclaim: set the fence.
        """
        ...

    async def clear_reclaim(self, *, content_hash: str, owner: str) -> None:
        """Remove the reclaim fence on ``content_hash`` if ``owner`` holds it.

        The blob row stays, so the hash can be touched and reclaimed again.  The call does
        nothing, and raises no error, when the hash is not registered or another owner holds
        the fence.  It does not check whether the fence has expired.
        """
        ...

    async def delete_blob_row_if_owner(self, *, content_hash: str, owner: str) -> bool:
        """Remove the registry row of ``content_hash`` if ``owner`` holds its reclaim fence.

        The result is true when the call removed the row.  It is false, and nothing changes,
        when the hash is not registered or another owner holds the fence.  The call does not
        check whether the fence has expired.  After the row is gone, the next
        :meth:`touch_blob` registers the hash again.

        The call removes the registry row only; the VFS deletes the blob content before it
        calls this.
        """
        ...

    async def list_registered_blob_hashes(self) -> list[str]:
        """Return every content hash in the blob registry, in ascending order of the hash (lowercase hex).

        Fenced hashes are included.

        Notes:
            The result holds every registered hash; it is not paged.
        """
        ...

    async def acquire_gc_lease(self, *, key: str, owner: str, ttl: timedelta) -> bool:
        """Take the GC lease ``key`` for ``owner`` for ``ttl``, and report whether ``owner`` now holds it.

        A lease has at most one holder at a time, and only the holder runs a garbage collection
        sweep.  The call succeeds, and sets the expiry to ``ttl`` after the current time, when
        no lease named ``key`` exists, when the existing lease has expired, or when ``owner``
        already holds it.  Of several callers that acquire the same lease at the same time,
        one gets true.  The result is false, and nothing changes, when another owner holds an
        unexpired lease.

        See Also:
            renew_gc_lease: extend a held lease.
            release_gc_lease: give the lease up.
        """
        ...

    async def renew_gc_lease(self, *, key: str, owner: str, ttl: timedelta) -> bool:
        """Extend the lease ``key`` held by ``owner`` to ``ttl`` from now, if it has not expired.

        The result is true when ``owner`` holds the lease and it has not expired; the expiry
        moves to ``ttl`` after the current time.  The result is false, and nothing changes,
        when the lease does not exist, has expired, or belongs to another owner.  A false
        result tells the holder that another replica may now hold the lease.
        """
        ...

    async def release_gc_lease(self, *, key: str, owner: str) -> None:
        """Remove the lease ``key`` if ``owner`` holds it.

        The call does nothing, and raises no error, when the lease does not exist or belongs
        to another owner.  It does not check whether the lease has expired.
        """
        ...

    async def get_gc_cursor(self, *, key: str) -> str | None:
        """Return the cursor stored under ``key`` by :meth:`set_gc_cursor`, or ``None`` when there is none.

        A key that was never set, and a key set to ``None``, both give ``None``.  The store
        treats the cursor as opaque text.  A GC cursor and a reindex cursor with the same key
        are separate values.
        """
        ...

    async def set_gc_cursor(self, *, key: str, cursor: str | None) -> None:
        """Store ``cursor`` under ``key``, replacing any earlier value.

        The call stores the text unchanged, so :meth:`get_gc_cursor` returns the same string.
        ``None`` clears the stored position, so that :meth:`get_gc_cursor` returns ``None``.
        """
        ...

    async def get_reindex_cursor(self, *, key: str) -> str | None:
        """Return the cursor stored under ``key`` by :meth:`set_reindex_cursor`, or ``None`` when there is none.

        The cursor is the id of the last file of the last finished page, and the store treats it
        as opaque text.  A key that was never set, was cleared, or was set to ``None`` gives
        ``None``.
        """
        ...

    async def set_reindex_cursor(self, *, key: str, cursor: str | None) -> None:
        """Store ``cursor`` under ``key``, replacing any earlier value.

        The call stores the text unchanged, so :meth:`get_reindex_cursor` returns the same string.
        ``None`` clears the stored position, so that :meth:`get_reindex_cursor` returns ``None``.
        """
        ...

    async def clear_reindex_cursor(self, *, key: str) -> None:
        """Remove the cursor stored under ``key``.

        The call does nothing, and raises no error, when no cursor is stored.  Afterwards
        :meth:`get_reindex_cursor` returns ``None``.
        """
        ...

    async def get_index_profile(self, *, provider_key: str) -> tuple[str, set[str]] | None:
        """Return the stored ``(serving, accepted)`` parameter hashes of ``provider_key``, or ``None`` when none.

        ``serving`` is the hash of the profile that new text artifacts use.  ``accepted`` is
        the set of hashes of other profiles that stay readable during a migration.  The store
        returns exactly what :meth:`set_index_profile` stored; the VFS stores an empty
        ``accepted`` when no migration is in progress.
        """
        ...

    async def set_index_profile(self, *, provider_key: str, serving: str, accepted: set[str]) -> None:
        """Store ``serving`` and ``accepted`` as the parameter hashes of ``provider_key``.

        The call replaces any earlier ``serving`` and ``accepted`` of the key.
        """
        ...

    # --- Entity persistence ---

    async def put_namespace(self, *, namespace: Namespace) -> None:
        """Store ``namespace``, replacing the record with the same ``id``.

        The call replaces every field of an existing record.  It does not check that
        ``namespace.display_name`` is unique; :meth:`set_name` enforces that.
        """
        ...

    async def put_principal(self, *, principal: Principal) -> None:
        """Store ``principal``, replacing the record with the same ``id``.

        The call replaces every field of an existing record.  It does not check that
        ``principal.display_name`` is unique; :meth:`set_name` enforces that.
        """
        ...

    # --- Transactions ---

    def transaction(self) -> AsyncIterator[None]:
        """Return an async context manager that groups the store calls made inside it.

        The method is synchronous, and the VFS enters the result with ``async with``.  A store with transactions
        commits the calls made inside the block together when the block ends, and rolls all of them back when the block
        raises. Calls made inside the block by the same task join the block's transaction, and a nested block joins the
        outer one.  A store without transactions yields at once and makes no call atomic as a group, so a failure
        inside the block leaves the earlier calls in place.
        """
        ...
