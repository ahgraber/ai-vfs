# Delta for Storage

## MODIFIED Requirements

### Requirement: MetadataTransactions

> Previously: a non-normative note said the relational exemplars commit or roll back a transaction's writes as one unit; no requirement stated what a transactional store guarantees or which stores are transactional.

The MetadataStore protocol SHALL include an optional `transaction()` async context manager for atomic multi-step operations.

A metadata store is **transactional** when it gives every `transaction()` block two guarantees, and a transactional store SHALL give both:

- **Atomicity:** the writes made inside the block SHALL all commit when the block exits normally, and none SHALL be visible when it raises.
- **No lost update:** for every record the block locked for update or changed with a conditional write (one that applies only while the record holds the state the block read), the block SHALL NOT commit a write based on a state of that record that another writer committed after the block read it; the other writer waits until the block ends, the conditional write fails with `ConflictError`, or the block fails with `RetryableTransactionError`.

A store that is not transactional makes neither guarantee, and its `transaction()` MAY run the block without a database transaction.

When a transaction, or a lock taken inside a transaction, fails because of a serialization failure, a deadlock, or a write over a read that the database reports as stale — a failure that a new attempt of the whole transaction can resolve — the store SHALL raise `RetryableTransactionError`, a subclass of `ConflictError`, and SHALL NOT let the driver's error reach the caller.
A store SHALL NOT raise `RetryableTransactionError` for any other failure.
`RetryableTransactionError` is the only signal from which a caller decides to retry a transaction (file-operations `MoveRetriesRetryableTransactionError`).

**Contract floor (weakest common denominator).**
Being transactional is not part of the protocol contract.
The SQLite and PostgreSQL stores are transactional.
The MongoDB store is not, on any deployment: its `transaction()` runs the block without a database transaction.
Callers performing multi-document mutations on a store that is not transactional SHALL NOT rely on `transaction()` rollback for non-destructiveness; they SHALL order writes so partial failure is non-destructive (see file-operations `MoveFile`).

> **Pre-implementation gate (document family):** before implementing or certifying a document-store adapter, verify the target deployment's actual transaction support, Mongo wire-protocol version, and indexing/throughput behavior (e.g. Cosmos RU limits and required field indexes) against current vendor documentation — the Mongo-wire compatibility surface differs across MongoDB replica sets and Cosmos tiers.

Serves: know-what-a-store-guarantees

#### Scenario: TransactionRollbackOnError

- **GIVEN** a transaction is active on a transactional store (SQLite or PostgreSQL)
- **WHEN** an exception occurs during the transaction
- **THEN** all operations within the transaction are rolled back

#### Scenario: SecondSqliteWriterWaits

- **GIVEN** two SQLite stores over one database file, and a transaction on the first that has read file F
- **WHEN** the second store changes F while that transaction is open, and the transaction then changes F
- **THEN** the second store's change waits until the transaction ends, so the transaction's change is based on the F it read, and both changes commit in that order

#### Scenario: LockedPostgresRecordWaits

- **GIVEN** a PostgreSQL transaction that has locked file F for update
- **WHEN** another writer changes F while that transaction is open
- **THEN** the other writer's change waits until the transaction ends

#### Scenario: SerializationFailureTranslated

- **GIVEN** two concurrent Postgres transactions that conflict so that the database aborts one of them with a serialization failure
- **WHEN** the aborted transaction ends
- **THEN** the store raises `RetryableTransactionError`, which is a `ConflictError`, and the driver's error does not reach the caller

#### Scenario: DeadlockTranslated

- **GIVEN** two concurrent Postgres transactions that lock the same two files in opposite order, so that the database aborts one of them as a deadlock
- **WHEN** the aborted transaction ends
- **THEN** the store raises `RetryableTransactionError`, and the driver's error does not reach the caller

#### Scenario: OtherFailureNotRetryable

- **GIVEN** a transaction on a SQLite, Postgres, or MongoDB store that fails because a rename targets a path that another file owns
- **WHEN** the transaction ends
- **THEN** the store raises `DestinationExistsError`, not `RetryableTransactionError`

### Requirement: MetadataCASSemantics

> Previously: a displacement to the trash prefix carried no condition; it moved the file wherever it was and whatever its state.
> A rename applied to a deleted file as to a live one.

The MetadataStore SHALL implement compare-and-swap semantics for version mutations.
When a call supplies an expected version, every adapter SHALL advance the file's current-version pointer only while the file's stored version number equals it, as one atomic step, and SHALL raise `ConflictError` otherwise.

> **In the contract floor:** unlike multi-document transactions, **single-document CAS is part of the floor** — every adapter in both families provides it. It is the coordination primitive the VFS relies on (CAS writes plus destination-before-source ordering) precisely because multi-document atomicity is not guaranteed.

When two concurrent writers both attempt to insert the same `version_number` without an `expected_version` (no-CAS write), the store SHALL translate the resulting unique-constraint violation (`IntegrityError` for SQL, `DuplicateKeyError` for MongoDB) into a `VersionCollisionError` — distinct from `ConflictError`.
The VFS layer retries on `VersionCollisionError`; `ConflictError` from a CAS mismatch continues to propagate un-retried.

A rename SHALL be a compare-and-swap on the file's path and live state: it SHALL succeed only while the file's current path equals the source path the caller observed and the file is not deleted, and SHALL fail with `ConflictError` otherwise.
A deleted file leaves the trash prefix only through a restore (file-operations `RestoreFromTrash`), which does not require a live file.
A rename whose destination path is owned by another file SHALL fail with `DestinationExistsError`, distinct from `ConflictError`, unless the caller displaces the occupant (file-operations `MoveFile`).

A displacement to the trash prefix SHALL be a compare-and-swap on the occupant: it SHALL succeed only while the file's path and its deleted-or-live state equal what the caller observed, and SHALL fail with `ConflictError` otherwise, changing nothing.
Every adapter in both families SHALL apply this condition, so a caller that decided to displace a tombstoned occupant never displaces a file another writer revived or moved after the caller read it.

Serves: know-what-a-store-guarantees

#### Scenario: CASConflictDetected

- **GIVEN** a file at version 5
- **WHEN** put_version is called with expected_version=3
- **THEN** a ConflictError is raised

#### Scenario: MongoCASConflict

- **GIVEN** a file at version 5 in MongoMetadataStore
- **WHEN** put_version is called with expected_version=3
- **THEN** a ConflictError is raised and the file stays at version 5

#### Scenario: NoCASVersionCollision

- **GIVEN** a file at version N
- **WHEN** two concurrent writers both call put_version with version_number=N+1 and no expected_version
- **THEN** the losing writer receives VersionCollisionError (not IntegrityError or DuplicateKeyError)

#### Scenario: RenameCASOnSourcePath

- **GIVEN** file F at `/a.md`, and a concurrent rename has already moved F to `/c.md`
- **WHEN** a rename of F from `/a.md` to `/b.md` is attempted
- **THEN** ConflictError is raised and F remains at `/c.md`

#### Scenario: RenameRefusesDeletedFile

- **GIVEN** a deleted file F at `/a.md`, observed by a caller as live before another writer deleted it
- **WHEN** a rename of F from `/a.md` to `/b.md` is attempted
- **THEN** ConflictError is raised and F stays deleted at `/a.md`

#### Scenario: RenameOntoOwnedPathIsDistinctError

- **GIVEN** file F at `/a.md` and a live file G at `/b.md`
- **WHEN** a rename of F to `/b.md` is attempted without displacement
- **THEN** DestinationExistsError is raised, not ConflictError, and both files are unchanged

#### Scenario: DisplacementCASOnPathAndState

- **GIVEN** a tombstoned file G at `/b.md`, observed by a caller at `/b.md` as tombstoned, after which another writer published a new version of G
- **WHEN** the caller displaces G to the trash prefix, expecting `/b.md` and the tombstoned state
- **THEN** ConflictError is raised and G stays live at `/b.md`

#### Scenario: DisplacementCASOnMovedOccupant

- **GIVEN** file G observed at `/b.md`, after which a rename moved G to `/c.md`
- **WHEN** the caller displaces G to the trash prefix, expecting `/b.md`
- **THEN** ConflictError is raised and G stays at `/c.md`

## ADDED Requirements

### Requirement: PublishConditionedOnPathOwnership

A version publish SHALL accept the path the caller resolved and SHALL advance the file's current-version pointer only while the file still owns that path, in the same compare-and-swap as the version-number condition (`MetadataCASSemantics`).
A path mismatch SHALL be reported as `VersionCollisionError`, so the VFS retry loop re-resolves the path; no version row SHALL be left behind.

Serves: know-what-a-store-guarantees

#### Scenario: PathMismatchRejectsPublish

- **GIVEN** file F resolved at `/a.md` at version 2, then renamed to `/b.md`
- **WHEN** a version is published for F with observed version 2 and observed path `/a.md`
- **THEN** `VersionCollisionError` is raised, F stays at version 2, and no version row exists for the attempt

#### Scenario: MongoPathMismatchRejectsPublish

- **GIVEN** the same state in a MongoMetadataStore
- **WHEN** the same publish is attempted
- **THEN** `VersionCollisionError` is raised and no version document remains
