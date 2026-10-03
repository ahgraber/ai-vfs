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
