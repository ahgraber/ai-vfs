# Design: Transactional-store guarantees, and SQLite transactions that include their reads

## Context

- Every SQL store call runs inside one engine transaction (`SQLMetadataStore._operation`), and `transaction()` binds that transaction to the calling task so the calls inside the block share it.
  The VFS opens one SQLite connection (the resolver sets `pool_size=1`), so one VFS never runs two SQLite transactions at once; the exposure is two VFS instances or processes on one SQLite file.
- The SQLite database runs in WAL mode (`PRAGMA journal_mode=WAL` at initialize).
  Python's `sqlite3` legacy transaction handling, which aiosqlite inherits, sends `BEGIN` only before the first INSERT, UPDATE, DELETE, or REPLACE, so a block's reads before its first write run outside any transaction.
- PostgreSQL runs at READ COMMITTED.
  A move reads its rows, locks them with `lock_files_for_update` (`SELECT ... FOR UPDATE`), and then writes: a single-file move reads the source again after the lock; a subtree move renames by prefix, which acts on the rows under the prefix when the rename runs, and the unique key on `(namespace_id, path)` refuses a destination another writer took.
- The MongoDB store's `transaction()` runs the block without a session on every deployment (its docstring says so).
- `SQLMetadataStore._operation` turns a driver error that `_is_retryable` accepts into `RetryableTransactionError`; the SQLite store does not override `_is_retryable`, so it accepts nothing today.
- protocol-surface-cleanup decided that only `move` retries `RetryableTransactionError` (decided with the user on 2026-10-09), and that a SQLite busy error after `busy_timeout` is a timeout, not a conflict a retry resolves.
- An outside review on 2026-10-14 checked this design against the SQLite, SQLAlchemy, and PostgreSQL documentation; its recommendations are the source of `ImmediateBeginForWriters` and the scope of `NoLostUpdateOnLockedOrConditionalRecords`.

## Decisions

### Decision: ImmediateBeginForWriters

**Chosen:** the SQLite store installs two engine event hooks on its sync engine.
On connect, the hook sets the driver connection's `isolation_level` to `None`, so the driver sends no `BEGIN` of its own, and sets `PRAGMA busy_timeout`.
On begin, the hook sends `BEGIN IMMEDIATE`, unless the current store call is marked read-only, in which case it sends `BEGIN` (deferred).
`transaction()` blocks are never read-only.
A store method marks itself read-only through a flag on `_operation`; the flag reaches the begin hook as an execution option on the new connection, which the hook receives.
The connect hook also sets WAL mode, because SQLite refuses to change the journal mode inside the transaction that the begin hook opens.
Every store method that writes keeps the default.

**Rationale:**

- A deferred `BEGIN` takes a read snapshot at its first statement; when another connection commits before the transaction's first write, that write fails at once with `SQLITE_BUSY_SNAPSHOT`, because SQLite does not invoke the busy handler on that upgrade.
  Every contended write would fail and depend on a retry.
- `BEGIN IMMEDIATE` takes the write lock before the first read, so a second writer waits up to `busy_timeout` and then reads the committed state, as a second writer on a locked PostgreSQL row does.
  SQLite allows one writer at a time in any mode, so this costs no write concurrency.
- In WAL mode a writer does not block readers, so read-only calls with a deferred `BEGIN` do not wait for writers.
- Writer is the default, so a new store method that forgets the mark is slower, never unsafe.

**Alternatives:**

- Deferred `BEGIN` for every call, with `SQLITE_BUSY_SNAPSHOT` retried: the first draft of this change; every contended write fails, and only `move` retries.
- `BEGIN IMMEDIATE` for every call: read-only calls would take the write lock and wait behind writers.
- `BEGIN EXCLUSIVE`: in WAL mode it behaves as `IMMEDIATE`, so it adds nothing.

### Decision: StaleReadIsRetryable

**Chosen:** the SQLite store's `_is_retryable` accepts the driver error whose extended code (`sqlite_errorcode`) is `SQLITE_BUSY_SNAPSHOT` (517).
It does not accept `SQLITE_BUSY` (5): a writer that waits past `busy_timeout` gets the driver's error, as today.

**Rationale:** with writers opened immediate, 517 arises only when a call marked read-only writes, a defect the backstop turns into a retryable error instead of a raw driver error.
The 2026-10-09 decision on `SQLITE_BUSY` stands: retrying a call that waited out the timeout waits again.

**Alternatives:**

- Accept `SQLITE_BUSY` too: reverses the 2026-10-09 decision without a case that a retry resolves.
- Match on the message text: breaks across SQLite versions; the extended code is stable.

### Decision: TransactionalByDefinitionNotByQuery

**Chosen:** storage `MetadataTransactions` defines a transactional store by its two guarantees and names the transactional stores (SQLite, PostgreSQL); it adds no protocol member to ask (decided with the user on 2026-10-14).

**Rationale:** the protocol declares only methods the library calls (storage `MetadataStoreProtocol`), and nothing calls such a member before operation-journal's co-write, which adds it.

**Alternatives:**

- A `transactional()` protocol member now: a member third-party stores must implement before any caller uses it.
- A member a store may omit, found with `getattr`: breaks the rule that a protocol declares exactly what callers use, and differs from `native_text_search()`, which every store declares.

### Decision: NoLostUpdateOnLockedOrConditionalRecords

**Chosen:** the no-lost-update guarantee covers each record a block locked for update or changed with a conditional write (decided with the user on 2026-10-14).

**Rationale:** at READ COMMITTED, PostgreSQL does not protect a record a transaction read without a lock and then wrote unconditionally; the guarantee names what both stores protect.
On SQLite a writing block holds the write lock from its start, which protects every record.
A record that did not exist when a block read, such as a file created under a directory while the directory moves, is not covered; the outcome equals running the create after the move, so no change is lost.

**Alternatives:**

- Every read: needs PostgreSQL at REPEATABLE READ or SERIALIZABLE, with a retry around every transaction.

### Decision: TransactionsThatReadBeforeTheyWrite

**Chosen:** the transactions that read before they write, and what protects each, are listed here and checked by the tasks.

| Transaction                                     | Reads                                                        | Protection on PostgreSQL                                                                                                | Protection on SQLite                      |
| ----------------------------------------------- | ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------- |
| `move`, single file                             | source and destination records                               | locks both and decides from the locked records; locks an occupant that appears after the lock; displaces conditionally  | write lock from `BEGIN IMMEDIATE`         |
| `move`, subtree                                 | the records under the source prefix, the destination records | locks them and decides from the locked records; the prefix rename and the unique path key handle rows that appear later | write lock from `BEGIN IMMEDIATE`         |
| publish (`write`, `copy`, `rollback`, `delete`) | the file's current version                                   | compare-and-swap on the current-version pointer (`MetadataCASSemantics`)                                                | write lock, and the same compare-and-swap |

The other `transaction()` blocks (namespace and principal creation, the GC fence, and text indexing) start with a write or a conditional update.
Checking the table against the code found the races in `RaceAudit`.

### Decision: RaceAudit

**Chosen:** checking the table in `TransactionsThatReadBeforeTheyWrite` against the code found races beyond it; this change fixes each one except the index-profile lost update (decided with the user on 2026-10-21).
Two reviews audited every read-before-write sequence, one from a PostgreSQL view and one from a SQLite view, reproduced the main races, and agreed the fixes below in a second round.

| Race                                                                                                                                       | Stores                                         | Outcome                                                            | Fix                                            |
| ------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------- | ------------------------------------------------------------------ | ---------------------------------------------- |
| A subtree move reads an occupant as tombstoned; another writer revives it; the move locks it and displaces the live file without `replace` | PostgreSQL, MongoDB (reproduced on PostgreSQL) | `MoveFile` rule broken; the file and its history stay in the trash | `DecideFromLockedRowsAndDisplaceConditionally` |
| A move displaces an occupant that left the destination, or one it never locked                                                             | PostgreSQL, MongoDB                            | a file that was not at the destination goes to the trash           | `DecideFromLockedRowsAndDisplaceConditionally` |
| A move renames a source another writer deleted, or finds no source and fails with `IndexError`                                             | PostgreSQL, MongoDB                            | wrong outcome or wrong error                                       | `DecideFromLockedRowsAndDisplaceConditionally` |
| Tier GC reads a file's current version, a writer publishes a newer version in a window that already has a survivor, and GC deletes it      | all three (reproduced on SQLite)               | the file points at a deleted version: lost data                    | `GcKeepsCurrentAndNewestContent`               |
| MongoDB inserts a version before its pointer compare-and-swap; GC can delete the version the pointer still names                           | MongoDB                                        | lost data                                                          | `GcKeepsCurrentAndNewestContent`               |
| Two bootstrap calls on a namespace with no admin both pass the check                                                                       | all three                                      | two first admins                                                   | `SingleUseBootstrapClaim`                      |
| A publish resolved a file before a concurrent move and lands on it at its new path                                                         | all three (reproduced on SQLite)               | the content lands in the trash, not at the named path              | `PublishConditionedOnPath`                     |
| Two index-profile changes read and overwrite the profile                                                                                   | all three                                      | an accepted profile is dropped; a reindex recovers                 | not fixed; operator-only                       |

`BEGIN IMMEDIATE` closes every race inside a `transaction()` block on SQLite; the GC, bootstrap, and publish races span more than one transaction, so they occur on SQLite too.

### Decision: DecideFromLockedRowsAndDisplaceConditionally

**Chosen:** a move takes every decision about its source and occupants from the records `lock_files_for_update` returns, and `displace_to_trash` takes the path and deleted-or-live state the move observed and applies only while the occupant still has both (decided with the user on 2026-10-21).
A locked record whose path is no longer the destination is not an occupant.
After the lock, the move reads the source path again; when another file now holds it, the move locks that file and moves it, as a move that ran after the other writer would (decided with the user on 2026-10-21).
After the first lock, a move reads its paths again: a single-file move reads the source and destination, and a directory move lists the directory and reads every destination.
It locks each file that holds one of those paths and that it has not locked yet, then decides from the locked records; a deleted file is not a source.
A file that takes one of the paths after this second read is refused by the unique path key, as `NoLostUpdateOnLockedOrConditionalRecords` accepts; the move then runs its attempt again, which displaces that file when it is deleted or `replace` is set and refuses the move otherwise, within `_MAX_MOVE_TRANSACTION_ATTEMPTS` attempts, after which it raises `ConflictError` (decided with the user on 2026-10-22).
On a store without transactions the move does not run another attempt when the failed one kept a rename: a file moved into a destination that lies under the source, as in a move into an ancestor, would be listed and moved again; the move raises `ConflictError`.
`DestinationExistsError` keeps one meaning, a live file at a destination, so a destination that changed during the move raises `ConflictError`, as a path that keeps changing holder already does (decided with the user on 2026-10-22).
Only a refusal from the rename step starts another attempt; the move's own occupant check is a final answer.
Each failed attempt is audited before the next one, because on MongoDB its displacements and renames persist.
A subtree move whose sources have all left raises `NotFoundError`.

**Rationale:**

- On PostgreSQL at READ COMMITTED, `SELECT ... FOR UPDATE` returns the latest committed version of each row once the lock is held; on SQLite the write lock from `BEGIN IMMEDIATE` makes every read current.
  Deciding from those records gives the right outcome: the move refuses with `DestinationExistsError` or proceeds.
- MongoDB has no locks, so only a condition in the write itself stops a wrong displacement there; the compare-and-swap turns it into `ConflictError`.
  It follows the pattern of `rename_file` and `restore_from_trash`, which already apply only while the file is at `src`.

**Alternatives:**

- Lock by path (a new or changed lock method): one statement instead of a re-lock, but a new protocol member; the conditional displacement already makes an unlocked occupant safe, because a conditional update waits for a concurrent writer and then checks its condition again.
- Decide from locked records only, with no condition on the displacement: correct on SQLite and PostgreSQL, but MongoDB could still displace a revived occupant, which `MoveFile` forbids on every store.
- PostgreSQL REPEATABLE READ or SERIALIZABLE: see `ReadCommittedStays`.

### Decision: GcKeepsCurrentAndNewestContent

**Chosen:** `delete_versions` never deletes a file's current version or its newest content version, checked in the delete itself; `RetentionPolicy.keep_current_version` is removed (decided with the user on 2026-10-21).
On the SQL stores the guard is part of the one `DELETE` statement.
On MongoDB it is a read of each file's newest content version, then of its pointer, then a filtered delete.
That order is safe because a publish moves the pointer only from the number just below its own, so a version below the newest at the first read is current at the second read or never again.
Reading the pointer first is not safe: a pointer that moves between the reads, onto a version a newer pending publish makes look old, is missed (found by the outside code review on 2026-10-22).

**Rationale:**

- The sweep chooses survivors from a current version it read earlier, so only a check at the delete sees a version published since.
- Both conditions are needed: the newest content version protects the last content of a deleted file, whose current version is a tombstone; the current version protects a MongoDB version that the pointer still names while a newer version is half published.
- No code path sets `keep_current_version` to false; GC builds its policy from configuration, which leaves the field at its default.
  A false value lets GC delete the version a file points at.

**Alternatives:**

- Keep the field and document that GC ignores it: a setting that does nothing.
- Guard only one of the two conditions: each leaves one of the cases above open.

### Decision: RenameOnlyLiveFiles

**Chosen:** `rename_file` applies only to a live file, on every store; `_still_at` compares a record's deleted state as well as its path, so a move refreshes a cached record that another writer deleted (decided with the user on 2026-10-22).
A directory move locks again each file whose second listing differs from its locked record, which refreshes the record on MongoDB, and keeps only the occupants of the destination paths of the sources that remain after its second lock.

**Rationale:**

- On MongoDB the lock returns a snapshot, so a source deleted after the move read it was renamed by a condition on its path alone; the move carried a deleted file to its destination, and a live occupant could already be in the trash.
  Only a condition in the rename itself closes the window after the last read.
- Every caller renames only live files: a trash entry, which may be deleted, leaves the trash through `restore_from_trash`, and `rename_dir` selects live files.
- An occupant found for a source that left before its lock decided the move: with `replace` it went to the trash with nothing taking its path, and without `replace` it refused the move.

**Alternatives:**

- Refresh the cached record only: closes the window before the last read, not after it.
- A separate live-only rename method: a second protocol member for the only kind of rename callers make.

### Decision: DeleteVersionsReportsItsCount

**Chosen:** `delete_versions` returns the number of versions it deleted, and GC adds those numbers for the reclaimed count it reports (decided with the user on 2026-10-22).

**Rationale:** the store skips protected versions without an error, so only the store knows how many it deleted; counting the requested ids reported versions the store kept as reclaimed.

**Alternatives:**

- Read the remaining versions after the delete: another query per batch, and racy against concurrent publishes.
- Raise for a protected id: a version published during a sweep is the normal case the guard exists for, not an error.

### Decision: SingleUseBootstrapClaim

**Chosen:** `bootstrap_admin` first claims the namespace through the unique-name gate (`set_name` under a bootstrap entity type, the namespace id as the name, and a new id per call), then checks for an existing admin and stores the grant (decided with the user on 2026-10-21).
Of two concurrent calls, the second claim fails on the unique name and the call raises `PermissionDeniedError`.
The claim, the check, and the grant run in one `transaction()` block, as in `create_namespace`, so on a transactional store a failed grant releases the claim; on MongoDB a failed grant leaves the namespace claimed with no admin, and an operator recovers it by writing an `admin` grant through the metadata store (decided with the user on 2026-10-22).

**Rationale:** the check for an existing admin and the grant are two store calls with no record to lock, so no isolation level short of SERIALIZABLE orders them.
The unique-name gate is the conditional write `create_namespace` and `create_principal` already use, on every store, with no schema change.

**Alternatives:**

- A transaction with a lock on the namespace record: SQL only; MongoDB has no lock.
- A new bootstrap table or column: a schema change and a migration for one flag.

### Decision: PublishConditionedOnPath

**Chosen:** `put_version` takes the path the caller resolved and advances the current-version pointer only while the file still owns that path, in the same compare-and-swap as the version-number condition; a mismatch raises `VersionCollisionError` and leaves no version row (decided with the user on 2026-10-21).
`write`, `copy`, `rollback`, and `delete` pass the path they resolved, so the existing retry loop resolves the path again; a `rollback` that then finds another file raises `ConflictError`, as `OptimisticConcurrency` states.
The requirements come from operation-journal, which specified them first; this change adopts them without their journal clauses.
Storage `PublishConditionedOnPathOwnership` reports a path mismatch as `VersionCollisionError`; a store reads the path after the failed compare-and-swap to choose the error, so the sentence covers a mismatch that still holds at that read.
A move that puts the file back at its path before the read yields `ConflictError` on every store, which no caller can tell apart: `_publish` turns `ConflictError` into a retry without `expected_version` and reports `ConflictError` with it (clarification, from the review on 2026-10-22).
A `write` or `copy` with `expected_version` raises `ConflictError` before it publishes when the version it read is not `expected_version`, because it numbers the new version from its read; otherwise the compare-and-swap on `expected_version` could succeed with a version number freed by GC and move the file back (found by the review of the code-review fixes on 2026-10-22).

**Rationale:** a move changes a file's path, not its version number, so the version-number condition cannot see it, and the publish resolves the path before its transaction, so `BEGIN IMMEDIATE` cannot see it either.
One more condition in the statement that already wins or loses the row is atomic on all three stores and costs nothing.

**Alternatives:**

- Resolve the path again inside the publish transaction: correct on SQLite only, where the write lock holds from the first read.
- Lock the file before the compare-and-swap: PostgreSQL only, and one more round trip.

### Decision: ReadCommittedStays

**Chosen:** PostgreSQL stays at READ COMMITTED and SQLite writers keep `BEGIN IMMEDIATE` (confirmed with the user on 2026-10-21, after the two reviews).

**Rationale:**

- The worst races (GC, publish after a move, bootstrap) span two or more transactions; no isolation level orders work in different transactions.
- REPEATABLE READ and SERIALIZABLE abort one of two conflicting transactions, so every transaction needs a retry, where only `move` retries today.
- Conditional writes and decisions from locked records give the same outcome on SQLite, PostgreSQL, and, for single-record writes, MongoDB.

**Alternatives:**

- SERIALIZABLE on PostgreSQL: catches the move and bootstrap races there only, at the cost of retries everywhere and more aborts under load.

## Architecture

```text
store call / transaction() block
  └─ SQLMetadataStore._operation(read_only=...)      sets the read-only execution option
       └─ engine.connect() → execution option → conn.begin()
            └─ begin hook (SQLite only)
                 ├─ read-only call  → BEGIN             (deferred; reads a WAL snapshot)
                 └─ otherwise       → BEGIN IMMEDIATE   (write lock; waits up to busy_timeout)
       statements ...
       commit / rollback
  driver error → _is_retryable? → RetryableTransactionError (517 only on SQLite)
```

## Spec Changes

- file-operations `MoveFile`: copied again from the baseline after boundary-and-correctness-fixes synced, which added the refusal of a move whose source and destination differ in trailing slash.
  Source: recopy gate.
  Approved by the user on 2026-10-20.
- file-operations `MoveFile` / `MoveAtomicOnTransactionalStore`: the GIVEN names a transactional store instead of "a store with atomic transactions".
  Source: the proposal's scope, which says the "on a transactional store" scenario refers to the definition.
  Approved by the user on 2026-10-20.
- file-operations `MoveFile` / `OccupantRevivedDuringMoveRefused`: the THEN gives `DestinationExistsError` on every store, and `ConflictError` on MongoDB only when the new version lands after the move last read the occupant.
  The approved text gave `ConflictError` for MongoDB in every case, but a MongoDB move that reads the revived occupant refuses it as live, the outcome `MoveFile` requires.
  Source: agent choice, from the MongoDB test of this scenario.
  Approved by the user on 2026-10-21, with the commit that carries it.
- file-operations `MoveFile` / `SourcePathTakenDuringMove` (added): another file that takes the source path during a move is the file the move moves.
  Source: the user's decision on 2026-10-21 that a move acts on the file that holds each path when it changes it.
- file-operations `PathOperationsTargetPathAtPublish` / `ExpectedVersionWriteAfterMoveConflicts` (added): a write or copy with `expected_version` that loses to a move raises `ConflictError`, because `OptimisticConcurrency` does not retry it.
  Source: agent choice, from the review of the publish fix.
  Approved by the user on 2026-10-21, with the commit that carries it.
- storage `MetadataCASSemantics` / `RenameRefusesDeletedFile` (added), and the rename sentence: a rename applies only to a live file.
  Source: the outside code review on 2026-10-22 (design `RenameOnlyLiveFiles`).
  Approved by the user on 2026-10-22.
- versioning `VersionGarbageCollection`: the reported reclaimed count is the number deleted; `VersionPublishedDuringSweepKept` checks the count.
  Source: the outside code review on 2026-10-22 (design `DeleteVersionsReportsItsCount`).
  Approved by the user on 2026-10-22.
- file-operations `MoveFile`: a directory move acts only on occupants of its sources' destinations, and a rename does not apply to a source deleted after the move read it; scenarios `SourceDeletedDuringMoveOnMongo` and `DirectoryMoveIgnoresOccupantOfDepartedSource` (added).
  Source: the outside code review on 2026-10-22.
  Approved by the user on 2026-10-22, with the commit that carries it.
- file-operations `PathOperationsTargetPathAtPublish`: `delete` raises `NotFoundError` when no file owns the path; only `write` and `copy` create a file (the earlier sentence said every path operation creates one, which contradicted `OptimisticConcurrency`).
  Source: the verification of this change on 2026-10-22.
  Approved by the user on 2026-10-22.
- file-operations `MoveFile` / `DirectoryMoveIgnoresOccupantOfDepartedSource`: renamed and reworded so the GIVEN and WHEN state what a caller observes instead of the move's internal steps; the outcome is unchanged.
  Source: the spec-drift assessment on 2026-10-22.
  Approved by the user on 2026-10-22.
- versioning `VersionGarbageCollection`: defines a file's newest content version.
  Source: the spec-drift assessment on 2026-10-22.
  Approved by the user on 2026-10-22.
- file-operations `MoveFile`: a move whose paths change while it runs may raise `ConflictError` on any store, and `DestinationExistsError` always means a live file holds a destination path; the live-occupant refusal sentence points to that exception.
  Source: the second verification on 2026-10-22, which found the tombstoned-occupant rule broken under repeated changes.
  Approved by the user on 2026-10-22.

## Risks

- A store method that writes but is marked read-only fails with `RetryableTransactionError` under contention.
  Mitigation: the default is writer; a test runs every read-only-marked method against a store whose write lock another connection holds and checks that it completes.
- `busy_timeout` too short makes a busy multi-process deployment see driver errors.
  Mitigation: keep Python's `sqlite3` default of 5 seconds, set explicitly so the value is visible.
- The SQLAlchemy hook recipe changes between releases.
  Mitigation: the two-store tests fail if the hooks stop taking effect.
