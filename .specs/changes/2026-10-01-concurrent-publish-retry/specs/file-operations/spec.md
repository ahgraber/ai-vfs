# Delta for File Operations

## MODIFIED Requirements

### Requirement: OptimisticConcurrency

> Previously: the collision retry was specified for `write` only; `rollback` and `delete` raised `VersionCollisionError` when a racing writer took the next version number.

Serves: recoverable-under-contention

The system SHALL support optimistic concurrency via an optional `expected_version` parameter on write.
When provided, the write SHALL fail with `ConflictError` if the file's current version does not match.

> **Rationale:** Optimistic CAS via version stamps keeps writes coordination-free (no
> locks, no coordination layer); the pattern is borrowed from turbopuffer's S3
> conditional-write approach.

When `expected_version` is **not** provided (last-writer-wins), two concurrent writers reading the same current version N and both attempting to write version N+1 SHALL both ultimately succeed, producing versions N+1 and N+2 respectively, because the VFS retries the read-compute-put loop on a version-number collision (`VersionCollisionError`), bounded at 5 attempts.
The same retry SHALL apply to every operation that publishes a new version without `expected_version`: `write`, `copy`, `rollback`, and `delete`.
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

#### Scenario: PublishCollisionRetriesExhausted

- **GIVEN** a racing writer that takes the next version number before every attempt
- **WHEN** a write, rollback, or delete runs without expected_version
- **THEN** after 5 attempts the operation raises VersionCollisionError
