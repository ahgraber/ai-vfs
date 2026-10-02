# Delta for File Operations

## MODIFIED Requirements

### Requirement: OptimisticConcurrency

> Previously: the collision retry was specified for `write` only; `rollback` and `delete` raised `VersionCollisionError` when a racing writer took the next version number; and a publish without `expected_version` moved the current version unconditionally, so a stale writer reusing a reclaimed version number replaced a newer current version; and the second of two writers creating the same new path failed with DestinationExistsError.

Serves: recoverable-under-contention, no-silent-overwrite-of-newer-work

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
