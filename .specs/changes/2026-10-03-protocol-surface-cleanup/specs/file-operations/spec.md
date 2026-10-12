# Delta for File Operations

## ADDED Requirements

### Requirement: StatReportsCurrentSize

`VFS.stat` and `Session.stat` SHALL return a `FileStat`: the file record with every `FileMeta` field, plus `size`, the byte size of the content of the file's current version.
`FileStat` SHALL be a subtype of `FileMeta`, so a caller that accepts a file record accepts a `FileStat` unchanged.
For a tombstoned file, whose current version is its tombstone, `size` SHALL be 0.
`stat` SHALL NOT read the blob store (`LazyContentResolution`).
Listing entries (`list`, `list_children`) are file records without `size`; a caller that needs the sizes of listed files uses `stat_many` (`BatchedStat`).

Serves: sandbox-calls-are-governed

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

`VFS.stat_many(namespace_id, paths, *, principal_id)` and `Session.stat_many(paths)` SHALL return a mapping from path to `FileStat` that holds, for each requested path, exactly what `stat` returns for that path (`StatReportsCurrentSize`).
A requested path for which `stat` would raise `NotFoundError` or `PermissionDeniedError` SHALL be absent from the mapping and SHALL NOT make the call fail, so the result reveals nothing about a path the principal cannot read (access-control `InvisiblePruning`).
`Session.stat_many` SHALL resolve each path through `cwd`, and its mapping SHALL be keyed by the resolved paths.
A call with more paths than the configured maximum page size (`VFSConfig.page_max`) SHALL be refused with `ValueError` before any storage access.
`stat_many` SHALL NOT read the blob store.
Each `stat_many` call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

Serves: sandbox-calls-are-governed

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

Serves: backend-works-on-first-run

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

`VFS.lookup(namespace_id, path, *, principal_id)` and `Session.lookup(path)` SHALL report what is at `path` for the principal, without raising for absence: a `FileStat` when a live file is there, a `DirectoryEntry` when a directory is there, and `None` when nothing the principal may see is there, except where `stat`'s permission denial applies (below).
A directory is at `path` when a live file's path lies beneath `path` in directory form; directories have no records of their own.
A path without a trailing `/` SHALL report the file when a live file holds that path, and otherwise the directory when one is there; a path with a trailing `/` SHALL report only a directory.
A file result SHALL follow `stat`: the same `FileStat`, and `PermissionDeniedError` where `stat` raises it; where `stat` raises `NotFoundError`, including a trash path the principal may not use, `lookup` SHALL return `None`.
Where `stat` raises `PermissionDeniedError` for a path without a trailing `/`, whether or not a file holds the path, `lookup` SHALL report the directory when the principal may read one at that path, and otherwise SHALL raise that error rather than return `None`.
A deleted file, whose current version is a tombstone, SHALL be reported as nothing, as `list` omits it.
A directory SHALL be reported only when the principal may read at least one live file beneath it (access-control `InvisiblePruning`), so a directory that holds only files the principal may not read looks missing; the root `/` and the trash root `/.trash/` are directories for every principal (`TrashPrefix`).
A non-canonical path SHALL raise `ValueError` before any permission check or storage access.
`lookup` SHALL need no metadata store method beyond the required members of the `MetadataStore` protocol (storage `MetadataStoreProtocol`), and SHALL NOT read the blob store.

Serves: sandbox-calls-are-governed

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

Only the leading identity arguments of a public `VFS` or `Session` method SHALL be positional: the arguments that name what the method acts on, such as the namespace, the path or the source and destination paths, the content to write, the version to roll back to, the code to run, or the search query.
An optional argument, and an argument that a caller can exchange with an adjacent argument without an error, SHALL be keyword-only.

Serves: examples-run-as-written

#### Scenario: PositionalOptionalArgumentRefused

- **GIVEN** a VFS and a principal with read permission on `/a.md`
- **WHEN** the principal calls `vfs.read(namespace_id, "/a.md", principal_id)` with `principal_id` passed positionally
- **THEN** the call raises `TypeError` and reads nothing

#### Scenario: PositionalGrantRefused

- **GIVEN** an admin of a namespace
- **WHEN** the admin calls `vfs.grant(admin_id, agent_id, namespace_id, "/", {"read"})` with every argument positional
- **THEN** the call raises `TypeError` and writes no permission rule

## MODIFIED Requirements

### Requirement: TrashPrefix

> Previously: the trash root existed only for a principal that could read an entry in it, the refusal of a write into the trash named the reserved prefix without saying how to edit a deleted file, a trash entry could be rolled back in place, and `vfs.execute` with a `cwd` in the trash raised `NotFoundError`.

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

Serves: grants-mean-what-they-say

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
