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
