# File Operations — Spec

## Requirements

### Requirement: ContentAddressedStorage

The system SHALL store file content in the blob store keyed by BLAKE3 hash
of the content bytes, so that identical content is stored only once.

> **Rationale:** BLAKE3 was chosen over SHA-256 for cryptographic strength, ~2× hashing
> speed, and content-addressed deduplication for free.

#### Scenario: DeduplicatedWrite

- **GIVEN** two files with identical content exist in different paths
- **WHEN** both files are written to the VFS
- **THEN** only one blob object exists in the blob store

#### Scenario: DeterministicHash

- **GIVEN** the same byte sequence is hashed twice
- **WHEN** BLAKE3 content_hash is computed
- **THEN** both invocations return the same 64-character lowercase hex string

### Requirement: WriteCreatesVersion

The system SHALL create a new immutable version record for every write operation, incrementing the per-file monotonic version number.
When the path is not owned by any file, the write SHALL create a new file with a new identity at version 1.
When the path is owned by a tombstoned file, the write SHALL revive that file: the file is live again, keeps its identity, and its version chain continues from the tombstone.

#### Scenario: FirstWrite

- **GIVEN** a path that does not exist in the namespace
- **WHEN** a principal writes content to that path
- **THEN** a file record is created with version_number 1, and a version record is persisted with the content hash and size

#### Scenario: SubsequentWrite

- **GIVEN** a file at version N
- **WHEN** a principal writes new content
- **THEN** a new version N+1 is created; the file's current_version_id and current_version_number are updated

#### Scenario: WriteRevivesTombstonedFile

- **GIVEN** file F at `/x.md` with versions 1, 2, and a tombstone at 3
- **WHEN** a principal writes to `/x.md`
- **THEN** F is live with the same identity, version 4 holds the new content, and `versions("/x.md")` returns versions 1 through 4

### Requirement: ReadReturnsContent

The system SHALL return the blob content for a file's current version by default,
or for a specific version when version_number is provided.

#### Scenario: ReadLatest

- **GIVEN** a file with versions 1, 2, and 3
- **WHEN** a principal reads the file without specifying a version
- **THEN** the content of version 3 is returned

#### Scenario: ReadSpecificVersion

- **GIVEN** a file with versions 1, 2, and 3
- **WHEN** a principal reads the file with version_number=1
- **THEN** the content of version 1 is returned

#### Scenario: ReadNonexistent

- **GIVEN** a path that does not exist
- **WHEN** a principal reads that path
- **THEN** a NotFoundError is raised

### Requirement: LazyContentResolution

The system SHALL NOT fetch blob content for list, stat, or versions operations; only read SHALL access the blob store.

#### Scenario: StatMetadataOnly

- **GIVEN** a file exists
- **WHEN** a principal calls stat
- **THEN** file metadata (path, version number, size, timestamps) is returned without any blob store access

#### Scenario: ListMetadataOnly

- **GIVEN** multiple files exist under a path prefix
- **WHEN** a principal calls list
- **THEN** file metadata entries are returned without any blob store access

### Requirement: DeleteCreatesTombstone

The system SHALL mark a file as deleted by creating a tombstone version, preserving all prior versions for potential rollback.
A tombstoned file SHALL keep its identity and SHALL continue to own its path until it is revived by a write or displaced by a move.

#### Scenario: DeleteFile

- **GIVEN** a file at version N
- **WHEN** a principal deletes the file
- **THEN** a tombstone version N+1 is created, the file is marked is_deleted=True, and subsequent reads raise NotFoundError

#### Scenario: DeletedFileVersionsAccessible

- **GIVEN** a deleted file
- **WHEN** a principal lists versions of that file
- **THEN** all versions including the tombstone are returned

#### Scenario: DeletedFileKeepsIdentity

- **GIVEN** file F at `/x.md` is deleted
- **WHEN** F's record is inspected
- **THEN** F's identity is unchanged and F still owns `/x.md`

### Requirement: ListDirectoryContents

The system SHALL list files under a path prefix, with optional recursion.
`list` SHALL accept a page size and an opaque cursor, SHALL return entries in a stable path order, and SHALL report whether more entries follow the page.
A page bound SHALL always apply: a caller that supplies no page size gets a configured default rather than the whole scope, and SHALL always receive the continuation cursor alongside the entries, so a truncated result is never indistinguishable from a complete one.
The cursor SHALL be opaque, so it never discloses a path the principal cannot read.
Paging SHALL produce every visible entry exactly once across the sequence of pages.

> **Note:** Glob/pattern-based listing (e.g., `*.py` under `/src/`) is intentionally excluded here; it is expected to be handled by the search layer (`GlobSearch` in the search spec).

#### Scenario: NonRecursiveList

- **GIVEN** files at /src/a.py, /src/b.py, and /src/sub/c.py
- **WHEN** a principal lists /src/ non-recursively
- **THEN** only /src/a.py and /src/b.py are returned

#### Scenario: RecursiveList

- **GIVEN** files at /src/a.py, /src/b.py, and /src/sub/c.py
- **WHEN** a principal lists /src/ recursively
- **THEN** all three files are returned

#### Scenario: ListExcludesDeleted

- **GIVEN** a deleted file and a live file under the same prefix
- **WHEN** a principal lists that prefix
- **THEN** only the live file appears

#### Scenario: ListPaged

- **GIVEN** 250 visible files under `/data/` and a page size of 100
- **WHEN** a principal lists `/data/` recursively, passing each page's cursor to the next call
- **THEN** three pages of 100, 100, and 50 entries are returned in ascending path order, every file appears exactly once, and only the last page reports that no more entries follow

### Requirement: CopyFile

The system SHALL copy a file to a new path within the same namespace, creating a new file with a new identity at version 1 pointing at the same blob.
The source file is unchanged.
Because blobs are content-addressed, no additional blob storage is consumed when the content is identical.

#### Scenario: CopyToNewPath

- **GIVEN** a file at /src/a.py with content hash H at version 3
- **WHEN** a principal copies /src/a.py to /dst/a.py
- **THEN** a new file exists at /dst/a.py with a new identity, version 1, and content hash H, and /src/a.py remains at version 3 with its identity unchanged

#### Scenario: CopyToExistingPath

- **GIVEN** a file already exists at the destination path
- **WHEN** a principal copies to that path
- **THEN** the destination is overwritten (a new version is written), consistent with write semantics

#### Scenario: CopyNonexistentSource

- **GIVEN** the source path does not exist
- **WHEN** a principal issues a copy
- **THEN** a NotFoundError is raised and no destination record is created

### Requirement: MoveFile

The system SHALL move (rename) a file within the same namespace by changing the file's path.
The file SHALL keep its identity, its version history, its version numbers, and its current version; no version record is created by a move.
A directory-style source (a path ending in `/`) SHALL move every live file under that prefix to the corresponding path under the destination prefix as one operation.
A directory-style move whose destination is the source itself or lies under it SHALL be rejected with `ValueError` before any permission check or storage access.
Because grants are path prefixes, a move changes which grants govern each moved file, so a move SHALL be allowed only where the principal could copy and delete each file itself.
A single-file move requires read and delete on the source and write on the destination.
A directory-style move requires read and delete on every path under the source prefix and write on every path under the destination prefix; otherwise it SHALL be refused with `PermissionDeniedError` and SHALL change nothing, so a directory is never split by a move.
That decision SHALL depend only on the principal's grants, not on which files exist, and the error SHALL name no path below the two prefixes, so a refusal reveals nothing about files the principal cannot read.

A move whose destination is owned by a live file SHALL be refused with `DestinationExistsError` and SHALL change nothing, unless the caller sets `replace`.
With `replace`, the live occupant SHALL be displaced to the trash prefix (`TrashPrefix`): it keeps its identity, history, and live state, its path becomes its trash path, its former path is recorded on the file, and the move's audit event names it.
A destination owned by a tombstoned file SHALL be taken without `replace`: the tombstoned occupant is displaced to the trash prefix the same way and stays tombstoned.
A file in the trash prefix SHALL be restorable by moving it to any path outside the trash prefix, subject to the same rules as any move, one file at a time: a directory-style source in the trash prefix SHALL be rejected with `ValueError` before any permission check or storage access, because each entry is governed by its former path, which a grants-only check cannot see.

On metadata stores providing atomic multi-document transactions (SQLite, Postgres) a move — single file or subtree, with or without `replace` — SHALL be atomic: after a mid-operation failure no file has changed path and no occupant has been tombstoned.
On stores without atomic multi-document transactions (MongoDB, whose `transaction()` is best-effort on every deployment) a subtree move or a `replace` move MAY be left partially applied — some files renamed, an occupant moved to the trash prefix but the source not yet renamed — but **no version SHALL be lost**: every file involved remains reachable at its source path, its destination path, or its trash path, with its history.
Callers SHALL treat such moves as non-atomic on best-effort stores and re-resolve on failure.

#### Scenario: MoveToNewPath

- **GIVEN** file F at /src/a.py at version 5 with versions 1 through 5
- **WHEN** a principal moves /src/a.py to /dst/a.py
- **THEN** F is at /dst/a.py with identity unchanged, current version 5, `versions("/dst/a.py")` returns versions 1 through 5, and /src/a.py is not found

#### Scenario: MoveCreatesNoVersion

- **GIVEN** file F at version 5
- **WHEN** F is moved
- **THEN** F's version count is unchanged and the next write to F creates version 6

#### Scenario: MoveOntoLiveOccupantRefused

- **GIVEN** file F at /a.md and a live file G at /b.md
- **WHEN** a principal moves /a.md to /b.md without `replace`
- **THEN** DestinationExistsError is raised, F remains at /a.md, and G is unchanged

#### Scenario: MoveWithReplaceDisplacesLiveOccupant

- **GIVEN** file F at /a.md and a live file G at /b.md with versions 1 through 3
- **WHEN** a principal moves /a.md to /b.md with `replace`
- **THEN** F is at /b.md with its history, G is live at `/.trash/<G-id>/b.md` with versions 1 through 3 and its former path recorded as /b.md, and the audit event names G's identity and trash path

#### Scenario: MoveOntoTombstonedPathDisplaces

- **GIVEN** file F at /a.md and a tombstoned file G that owns /b.md
- **WHEN** a principal moves /a.md to /b.md without `replace`
- **THEN** F is at /b.md, G is at `/.trash/<G-id>/b.md` still tombstoned, and G's history is retained

#### Scenario: RestoreFromTrash

- **GIVEN** file G at `/.trash/<G-id>/b.md` with former path /b.md, and /b.md now owned by F
- **WHEN** a principal moves `/.trash/<G-id>/b.md` to /restored/b.md
- **THEN** G is live at /restored/b.md with its identity and history, and `/.trash/<G-id>/b.md` is absent

#### Scenario: SubtreeMove

- **GIVEN** files at /notes/a.md, /notes/b.md, and /notes/deep/c.md, each with several versions
- **WHEN** a principal moves /notes/ to /archive/notes/
- **THEN** each file is at its corresponding path under /archive/notes/ with identity and history unchanged, and no file remains under /notes/

#### Scenario: SubtreeMoveRefusedByNarrowerGrant

- **GIVEN** a principal with read, write, and delete on /notes/ and /out/, and only write on /notes/private/
- **WHEN** the principal moves /notes/ to /out/, whether or not any file exists under /notes/private/
- **THEN** `PermissionDeniedError` is raised, the error does not name /notes/private/, and no file has changed path

#### Scenario: SubtreeMoveRefusedByUnwritableDestination

- **GIVEN** a principal with read, write, and delete on /notes/ and /out/, and only read on /out/private/
- **WHEN** the principal moves /notes/ to /out/
- **THEN** `PermissionDeniedError` is raised and no file has changed path

#### Scenario: DirectoryFormTrashSourceRejected

- **GIVEN** a displaced file at `/.trash/<id>/b.md`
- **WHEN** a principal moves `/.trash/<id>/` or `/.trash/` to /restored/
- **THEN** `ValueError` is raised before any permission check or storage access, and the entry is unchanged

#### Scenario: MoveIntoOwnSubtreeRejected

- **GIVEN** files under /notes/ and a displaced file in `/.trash/`
- **WHEN** a principal moves /notes/ to /notes/archive/, or / to /x/
- **THEN** `ValueError` is raised before any permission check or storage access, and no file has changed path

#### Scenario: SubtreeMoveRefusedByOneOccupant

- **GIVEN** files at /notes/a.md and /notes/b.md, and a live file at /archive/notes/b.md, on a transactional store
- **WHEN** a principal moves /notes/ to /archive/notes/ without `replace`
- **THEN** DestinationExistsError is raised and no file has changed path

#### Scenario: MoveAtomicOnTransactionalStore

- **GIVEN** a move in progress on a store with atomic transactions (SQLite or Postgres)
- **WHEN** any failure occurs mid-operation
- **THEN** no file has changed path and no occupant has been tombstoned

#### Scenario: SubtreeMovePartialOnBestEffortStore

- **GIVEN** a subtree move in progress on MongoDB (best-effort `transaction()`)
- **WHEN** a failure occurs after some files have been renamed
- **THEN** every file in the subtree is reachable at either its source or its destination path, with its history — no version is lost

#### Scenario: MoveSourceConcurrentlyRenamed

- **GIVEN** file F at /a.md, and another principal renames F to /c.md first
- **WHEN** a move of /a.md to /b.md is attempted
- **THEN** the move fails (NotFoundError for the source path) and F remains at /c.md

#### Scenario: MoveNonexistentSource

- **GIVEN** the source path does not exist
- **WHEN** a principal issues a move
- **THEN** a NotFoundError is raised and no destination record is created

### Requirement: OptimisticConcurrency

The system SHALL support optimistic concurrency via an optional `expected_version` parameter on write.
When provided, the write SHALL fail with `ConflictError` if the file's current version does not match.

> **Rationale:** Optimistic CAS via version stamps keeps writes coordination-free (no
> locks, no coordination layer); the pattern is borrowed from turbopuffer's S3
> conditional-write approach.

When `expected_version` is **not** provided (last-writer-wins), two concurrent writers reading the same current version N and both attempting to write version N+1 SHALL both ultimately succeed, producing versions N+1 and N+2 respectively, because the VFS retries the read-compute-put loop on a version-number collision (`VersionCollisionError`), bounded at 5 attempts.
If the retry budget is exhausted, `VersionCollisionError` is raised.

#### Scenario: ConcurrentWriteConflict

- **GIVEN** a file at version 2
- **WHEN** a principal writes with expected_version=1
- **THEN** a ConflictError is raised with expected=1, actual=2

#### Scenario: ConcurrentWriteSuccess

- **GIVEN** a file at version 2
- **WHEN** a principal writes with expected_version=2
- **THEN** version 3 is created successfully

#### Scenario: WriteWithoutExpectedVersion

- **GIVEN** a file at any version
- **WHEN** a principal writes without expected_version
- **THEN** the write succeeds (last-writer-wins)

#### Scenario: NoCASWriteCollisionBothSucceed

- **GIVEN** two concurrent writers, both reading the file at version N before either writes
- **WHEN** both write without expected_version
- **THEN** both writes succeed: one lands as version N+1, the other retries and lands as N+2

### Requirement: NamespaceIsolation

The system SHALL scope all file operations to a namespace.
Files in one namespace SHALL NOT be visible or accessible from another namespace.

#### Scenario: CrossNamespaceInvisible

- **GIVEN** a file /data.txt in namespace A
- **WHEN** a principal lists / in namespace B
- **THEN** /data.txt does not appear

### Requirement: ULIDIdentifiers

The system SHALL choose identifier type based on temporal-information exposure risk:

- **UUID4** (fully random, no embedded timestamp): any person-related entity, or any entity whose ID may be exposed externally and where leaking temporal information — concrete (exact creation time) or relative (creation ordering between two entities) — could give an attacker exploitable information.
  Current example: `Principal.id`.

- **ULID** (time-sortable, timestamp in high bits): file-system entities and internal metadata where temporal sortability aids debugging and log correlation, and the IDs are not expected to leak person-related timing signals.
  Current examples: `Namespace.id`, `File.id`, `VersionMeta.id`, `Permission.id`, `AuditEvent.event_id`.

The per-file monotonic `version_number` integer continues to serve as the human-facing version identifier.

When a new entity type is introduced, the implementer SHALL evaluate whether a
time-sortable ID would expose concrete or relative timing information to an external
caller, and use UUID4 if so.

#### Scenario: PrincipalIdIsFullyRandom

- **GIVEN** a new principal is created
- **WHEN** the principal record is inspected
- **THEN** `principal.id` is a UUID4 string with no embedded timestamp, so that neither
  the creation time nor the relative creation order of two principals can be inferred
  from their IDs

#### Scenario: FileEntityIdIsULID

- **GIVEN** a new namespace, file, or version is created
- **WHEN** the entity record is inspected
- **THEN** the entity `id` is a 26-character ULID string encoding the creation timestamp

#### Scenario: VersionDualIdentifier

- **GIVEN** a new version is created
- **WHEN** the version record is inspected
- **THEN** it has both a globally unique ULID `id` and a per-file `version_number` integer

#### Scenario: FileIdentityStableAcrossRename

- **GIVEN** a file with identity F
- **WHEN** the file is moved to a new path
- **THEN** its identity is still F

### Requirement: AbsolutePathsOnly

The VFS SHALL reject any path argument that is not **canonical**: it must begin with `"/"` and, after stripping at most one trailing `"/"` (the root `"/"` is exempt from stripping), it must equal `posixpath.normpath(path)`.
Any path containing `..`, `.` segments, or repeated slashes SHALL be rejected with `ValueError` immediately, before any permission check or storage access.

A single trailing `"/"` is permitted so that directory-style arguments forwarded by
`Session` (e.g. `cd` always appends `"/"`) are accepted.

Relative path resolution remains the responsibility of the caller (e.g. `Session`).

#### Scenario: RelativePathRejected

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a path that does not begin with `"/"`
- **THEN** a `ValueError` is raised with a message indicating the path must be absolute

#### Scenario: DotDotPathRejected

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a path containing `..` (e.g. `/public/../secret/x`)
- **THEN** a `ValueError` is raised before any permission check or storage access

#### Scenario: DoubleSlashRejected

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a path containing repeated slashes (e.g. `/foo//bar`)
- **THEN** a `ValueError` is raised before any permission check or storage access

#### Scenario: TrailingSlashDirectoryArgAccepted

- **GIVEN** a VFS instance
- **WHEN** `list` or `search` is called with a directory-style path like `/src/`
- **THEN** the operation proceeds normally (a single trailing slash is not rejected)

#### Scenario: AbsolutePathAccepted

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a clean absolute path beginning with `"/"`
- **THEN** the operation proceeds normally (path is not rejected at the boundary)

### Requirement: TrashPrefix

Each namespace SHALL reserve the path prefix `/.trash/` for files displaced by a move (`MoveFile`).
A displaced file's trash path SHALL be `/.trash/<file_id>/<basename>`, so trash paths never collide, and the file SHALL record the path it owned before displacement.
Callers SHALL NOT be able to write, copy, or move a file into the trash prefix; such requests SHALL be rejected with `ValueError` before any permission check or storage access.
A directory-style move whose destination lies outside the trash prefix but would place a member inside it (a nested `.trash` moved to `/`) SHALL be rejected with `ValueError` after the source subtree is read and before any file changes path.
`list` and `search` scoped outside the trash prefix SHALL NOT return trash entries; a `list` or `search` scoped to the trash prefix (or below it) SHALL return them, subject to `InvisiblePruning`.
A file in the trash prefix SHALL be readable, its versions queryable, and it SHALL be movable out of the trash prefix one file at a time (`MoveFile`).

#### Scenario: DirectWriteIntoTrashRejected

- **GIVEN** a principal with write on `/`
- **WHEN** the principal writes to `/.trash/anything.md`
- **THEN** `ValueError` is raised before any permission check or storage access

#### Scenario: MoveIntoTrashRejected

- **GIVEN** a live file at `/a.md`
- **WHEN** a principal moves it to `/.trash/x/a.md`
- **THEN** `ValueError` is raised and the file is unchanged

#### Scenario: SubtreeMoveLandingMemberInTrashRejected

- **GIVEN** live files at `/x/.trash/f.md` and `/x/keep.md`
- **WHEN** a principal moves /x/ to /
- **THEN** `ValueError` is raised and no file has changed path

#### Scenario: TrashExcludedFromRootListing

- **GIVEN** a displaced file at `/.trash/<id>/b.md` and a live file at `/c.md`
- **WHEN** a principal lists `/` recursively
- **THEN** only `/c.md` is returned

#### Scenario: TrashListedWhenScoped

- **GIVEN** a displaced file at `/.trash/<id>/b.md` visible to the principal
- **WHEN** the principal lists `/.trash/` recursively
- **THEN** `/.trash/<id>/b.md` is returned with its former path

#### Scenario: TrashEntryReadable

- **GIVEN** a displaced live file at `/.trash/<id>/b.md` with three versions
- **WHEN** a principal reads it and queries its versions
- **THEN** the current content and all three versions are returned

### Requirement: ListDirectoryChildren

The system SHALL list the immediate children of a path prefix as two sets: the files directly under the prefix, and the distinct child directory prefixes beneath it.
The listing SHALL cost one metadata query whatever the depth of the subtree — it SHALL NOT enumerate the subtree to synthesize directory entries.
A child prefix SHALL appear only when at least one entry beneath it is visible to the principal (`InvisiblePruning`), and a file that is not visible SHALL NOT be returned.
This listing SHALL NOT be paged; a caller that needs a page bound uses `ListDirectoryContents`.
A caller that bounds the number of entries it returns SHALL report that the result was truncated, so the omission is never silent.

#### Scenario: ChildListingDoesNotScanSubtree

- **GIVEN** a three-level tree under `/src/`
- **WHEN** a principal lists the children of `/src/`
- **THEN** the files directly under `/src/` and the distinct child prefixes are returned, and exactly one metadata listing query is issued

#### Scenario: ChildPrefixesFollowVisibility

- **GIVEN** a principal with read on `/`, no operations on `/private/`, and read on `/private/public/`, with files at `/a.txt`, `/private/hidden.txt`, and `/private/public/readable.txt`
- **WHEN** the principal lists the children of `/`
- **THEN** the direct files are `/a.txt` alone, and the child prefixes are `/private/` — the prefix appears because it holds a visible descendant, while `/private/hidden.txt` itself is not returned
