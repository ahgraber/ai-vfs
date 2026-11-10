# File Operations — Spec

## Purpose

Files are the source of truth for an agent's work, so every change to one is kept as a version and stays safe under concurrent writers.
This capability defines how files are written, read, looked up, listed, copied, moved, and deleted by path within a namespace, how content is stored by its hash, how a file keeps its identity when it moves, what the trash holds, and how collections are paged.

## Requirements

### Requirement: ContentAddressedStorage

The system SHALL store file content in the blob store keyed by BLAKE3 hash of the content bytes, so that identical content is stored only once.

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

The system SHALL return the blob content for a file's current version by default, or for a specific version when version_number is provided.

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
Deleting a file that is already deleted SHALL raise `NotFoundError` and create no version, as a read of that file does.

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

#### Scenario: DeleteOfDeletedFileRefused

- **GIVEN** a file whose current version N is a tombstone
- **WHEN** a principal with delete permission deletes the file
- **THEN** `NotFoundError` is raised and the file's current version is still N

### Requirement: ListDirectoryContents

The system SHALL list files under a path prefix, with optional recursion.
Whenever an operation reads an argument as a directory, the argument SHALL select only the files beneath that directory by whole path segments (`/src` selects `/src/a.py` and never `/src2/a.py`), and its forms with and without a trailing slash SHALL select the same files.
`list`, `list_children`, `reindex`, `cd`, and `execute`'s working directory and its `execute` permission check SHALL always read their path argument as a directory.
Elsewhere, the operation's own requirement decides which reading applies: a `lookup` path, a `move` source and destination, and a `read` permission check read a path without a trailing slash as a file and with one as a directory (`PathLookup`, `MoveFile`, access-control `PermissionCheck`), and a search scope without a trailing slash that names a file the principal may read is refused (search `SearchResultPaging`).
An argument that only ever names a file is governed by `AbsolutePathsOnly`.
`list` SHALL page per `CollectionPaging`, returning entries in ascending path order.
Path order SHALL compare paths by byte on every metadata store, independent of any database locale, so the same files list in the same order on every backend.
The cursor SHALL be opaque, so it never discloses a path the principal cannot read.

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

#### Scenario: PathOrderIsByteOrder

- **GIVEN** files `/d/a.txt`, `/d/B.txt`, and `/d/_x.txt` on the SQLite, Postgres, and MongoDB stores, the Postgres database using a non-C locale
- **WHEN** a principal lists `/d/` on each store
- **THEN** each store returns `/d/B.txt`, `/d/_x.txt`, `/d/a.txt` in that order

#### Scenario: RecursiveListMatchesWholeSegments

- **GIVEN** files `/src/a.py`, `/src/sub/b.py`, and `/src2/c.py` on the SQLite, Postgres, and MongoDB stores
- **WHEN** a principal lists `/src` recursively, and then `/src/` recursively
- **THEN** both calls return `/src/a.py` and `/src/sub/b.py`, and neither returns `/src2/c.py`

#### Scenario: NonRecursiveListSlashFormsEqual

- **GIVEN** files `/src/a.py` and `/src2/c.py`
- **WHEN** a principal lists `/src` non-recursively, and then `/src/` non-recursively
- **THEN** both calls return only `/src/a.py`

#### Scenario: RecursiveTrashListExcludesLookalikeDirectory

- **GIVEN** a file in the trash and a live file at `/.trashed/x.md`, and a principal who may read both
- **WHEN** the principal lists `/.trash` recursively
- **THEN** the result holds the trash entry and not `/.trashed/x.md`

#### Scenario: SlashStillSelectsFileOrDirectory

- **GIVEN** a file at `/src` and a file at `/src/a.py`, and a principal with read and delete on `/src` and `/src/`, and write on `/moved` and `/moved/`
- **WHEN** the principal moves `/src` to `/moved`
- **THEN** the file `/src` is now at `/moved`, and `/src/a.py` has not moved

#### Scenario: DirectorySlashLeavesSameNamedFile

- **GIVEN** a file at `/src` and a file at `/src/a.py`, and a principal with read and delete on `/src` and `/src/`, and write on `/moved` and `/moved/`
- **WHEN** the principal moves `/src/` to `/moved/`
- **THEN** `/src/a.py` is now at `/moved/a.py`, and the file `/src` has not moved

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
A move whose source and destination differ in whether they end in `/` SHALL be rejected with `ValueError` before any permission check or storage access, because one names a directory and the other a file.
A directory-style move whose destination is the source itself or lies under it SHALL be rejected with `ValueError` before any permission check or storage access.
Because grants are path prefixes, a move changes which grants govern each moved file, so a move SHALL be allowed only where the principal could copy and delete each file itself.
A single-file move requires read and delete on the source and write on the destination.
A directory-style move requires read and delete on every path under the source prefix and write on every path under the destination prefix; otherwise it SHALL be refused with `PermissionDeniedError` and SHALL change nothing, so a directory is never split by a move.
That decision SHALL depend only on the principal's grants, not on which files exist, and the error SHALL name no path below the two prefixes, so a refusal reveals nothing about files the principal cannot read.

A move whose destination is owned by a live file SHALL be refused with `DestinationExistsError` and SHALL change nothing, unless the caller sets `replace` or a path changed while the move ran (see below).
With `replace`, the live occupant SHALL be displaced to the trash prefix (`TrashPrefix`): it keeps its identity, history, and live state, its path becomes its trash path, its former path is recorded on the file, and the move's audit event names it.
A destination owned by a tombstoned file SHALL be taken without `replace`: the tombstoned occupant is displaced to the trash prefix the same way and stays tombstoned.
A file in the trash prefix SHALL be restorable by moving it to any path outside the trash prefix, subject to the same rules as any move, one file at a time: a directory-style source in the trash prefix SHALL be rejected with `ValueError` before any permission check or storage access, because each entry is governed by its former path, which a grants-only check cannot see.

A move SHALL act on the file that holds the source path, and on the file that holds the destination path, at the moment it changes them, not on a state another writer changed after the move read it; it SHALL raise `NotFoundError` when no movable file holds the source path then.
On a transactional metadata store, an occupant that another writer revived during the move SHALL make the move refuse as for a live occupant, and an occupant that left the destination path SHALL NOT be displaced.
A directory move SHALL displace, or be refused by, only an occupant of the destination path of a file it moves.
On every store, a displacement SHALL NOT apply to an occupant whose path or deleted-or-live state changed after the move read it, and a rename SHALL NOT apply to a source deleted after the move read it (storage `MetadataCASSemantics`); on a store that is not transactional, the move then raises `ConflictError`.
A move whose paths change on each of its attempts MAY raise `ConflictError` instead of completing; on a store that is not transactional, one change after the move has renamed a file is enough.
`DestinationExistsError` always means that a live file holds a destination path.

On a transactional metadata store (storage `MetadataTransactions`; SQLite, PostgreSQL) a move — single file or subtree, with or without `replace` — SHALL be atomic: after a mid-operation failure no file has changed path and no occupant has been tombstoned.
On a metadata store that is not transactional (MongoDB) a subtree move or a `replace` move MAY be left partially applied — some files renamed, an occupant moved to the trash prefix but the source not yet renamed — but **no version SHALL be lost**: every file involved remains reachable at its source path, its destination path, or its trash path, with its history.
Callers SHALL treat such moves as non-atomic on stores that are not transactional and re-resolve on failure.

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

- **GIVEN** a move in progress on a transactional store (SQLite or PostgreSQL)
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

#### Scenario: ConcurrentMovesOnOneSqliteFile

- **GIVEN** two VFS instances over one SQLite database, and file F at /a.md
- **WHEN** one instance moves /a.md to /b.md while the other moves /a.md to /c.md
- **THEN** one move succeeds and F is at its destination with its identity and history, and the other move raises `NotFoundError` for /a.md, as if it ran after the first

#### Scenario: OccupantRevivedDuringMoveRefused

- **GIVEN** file F at /notes/b.md and a tombstoned file G at /archive/notes/b.md, and a move of /notes/ to /archive/notes/ without `replace` that has read G as tombstoned
- **WHEN** another writer publishes a new version of G before the move changes any path
- **THEN** the move is refused, G stays live at /archive/notes/b.md with its new version, and F stays at /notes/b.md; the refusal is DestinationExistsError, except on MongoDB when the new version lands after the move last read G, where it is ConflictError

#### Scenario: OccupantThatLeftIsNotDisplaced

- **GIVEN** file F at /a.md and a file G at /b.md, and a move of /a.md to /b.md with `replace` that has read G at /b.md, on a transactional store
- **WHEN** another principal moves G to /c.md before the move changes any path
- **THEN** F is at /b.md, G stays at /c.md outside the trash prefix, and the move's audit event names no displaced file

#### Scenario: SourcePathTakenDuringMove

- **GIVEN** file F at /a.md and file H at /h.md, and a move of /a.md to /b.md that has read F, on a transactional store
- **WHEN** another principal moves F to /c.md and then H to /a.md before the move changes any path
- **THEN** H is at /b.md and F stays at /c.md, as if the move ran after the other principal's moves

#### Scenario: SourceDeletedDuringMove

- **GIVEN** file F at /a.md, and a move of /a.md to /b.md that has read F as live, on a transactional store
- **WHEN** another principal deletes F before the move changes any path
- **THEN** the move raises NotFoundError for /a.md, and F stays tombstoned at /a.md

#### Scenario: SourceDeletedDuringMoveOnMongo

- **GIVEN** file F at /a.md and a live file G at /b.md, and a move of /a.md to /b.md with `replace` that has read F as live, on MongoDB
- **WHEN** another principal deletes F before the move changes any path
- **THEN** F stays tombstoned at /a.md; when the move reads F as deleted it raises NotFoundError and G stays at /b.md, and when the deletion lands after the move last read F it raises ConflictError and G is live at its trash path with its history

#### Scenario: DirectoryMoveIgnoresOccupantOfDepartedSource

- **GIVEN** file A at /notes/a.md and a live file G at /archive/b.md, and a move of /notes/ to /archive/, with or without `replace`, in progress
- **WHEN** another principal creates file B at /notes/b.md and then moves B elsewhere or deletes it, all before the move changes any path
- **THEN** A is at /archive/a.md, the move raises no error, and G stays live at /archive/b.md

#### Scenario: SubtreeSourceEmptiedDuringMove

- **GIVEN** files under /notes/, and a move of /notes/ to /archive/ that has listed them, on a transactional store
- **WHEN** another principal moves every file under /notes/ elsewhere before the move changes any path
- **THEN** the move raises NotFoundError for /notes/, and no file has changed path because of it

### Requirement: OptimisticConcurrency

The system SHALL support optimistic concurrency via an optional `expected_version` parameter on write.
When provided, the write SHALL fail with `ConflictError` if the file's current version does not match.

> **Rationale:** Optimistic CAS via version stamps keeps writes coordination-free (no
> locks, no coordination layer); the pattern is borrowed from turbopuffer's S3
> conditional-write approach.

When `expected_version` is **not** provided (last-writer-wins), two concurrent writers reading the same current version N and both attempting to write version N+1 SHALL both ultimately succeed, producing versions N+1 and N+2 respectively, because the VFS retries the read-compute-put loop on a version-number collision (`VersionCollisionError`), bounded at 5 attempts.
The same retry SHALL apply to every operation that publishes a new version without `expected_version`: `write`, `copy`, `rollback`, and `delete`.
Such an operation SHALL make its version current only while the path's current version is still the one it read, none for a path no file held; when another version became current first, or another writer created the file first, it SHALL re-read and retry within the same budget, so a publish never replaces a newer current version and two writers that create the same path both succeed.
If the retry budget is exhausted, `VersionCollisionError` is raised.
A `rollback` restores a version of one file: when a retry finds that the path holds a different file or no file, the rollback SHALL raise `ConflictError` and publish no version.
A `delete` SHALL act on the file that holds the path at each attempt, and SHALL raise `NotFoundError` when no file holds it.

#### Scenario: ConcurrentWriteConflict

- **GIVEN** a file at version 2
- **WHEN** a principal writes with expected_version=1
- **THEN** a ConflictError is raised and no version is created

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

#### Scenario: CopyCollisionRetries

- **GIVEN** a destination file at version 1
- **WHEN** a copy onto it reads version 1 and a racing writer publishes version 2 before the copy publishes
- **THEN** the copy retries and lands as version 3 with the source's content

#### Scenario: RollbackCollisionRetries

- **GIVEN** a file at version 1
- **WHEN** a rollback to version 1 reads the file and a racing writer publishes version 2 before the rollback publishes
- **THEN** the rollback retries and lands as version 3 with version 1's content and `parent_version_id` pointing to version 1

#### Scenario: DeleteCollisionRetries

- **GIVEN** a file at version 1
- **WHEN** a delete reads the file and a racing writer publishes version 2 before the delete publishes
- **THEN** the delete retries and lands a tombstone as version 3

#### Scenario: RollbackKeepsFileIdentity

- **GIVEN** a rollback whose first attempt collides with a racing writer
- **WHEN** the retry finds that the path now holds a different file, or no file
- **THEN** the rollback raises ConflictError and publishes no version

#### Scenario: ConcurrentCreateBothSucceed

- **GIVEN** two writers that both find the path /new.txt free
- **WHEN** both write (or copy onto it) without expected_version
- **THEN** both succeed: one creates the file as version 1, the other lands as version 2 of the same file

#### Scenario: StalePublishDoesNotHideNewerVersion

- **GIVEN** a writer that read the file at version 2, after which versions 3 and 4 were published and GC reclaimed versions 2 and 3
- **WHEN** the writer publishes without expected_version
- **THEN** its version lands as 5 and is current, and version 4 stays in the history

#### Scenario: StaleCopyRollbackDeleteRetry

- **GIVEN** a copy onto the file, a rollback of it, or a delete of it, each having read version 2 as above
- **WHEN** the operation publishes
- **THEN** its version lands as 5 and is current, and version 4 stays in the history

#### Scenario: PublishCollisionRetriesExhausted

- **GIVEN** a racing writer that takes the next version number, or makes another version current, before every attempt
- **WHEN** a write, rollback, or delete runs without expected_version
- **THEN** after 5 attempts the operation raises VersionCollisionError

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

When a new entity type is introduced, the implementer SHALL evaluate whether a time-sortable ID would expose concrete or relative timing information to an external caller, and use UUID4 if so.

#### Scenario: PrincipalIdIsFullyRandom

- **GIVEN** a new principal is created
- **WHEN** the principal record is inspected
- **THEN** `principal.id` is a UUID4 string with no embedded timestamp, so that neither the creation time nor the relative creation order of two principals can be inferred from their IDs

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

A single trailing `"/"` is permitted on an argument that can name a directory (`ListDirectoryContents`), so that directory-style arguments forwarded by `Session` (e.g. `cd` always appends `"/"`) are accepted.
An argument that only ever names a file (the path of `read`, `write`, `stat`, `delete`, `versions`, and `rollback`, each path of `stat_many`, and the source and destination of `copy`) SHALL reject a trailing `"/"` with `ValueError` before any permission check or storage access, so no file's path ends in a slash.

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

#### Scenario: TrailingSlashFileArgRejected

- **GIVEN** a principal with write on `/`
- **WHEN** the principal writes to `/x/`
- **THEN** a `ValueError` is raised before any permission check or storage access, and no file exists at `/x/`

#### Scenario: AbsolutePathAccepted

- **GIVEN** a VFS instance
- **WHEN** any operation is called with a clean absolute path beginning with `"/"`
- **THEN** the operation proceeds normally (path is not rejected at the boundary)

### Requirement: TrashPrefix

Each namespace SHALL reserve the path prefix `/.trash/` for files displaced by a move (`MoveFile`).
A displaced file's trash path SHALL be `/.trash/<file_id>/<basename>`, so trash paths never collide, and the file SHALL record the path it owned before displacement.
Callers SHALL NOT be able to write, copy, or move a file into the trash prefix, or roll back a file in it, so a trash entry's content never changes; such requests SHALL be rejected with `ValueError` before any permission check or storage access.
The message SHALL say that the trash holds only deleted files and cannot be written to, and that a deleted file is edited by restoring it (moving it out of the trash) and editing it at the path it was restored to.
A directory-style move whose destination lies outside the trash prefix but would place a member inside it (a nested `.trash` moved to `/`) SHALL be rejected with the same `ValueError` after the source subtree is read and before any file changes path.
Permissions SHALL NOT be granted in the trash prefix (access-control `PermissionGranting`); a trash entry keeps the access of the path it held before displacement (access-control `InvisiblePruning`).
`vfs.execute` with a `cwd` in the trash prefix SHALL be rejected with `ValueError` before any permission check or storage access; the message SHALL say that code cannot run with the working directory in the trash, to change to a directory outside it first, and that deleted files can still be read by their trash paths.
The trash root `/.trash/` SHALL exist for every principal: a read permission check on it SHALL pass, and listing it SHALL return only the entries the principal may read.
`list` and `search` scoped outside the trash prefix SHALL NOT return trash entries; a `list` or `search` scoped to the trash prefix (or below it) SHALL return them, subject to `InvisiblePruning`.
A file in the trash prefix SHALL be readable, its versions queryable, and it SHALL be movable out of the trash prefix one file at a time (`MoveFile`).

#### Scenario: DirectWriteIntoTrashRejected

- **GIVEN** a principal with write on `/`
- **WHEN** the principal writes to `/.trash/anything.md`
- **THEN** `ValueError` is raised before any permission check or storage access, and its message reads "The trash holds only deleted files and cannot be written to.
  To edit a deleted file, restore it by moving it out of the trash, then edit it at the path you restored it to."

#### Scenario: MoveIntoTrashRejected

- **GIVEN** a live file at `/a.md`
- **WHEN** a principal moves it to `/.trash/x/a.md`
- **THEN** `ValueError` is raised and the file is unchanged

#### Scenario: RollbackInTrashRejected

- **GIVEN** a displaced file at `/.trash/<id>/b.md` with two versions and a principal with write on its former path
- **WHEN** the principal rolls it back to version 1
- **THEN** `ValueError` with the write-into-trash message is raised before any storage access, and the entry's content is unchanged

#### Scenario: ExecuteInTrashRejected

- **GIVEN** a principal with execute on `/`
- **WHEN** it calls `vfs.execute` with `cwd` set to `/.trash`, `/.trash/`, or `/.trash/<id>/`, or calls `session.execute` after `cd("/.trash/")`
- **THEN** `ValueError` is raised before any storage access, and its message reads "Code cannot run with the working directory in the trash.
  Change to a directory outside the trash first; deleted files can still be read by their trash paths."

#### Scenario: SubtreeMoveLandingMemberInTrashRejected

- **GIVEN** live files at `/x/.trash/f.md` and `/x/keep.md`
- **WHEN** a principal moves /x/ to /
- **THEN** `ValueError` is raised and no file has changed path

#### Scenario: TrashRootExistsForEveryPrincipal

- **GIVEN** an empty trash and a principal with no permissions
- **WHEN** the principal calls `cd("/.trash/")` and lists the children of `/.trash/`
- **THEN** the `cd` succeeds and the listing is empty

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

The system SHALL list the immediate children of a path prefix as one sequence of entries, each either a file directly under the prefix or a distinct child directory prefix beneath it.
Entries SHALL be ordered by name in byte order, as `LC_ALL=C ls` orders them, with files and child directories interleaved and a child directory ordered by its name without the trailing `/`; when a file and a child directory have the same name, the file SHALL come first.
`list_children` SHALL page per `CollectionPaging`.
Each page SHALL cost one metadata listing query whatever the depth of the subtree, and the entries returned to the caller SHALL be bounded by the page — the listing SHALL NOT transfer the subtree to the application to synthesize directory entries.
The database work for one page MAY grow with the number of entries under the prefix.
A child prefix SHALL appear only when at least one entry beneath it is visible to the principal (`InvisiblePruning`), and a file that is not visible SHALL NOT be returned.

#### Scenario: ChildListingDoesNotScanSubtree

- **GIVEN** a three-level tree under `/src/`
- **WHEN** a principal lists the children of `/src/`
- **THEN** the files directly under `/src/` and the distinct child prefixes are returned, and exactly one metadata listing query is issued

#### Scenario: ChildPrefixesFollowVisibility

- **GIVEN** a principal with read on `/`, no operations on `/private/`, and read on `/private/public/`, with files at `/a.txt`, `/private/hidden.txt`, and `/private/public/readable.txt`
- **WHEN** the principal lists the children of `/`
- **THEN** the entries are `/a.txt` and the child prefix `/private/` — the prefix appears because it holds a visible descendant, while `/private/hidden.txt` itself is not returned

#### Scenario: ChildrenInterleaveByName

- **GIVEN** files `/p/b.txt` and `/p/a.txt`, and files under `/p/a/` and `/p/c/`
- **WHEN** a principal lists the children of `/p/`
- **THEN** the entries are, in order, `/p/a/`, `/p/a.txt`, `/p/b.txt`, `/p/c/`

#### Scenario: ChildrenNameTieFileFirst

- **GIVEN** a file `/p/x` and a file `/p/x/y`, so `x` is both a file and a child directory of `/p/`
- **WHEN** a principal lists the children of `/p/`
- **THEN** the entries are the file `/p/x` followed by the child prefix `/p/x/`

#### Scenario: ChildrenUnicodeByteOrder

- **GIVEN** files `/p/é.txt`, `/p/z.txt`, and `/p/Z.txt` on the SQLite, Postgres, and MongoDB stores
- **WHEN** a principal lists the children of `/p/` on each store
- **THEN** each store returns `/p/Z.txt`, `/p/z.txt`, `/p/é.txt` in that order

#### Scenario: ChildrenPaged

- **GIVEN** 150 files directly under `/p/` and 100 child directories beneath it, and a page size of 100
- **WHEN** a principal lists the children of `/p/` and follows `next_cursor`
- **THEN** three pages of 100, 100, and 50 entries are returned in name order, every file and child prefix appears exactly once, and each page costs one metadata query

### Requirement: CollectionPaging

Every collection-returning operation — `list`, `list_children`, `versions`, and `search`, on `VFS` and on `Session` — SHALL accept `limit` and `cursor` and SHALL return a `Page` with the fields `items`, `next_cursor`, and `truncated_by`.
`limit` SHALL be a maximum: a page SHALL hold at most `limit` items.
A caller that supplies no `limit` SHALL get the operation's configured default page size, never the whole collection.
A `limit` below 1 or above the configured maximum SHALL be refused with `ValueError`.
`next_cursor` SHALL be `None` if and only if the page is the last page, and a page that is not the last SHALL hold at least one item.
The one exception is brute-force REGEX search (search `SearchResultPaging`): when its read budget ends the look-ahead, a page MAY carry a `next_cursor` whose following page is empty and last.
`truncated_by` SHALL name the ceiling that reduced the page below the caller's `limit` (execution `ResourceLimits.max_result_items`), and SHALL be `None` when no ceiling reduced it.
A cursor SHALL be opaque and SHALL NOT disclose a path the principal cannot read.
A cursor SHALL be accepted only by the operation that minted it, called with the same namespace, principal, and arguments other than `limit`; any other use SHALL be refused with `ValueError` naming the operation and the arguments the cursor was minted for.
A cursor SHALL NOT expire: it records a position in the operation's order, not a snapshot of the collection, so it stays valid across writes.
For an item whose visibility and position do not change during the paging, paging SHALL return that item exactly once across the sequence of pages.
An item created, removed, or moved during the paging MAY be returned or omitted; a moved item is a removal at its old position and a creation at its new one.

#### Scenario: LimitIsAMaximum

- **GIVEN** 7 visible files under `/data/`
- **WHEN** a principal lists `/data/` with `limit=10`
- **THEN** the page holds the 7 files and `next_cursor` is `None`

#### Scenario: DefaultPageSizeApplies

- **GIVEN** more visible files under `/data/` than the configured default page size
- **WHEN** a principal lists `/data/` without `limit`
- **THEN** the page holds exactly the default page size of files and `next_cursor` is not `None`

#### Scenario: LimitOutOfRangeRefused

- **GIVEN** any collection
- **WHEN** a principal calls `list`, `list_children`, `versions`, or `search` with `limit=0` or with a `limit` above the configured maximum
- **THEN** each call raises `ValueError`

#### Scenario: ExactMultipleHasNoEmptyFinalPage

- **GIVEN** exactly 200 visible files under `/data/`
- **WHEN** a principal lists `/data/` recursively with `limit=100` and follows `next_cursor`
- **THEN** the second page holds 100 files and its `next_cursor` is `None`; no third, empty page is returned

#### Scenario: CursorRefusedForOtherArguments

- **GIVEN** a `next_cursor` minted by `list("/data/", recursive=True)`
- **WHEN** it is passed to `list("/other/", recursive=True)`, to `list("/data/", recursive=False)`, to `list` in another namespace, or to `search`
- **THEN** each call raises `ValueError` naming `list` and the scope `/data/` the cursor was minted for

#### Scenario: CursorRefusedForOtherPrincipal

- **GIVEN** a `next_cursor` minted for principal A
- **WHEN** principal B passes it to the same operation with the same arguments
- **THEN** the call raises `ValueError`

#### Scenario: CursorSurvivesWrites

- **GIVEN** a `next_cursor` from the first page of a recursive listing of `/data/`, after which a file that sorts after the cursor position is written and an unrelated file is deleted
- **WHEN** the cursor is passed to the next call
- **THEN** the call succeeds, returns the remaining files in order, and every file that existed and stayed visible throughout appears exactly once across the pages

#### Scenario: CursorDoesNotDiscloseHiddenPath

- **GIVEN** a principal who may not read `/data/secret/`, and files under `/data/` and `/data/secret/`
- **WHEN** the principal pages `/data/` recursively and decodes each `next_cursor` it receives
- **THEN** no decoded cursor contains a path under `/data/secret/`

### Requirement: StatReportsCurrentSize

`VFS.stat` and `Session.stat` SHALL return a `FileStat`: the file record with every `FileMeta` field, plus `size`, the byte size of the content of the file's current version.
`FileStat` SHALL be a subtype of `FileMeta`, so a caller that accepts a file record accepts a `FileStat` unchanged.
For a tombstoned file, whose current version is its tombstone, `size` SHALL be 0.
`stat` SHALL NOT read the blob store (`LazyContentResolution`).
Listing entries (`list`, `list_children`) are file records without `size`; a caller that needs the sizes of listed files uses `stat_many` (`BatchedStat`).

#### Scenario: StatReportsLiveFileSize

- **GIVEN** a file whose current version holds 1,234 bytes
- **WHEN** a principal with read permission calls `stat` on it
- **THEN** the result has `size` 1,234, every other field equals the file record, and no blob store access occurs

#### Scenario: StatSizeFollowsCurrentVersion

- **GIVEN** a file whose version 1 holds 1,234 bytes and whose version 2 holds 10 bytes
- **WHEN** `stat` is called after version 2 is written, and again after a rollback to version 1
- **THEN** `size` is 10 after the write and 1,234 after the rollback

#### Scenario: StatSizeUnchangedByMove

- **GIVEN** a file at `/a.md` whose current version holds 1,234 bytes
- **WHEN** it is moved to `/b.md` and `stat("/b.md")` is called
- **THEN** `size` is 1,234

#### Scenario: StatTombstonedFileSizeZero

- **GIVEN** a file that was deleted, so its current version is a tombstone
- **WHEN** `stat` is called on its path
- **THEN** the result has `is_deleted` true and `size` 0

#### Scenario: StatResultIsAFileRecord

- **GIVEN** a caller that accepts only `FileMeta` values
- **WHEN** it receives the result of `stat`
- **THEN** the result is an instance of `FileMeta` and the caller works unchanged

### Requirement: BatchedStat

`VFS.stat_many` and `Session.stat_many` SHALL return a mapping from path to `FileStat` that holds, for each requested path, exactly what `stat` returns for that path (`StatReportsCurrentSize`).
A requested path for which `stat` would raise `NotFoundError` or `PermissionDeniedError` SHALL be absent from the mapping and SHALL NOT make the call fail, so the result reveals nothing about a path the principal cannot read (access-control `InvisiblePruning`).
`Session.stat_many` SHALL resolve each path through `cwd`, and its mapping SHALL be keyed by the resolved paths.
A call with more paths than the configured maximum page size (`VFSConfig.page_max`) SHALL be refused with `ValueError` before any storage access.
`stat_many` SHALL NOT read the blob store.
Each `stat_many` call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

#### Scenario: BatchedStatMatchesStat

- **GIVEN** three files the principal may read
- **WHEN** the principal calls `stat_many` with their three paths
- **THEN** the mapping holds three entries, each equal to what `stat` returns for that path, and no blob store access occurs

#### Scenario: BatchedStatOmitsHiddenAndMissing

- **GIVEN** a readable file `/a.md`, a file `/secret/b.md` the principal may not read, and no file at `/missing.md`
- **WHEN** the principal calls `stat_many(["/a.md", "/secret/b.md", "/missing.md"])`
- **THEN** the call succeeds and the mapping holds only `/a.md`, the same mapping it returns when `/secret/b.md` does not exist

#### Scenario: BatchedStatIncludesTombstonedFile

- **GIVEN** a readable live file `/a.md` and a readable tombstoned file `/gone.md`
- **WHEN** the principal calls `stat_many(["/a.md", "/gone.md"])`
- **THEN** the mapping holds both, and `/gone.md` has `is_deleted` true and `size` 0, as `stat` reports it

#### Scenario: SessionBatchedStatResolvesPaths

- **GIVEN** a `Session` whose `cwd` is `/w/`, and readable files `/w/a.txt` and `/b.txt`
- **WHEN** `session.stat_many(["a.txt", "../b.txt"])` is called
- **THEN** the mapping is keyed by `/w/a.txt` and `/b.txt`

#### Scenario: BatchedStatTooManyPathsRefused

- **GIVEN** `VFSConfig.page_max` of 100
- **WHEN** `stat_many` is called with 101 paths, and separately with 100 paths
- **THEN** the first call raises `ValueError` with no storage access, and the second succeeds

### Requirement: MoveRetriesRetryableTransactionError

When a move fails with `RetryableTransactionError` (storage `MetadataTransactions`), the VFS SHALL run the whole move again without caller action, within a bounded number of attempts, and SHALL raise `RetryableTransactionError` when the attempts run out.
A move that succeeds after a retry SHALL leave each file where one successful run of the move leaves it (`MoveFile`) and SHALL record exactly one move audit event.
The VFS SHALL retry a move on `RetryableTransactionError` only, and SHALL decide from the error type alone, so every store that raises `RetryableTransactionError` gets the retry, and a driver error that a store did not translate is not retried.

#### Scenario: ThirdPartyStoreGetsMoveRetry

- **GIVEN** a third-party metadata store whose move transaction raises `RetryableTransactionError` on the first attempt and succeeds on the second, and file F at `/a.md`
- **WHEN** a principal moves `/a.md` to `/b.md`
- **THEN** the move succeeds, F is at `/b.md` with its history, and exactly one move audit event is recorded

#### Scenario: MoveRetryAttemptsRunOut

- **GIVEN** a metadata store whose move transaction raises `RetryableTransactionError` on every attempt, and file F at `/a.md`
- **WHEN** a principal moves `/a.md` to `/b.md`
- **THEN** `RetryableTransactionError` is raised after the bounded number of attempts, F is at `/a.md`, and no move audit event is recorded

#### Scenario: UntranslatedDriverErrorNotRetried

- **GIVEN** a metadata store whose move transaction raises an error that carries the serialization-failure code `40001` but is not a `RetryableTransactionError`
- **WHEN** a principal moves a file
- **THEN** the move is attempted once and that error reaches the caller

### Requirement: PathLookup

`VFS.lookup` and `Session.lookup` SHALL report what is at `path` for the principal, without raising for absence: a `FileStat` when a live file is there, a `DirectoryEntry` when a directory is there, and `None` when nothing the principal may see is there, except where `stat`'s permission denial applies (below).
A directory is at `path` when a live file's path lies beneath `path` in directory form; directories have no records of their own.
A path without a trailing `/` SHALL report the file when a live file holds that path, and otherwise the directory when one is there; a path with a trailing `/` SHALL report only a directory.
A file result SHALL follow `stat`: the same `FileStat`, and `PermissionDeniedError` where `stat` raises it; where `stat` raises `NotFoundError`, including a trash path the principal may not use, `lookup` SHALL return `None`.
Where `stat` raises `PermissionDeniedError` for a path without a trailing `/`, whether or not a file holds the path, `lookup` SHALL report the directory when the principal may read one at that path, and otherwise SHALL raise that error rather than return `None`.
A deleted file, whose current version is a tombstone, SHALL be reported as nothing, as `list` omits it.
A directory SHALL be reported only when the principal may read at least one live file beneath it (access-control `InvisiblePruning`), so a directory that holds only files the principal may not read looks missing; the root `/` and the trash root `/.trash/` are directories for every principal (`TrashPrefix`).
A non-canonical path SHALL raise `ValueError` before any permission check or storage access.
`lookup` SHALL need no metadata store method beyond the required members of the `MetadataStore` protocol (storage `MetadataStoreProtocol`), and SHALL NOT read the blob store.

#### Scenario: LookupReportsFile

- **GIVEN** a file `/docs/a.md` whose current version holds 12 bytes, and a principal with read permission on `/docs/`
- **WHEN** the principal calls `lookup("/docs/a.md")`
- **THEN** the result is a `FileStat` equal to what `stat("/docs/a.md")` returns, with `size` 12

#### Scenario: LookupReportsDirectory

- **GIVEN** the file above
- **WHEN** the principal calls `lookup("/docs")` and `lookup("/docs/")`
- **THEN** each result is a `DirectoryEntry` with path `/docs/`

#### Scenario: LookupReportsNothing

- **GIVEN** no file at or beneath `/missing`, and a principal with read permission on `/`
- **WHEN** the principal calls `lookup("/missing")`
- **THEN** the result is `None` and no error is raised

#### Scenario: LookupDeletedFileIsNothing

- **GIVEN** a file `/d/x.txt` that was deleted, and no other file beneath `/d/`
- **WHEN** a principal with read permission calls `lookup("/d/x.txt")` and `lookup("/d/")`
- **THEN** both results are `None`

#### Scenario: LookupDeniedFileRaises

- **GIVEN** a file `/secret/a.md` and a principal with read permission on `/` and a rule on `/secret/` that holds no operations
- **WHEN** the principal calls `lookup("/secret/a.md")`
- **THEN** it raises `PermissionDeniedError`, as `stat` does

#### Scenario: LookupHiddenDirectoryIsNothing

- **GIVEN** the principal and file above, and no other file beneath `/secret/`
- **WHEN** the principal calls `lookup("/secret/")`
- **THEN** the result is `None`, the same as for a directory that does not exist

#### Scenario: LookupDeniedPathWithReadableDirectory

- **GIVEN** a file `/proj/a.txt`, and a principal whose only rule grants read on `/proj/`
- **WHEN** the principal calls `lookup("/proj")` and `lookup("/elsewhere")`
- **THEN** `lookup("/proj")` is a `DirectoryEntry` with path `/proj/`, and `lookup("/elsewhere")` raises `PermissionDeniedError`, as `stat` does

#### Scenario: LookupHiddenTrashEntryIsNothing

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, and the principal above
- **WHEN** the principal calls `lookup` on `/.trash/<id>/plan.md`, on `/.trash/<id>/`, and on a trash path that does not exist
- **THEN** every result is `None`, and `lookup("/.trash/")` is a `DirectoryEntry`

#### Scenario: LookupFileWinsWithoutSlash

- **GIVEN** a file at `/a` and a file at `/a/b`
- **WHEN** a principal with read permission calls `lookup("/a")` and `lookup("/a/")`
- **THEN** `lookup("/a")` is the `FileStat` of `/a` and `lookup("/a/")` is a `DirectoryEntry` with path `/a/`

#### Scenario: LookupSlashMeansDirectory

- **GIVEN** a file at `/b` and nothing beneath `/b/`
- **WHEN** a principal with read permission calls `lookup("/b/")`
- **THEN** the result is `None`

#### Scenario: LookupRootIsADirectory

- **GIVEN** a namespace that holds no live file
- **WHEN** a principal calls `lookup("/")`
- **THEN** the result is a `DirectoryEntry` with path `/`

#### Scenario: LookupNonCanonicalPathRefused

- **GIVEN** any principal and namespace
- **WHEN** a principal calls `lookup("/docs/../a.md")`
- **THEN** `ValueError` is raised before any permission check or storage access

### Requirement: KeywordOnlyArguments

A function or method of the public surface of the `vfs` package SHALL accept at most one argument by position, for its first parameter; every other parameter SHALL be keyword-only, so a caller names every value after the first.
The public surface is every function, method, and class constructor that the `vfs` package exports, and every method of the protocols that third-party stores and providers implement: `MetadataStore`, `BlobStore`, and `NativeTextSearch` (storage `MetadataStoreProtocol`, `BlobStoreProtocol`; search `NativeTextSearchCapability`), `ExecutionProvider` (execution `ExecutionProtocol`), and the FS-port (execution `FsPortContract`).
A `VFS` method that a `Session` method mirrors (session `SessionProxiesVFS`) SHALL take by position the same parameter as the `Session` method, if any, and SHALL take `namespace_id` and `principal_id` by keyword, so the two calls have the same form.
`copy` and `move` on `VFS` and `Session` SHALL take both `src` and `dst` by keyword.
Every method of a protocol that stores and providers implement SHALL take every parameter by keyword.
The injected verbs that sandboxed code calls (execution `ShellOperationsLayer`) are outside this rule: each keeps the positional arguments of the shell command it replicates.

#### Scenario: LeadingArgumentByPosition

- **GIVEN** a `Session` whose principal may write `/a.md`
- **WHEN** the principal calls `session.write("/a.md", data=b"text")`
- **THEN** the call writes a new version of `/a.md`

#### Scenario: PositionalOptionalArgumentRefused

- **GIVEN** a `Session` whose principal may read `/a.md`, which has two versions
- **WHEN** the principal calls `session.read("/a.md", 1)` with the optional `version_number` passed positionally
- **THEN** the call raises `TypeError` and reads nothing

#### Scenario: SecondArgumentRefusedByPosition

- **GIVEN** a VFS and a principal with read and write permission on `/`, and a file `/a.md`
- **WHEN** the principal calls `vfs.move("/a.md", "/b.md", namespace_id=namespace_id, principal_id=principal_id)` with the destination positional
- **THEN** the call raises `TypeError`, `/a.md` is unchanged, nothing is at `/b.md`, and no audit event is recorded

#### Scenario: VfsAndSessionShareLeadingArgument

- **GIVEN** a `Session` over a VFS, and a file `/a.md` that the session's principal may read
- **WHEN** the principal calls `vfs.read("/a.md", namespace_id=namespace_id, principal_id=principal_id)` and `session.read("/a.md")`
- **THEN** both calls return the same content

#### Scenario: NamespaceRefusedByPosition

- **GIVEN** a VFS and a principal with read permission on `/a.md`
- **WHEN** the principal calls `vfs.read(namespace_id, "/a.md", principal_id=principal_id)` with the namespace first and positional
- **THEN** the call raises `TypeError` and reads nothing

#### Scenario: ConstructorArgumentsByName

- **GIVEN** a VFS, a namespace, and a principal
- **WHEN** `Session(vfs, namespace_id, principal_id)` is called with three positional arguments, and then `Session(vfs, namespace_id=namespace_id, principal_id=principal_id)` is called
- **THEN** the first call raises `TypeError`, and the second returns a session whose `cwd` is `/`

### Requirement: PathOperationsTargetPathAtPublish

An operation that names only a path (`write`, `copy` for its destination, `delete`) SHALL act on the file that owns that path at the moment its version is published.
When no file owns the path, `write` and `copy` create a new file, and `delete` raises `NotFoundError` (`OptimisticConcurrency`).
A version SHALL NOT be published onto a file that no longer owns the named path; when a concurrent move has changed the owner between resolution and publish, the operation SHALL re-resolve the path and retry under `OptimisticConcurrency`.
An operation that names a version (`rollback`) is anchored to the file identity that holds that version, as `OptimisticConcurrency` states.

#### Scenario: WriteAfterConcurrentMoveLandsAtNamedPath

- **GIVEN** file F at `/a.md`, and a write to `/a.md` that resolved F before a concurrent move of F to `/b.md` published
- **WHEN** the write publishes
- **THEN** F at `/b.md` is unchanged, and a new file owns `/a.md` at version 1 with the written content

#### Scenario: WriteDoesNotFollowFileIntoTrash

- **GIVEN** file G at `/b.md`, and a write to `/b.md` that resolved G before a concurrent `replace` move displaced G to the trash prefix
- **WHEN** the write publishes
- **THEN** G in the trash is unchanged, and the content lands on the file that now owns `/b.md`

#### Scenario: WriteAfterMoveOntoNewOwner

- **GIVEN** file F at `/a.md`, and a write to `/a.md` that resolved F before a concurrent move placed file H at `/a.md` (F moved away first)
- **WHEN** the write publishes
- **THEN** the content is a new version of H, and F is unchanged

#### Scenario: ExpectedVersionWriteAfterMoveConflicts

- **GIVEN** file F at `/a.md` at version 1, and a write or copy onto `/a.md` with `expected_version=1` that resolved F before a concurrent move of F to `/b.md` published
- **WHEN** the write or copy publishes
- **THEN** ConflictError is raised, no file holds `/a.md`, and F at `/b.md` stays at version 1

### Requirement: PathRefusedErrorClass

A call whose paths are well-formed, but which the VFS refuses because of where a path lies or what it names, SHALL raise `PathRefusedError`.
Examples are a write into the trash prefix, a `cwd` in the trash prefix, a move of a directory into itself, a file argument that ends in `/`, and a search scope that names a file.
`PathRefusedError` SHALL be a subclass of both `VFSError` and `ValueError`, and the `vfs` package SHALL export it, so a caller can catch a refusal as either.
A malformed path or argument SHALL raise a `ValueError` that is not a `VFSError`.

#### Scenario: RefusalIsVfsErrorAndValueError

- **GIVEN** a principal with write on `/`
- **WHEN** the principal writes to `/.trash/a.md`
- **THEN** the call raises `vfs.PathRefusedError`, and the error is an instance of both `VFSError` and `ValueError`

#### Scenario: MalformedPathIsNotRefusal

- **GIVEN** a principal with read on `/`
- **WHEN** the principal reads `/a/../b.md`
- **THEN** the call raises a `ValueError` that is neither a `PathRefusedError` nor a `VFSError`
