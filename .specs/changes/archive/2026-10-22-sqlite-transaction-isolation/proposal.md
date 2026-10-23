# Proposal: Transactional-store guarantees, and SQLite transactions that include their reads

## Intent

On SQLite, a metadata transaction starts at its first write, not when it opens.
The driver (aiosqlite, through Python's `sqlite3` legacy transaction handling) sends `BEGIN` only before the first INSERT, UPDATE, or DELETE, so every read made inside `transaction()` before that point runs outside the transaction.
Writes stay atomic, so the existing requirements hold, but a transaction can act on a state that another writer has already changed.

One VFS has one pooled SQLite connection, so its own transactions never interleave.
The exposure is two or more VFS instances or processes on one SQLite file.
Today `move` is the only transaction that reads before it writes; its path-filtered renames turn a stale read into `ConflictError`, which the caller sees, where PostgreSQL serializes the two writers and the move succeeds. operation-journal adds more such transactions: `undo` reads the current state of each file before it writes the inverse.

The specs also leave the guarantee undefined.
Scenarios and operation-journal rely on a "transactional store" (a `MoveFile` scenario; the journal writes its entries in the same transaction as the state change on such stores), but no requirement says what a transactional store guarantees, and a caller cannot ask a store whether it is one.
The only statement is a non-normative note in storage `MetadataTransactions`, and "atomic" there has covered two guarantees: that a transaction's writes commit or roll back together (atomicity), and that a transaction does not act on a state another writer changed after it read it (isolation).
SQLite gives the first today and not the second.

This change defines a transactional store by both guarantees as requirements, and states which stores are transactional; a store that is not makes no claim.
A caller cannot yet ask a store whether it is transactional: the protocol declares only methods the library calls, so operation-journal, the first caller, adds that member.
It makes each SQLite transaction that may write take the database's write lock when it opens, so a second writer waits for the first to commit and then reads its result, as a second writer on a locked PostgreSQL row does.

## User Stories

### Story: know-what-a-store-guarantees

As a builder, I want each store to state the transaction guarantees it meets, and SQLite and PostgreSQL to meet the same ones, so that an operation never acts on a state another writer already changed, and code that needs the guarantees knows which stores give them.

Ladders to the north star's "It is a library first": one workspace abstraction runs on a laptop with SQLite and, unchanged, on a production stack, and a library's backends are substitutable only where their guarantees are stated.
Also ladders to principle 2, "Trust is built in": an operation that acts on a stale state can undo or overwrite another writer's change.

## Scope

Capabilities, in build-dependency order:

**In scope:**

- **storage** — `MetadataTransactions`: the definition of a transactional store, by two guarantees.
  Atomicity: the writes made inside `transaction()` commit together or not at all.
  No lost update: for every record a transaction locked for update or changed with a conditional write, it does not commit a write based on a state of that record that another writer changed after the transaction read it; the other writer waits, the conditional write fails, or the transaction fails with `RetryableTransactionError`.
  SQLite and PostgreSQL are transactional; a SQLite scenario shows a second writer waiting for the first and then reading its result; the contract-floor note names the transactional stores instead of describing the relational family.
  A conformance test shows both guarantees on SQLite and PostgreSQL; a third-party store that claims to be transactional runs the same test.
- **file-operations** — `MoveFile`'s atomicity rule and its "on a transactional store" scenario refer to the definition.
- **file-operations** — `MoveFile`: a scenario with two VFS instances on one SQLite file, where two concurrent moves of the same file end as if one ran after the other.
- **storage** — `MetadataCASSemantics`: a displacement to the trash prefix is a compare-and-swap on the occupant's path and deleted-or-live state, on every store.
- **file-operations** — `MoveFile`: a move acts on the state of its source and occupants when it changes them; an occupant revived during the move makes the move refuse, an occupant that left is not displaced, and a source deleted or moved away raises `NotFoundError`.
- **versioning** — `VersionGarbageCollection`, `RetentionPolicy`, `TierBasedRetention`: GC never deletes a file's current version or its newest content version, including one published while a sweep runs; `RetentionPolicy.keep_current_version` is removed.
- **access-control** — `PermissionGranting`: of concurrent bootstrap calls on one namespace, exactly one succeeds.
- **storage** — `PublishConditionedOnPathOwnership` (added): a publish advances the current-version pointer only while the file still owns the path the caller resolved.
- **file-operations** — `PathOperationsTargetPathAtPublish` (added): `write`, `copy`, and `delete` act on the file that owns the path when the version is published.

**Out of scope:**

- The lost update between two concurrent index-profile changes (`migrate_profile`, `retire_profile`): only an operator can cause it, and a reindex recovers from it; recorded in design `RaceAudit`.
- PostgreSQL isolation level: it stays READ COMMITTED; row locks, conditional writes, and the unique path key meet the no-lost-update guarantee (see Resolved Questions).
- MongoDB transactions: the MongoDB store does not use them on any deployment, so it is not transactional; detecting a replica set when the store connects matters only if a later change implements them.
- A retry for transactions other than `move` (protocol-surface-cleanup, decided with the user on 2026-10-09); with writing transactions opened immediate on SQLite, a write waits instead of failing on a stale read.
- What a SQLite writer sees after waiting past `busy_timeout`: unchanged, the driver's error, as today.

## Approach

- Both guarantees are stated as outcomes a caller observes, not as an isolation level, so PostgreSQL meets them with row locks at READ COMMITTED and SQLite with snapshot reads in WAL mode.
- Install the hooks that the SQLAlchemy documentation gives for the aiosqlite driver: on connect, set the driver's `isolation_level` to `None`, so it sends no `BEGIN` of its own, and set `busy_timeout` explicitly; on the engine's `begin` event, send the `BEGIN` the transaction needs.
  Every store call opens its transaction through the engine, so every read and write of the call, or of the enclosing `transaction()`, runs inside it.
- A `transaction()` block and a store call that may write open with `BEGIN IMMEDIATE`, which takes the write lock before the first read; a read-only store call opens with a deferred `BEGIN`.
  The database runs in WAL mode, where a writer does not block readers, so read-only calls do not wait for writers.
  A second writer waits for the lock up to `busy_timeout`.
- A deferred `BEGIN` that later writes fails at once with `SQLITE_BUSY_SNAPSHOT` (extended code 517) when another connection committed after its first read, because SQLite does not wait on that upgrade (the busy handler is skipped where waiting could deadlock).
  The store translates that code to `RetryableTransactionError`, as decided on 2026-10-13; with writing transactions opened immediate, it is a backstop, not the normal path.
- A writer that waits past `busy_timeout` fails with `SQLITE_BUSY`; protocol-surface-cleanup decided on 2026-10-09 that this is a timeout, not a conflict a retry resolves, and this change keeps that.
- Evidence from 2026-10-13: a probe on two engines over one WAL file showed the deferred form's stale write failing at once with code 517, and `BEGIN IMMEDIATE` making the second writer wait.
  An outside review of the design on 2026-10-14 (SQLite, SQLAlchemy, and PostgreSQL documentation) recommended `BEGIN IMMEDIATE` for transactions that may write.
- Later changes that copy or use this text: monty-v1-migration's and posix-filesystem-semantics' `MoveFile` deltas copy the old atomicity wording and must be copied again after this change syncs; operation-journal's "a store with multi-document transactions" and "transactional stores" refer to the definition at its recopy, and it adds the protocol member by which a caller asks whether a store is transactional.
- The deltas are written now against the expected baseline after spec-outcomes-not-call-paths and keyword-only-signatures sync, and copied again from the real baseline before implementation, as earlier changes did.

## Resolved Questions

- **Fix the SQLite transactions, not only the wording** (decided with the user on 2026-10-13).
  Install the begin hooks and translate `SQLITE_BUSY_SNAPSHOT` to `RetryableTransactionError`.
  The change protocol-surface-cleanup declined to translate `SQLITE_BUSY` because one SQLite connection per process serializes its writers, and said to revisit it if a multi-process SQLite deployment is supported; this change is that case, for the distinct stale-read code only.

- **A separate change, after keyword-only-signatures and before operation-journal** (decided with the user on 2026-10-14).
  The fix is a storage behavior change, outside spec-outcomes-not-call-paths, which states for now only what holds.
  It must land before operation-journal, whose `undo` reads before it writes; after keyword-only-signatures, its new store code is keyword-only from the start.

- **`BEGIN IMMEDIATE` for SQLite transactions that may write** (decided with the user on 2026-10-14).
  A deferred `BEGIN` makes every contended write fail and retry, because SQLite does not wait when a read transaction must become a write transaction; an immediate one makes the second writer wait.
  Read-only store calls keep the deferred form, so readers never take the write lock.

- **One definition for both guarantees** (decided with the user on 2026-10-14).
  Every declared backend meets both guarantees or neither, so one definition states them; split it only when an adapter meets one without the other.

- **No queryable member in this change** (decided with the user on 2026-10-14).
  The protocol declares only methods the library calls (storage `MetadataStoreProtocol`), and nothing calls one before operation-journal, which adds it.

- **One user story** (decided with the user on 2026-10-14).
  Same guarantees on SQLite and PostgreSQL follows from defining a transactional store and making both stores meet the definition.

- **The no-lost-update guarantee covers the records a transaction locked or changed with a conditional write** (decided with the user on 2026-10-14).
  PostgreSQL at READ COMMITTED does not protect a record a transaction read without a lock and then wrote unconditionally, so the guarantee names the records it does protect; on SQLite a writing transaction holds the write lock from its start, which protects every record.
  On PostgreSQL at READ COMMITTED, a row that did not exist when a transaction read is not protected: a file created under `/src/` while `/src/` moves to `/dst/` stays at its path.
  That outcome equals running the create after the move, so no change is lost; a file created at a destination path the move needs makes the move fail on the unique path key, as if the create ran first.
  Carried forward: operation-journal checks that its entry order still lets `undo` work in that case, and posix-filesystem-semantics locks a directory's row when directories become rows.

- **Only `move` retries** (decided with the user on 2026-10-14, keeping the 2026-10-09 decision).

- **The MongoDB store is not transactional** (decided with the user on 2026-10-14).
  It does not use MongoDB transactions on any deployment.

- **Fix every race the audit found, in this change** (decided with the user on 2026-10-21).
  Checking the read-before-write table against the code found races in `move`, in tier GC, in publishing after a move, and in the first-admin bootstrap; two reviews, one from a PostgreSQL view and one from a SQLite view, confirmed them and agreed the fixes (design `RaceAudit`).
  The user story already promises that an operation never acts on a state another writer changed, so the fixes belong here.

- **A move runs its attempt again when a file takes a destination after the move decided its occupants, and raises `ConflictError` when its paths keep changing** (decided with the user on 2026-10-22).
  The new attempt displaces a deleted newcomer and refuses a live one, so `MoveFile`'s tombstoned-occupant rule holds whenever the destination stops changing.
  On a store that is not transactional, a failed attempt that kept a rename is not run again, because the renamed file could be moved twice.

- **On MongoDB, a `bootstrap_admin` call that fails after claiming the namespace leaves it claimed with no admin; accepted** (decided with the user on 2026-10-22).
  The requirement still holds: the bootstrap succeeds once, and refused calls store nothing.
  Releasing the claim on failure would need the database a failed grant usually lacks.

- **Fix the four defects the outside code review found, in this change, including two store-contract changes** (decided with the user on 2026-10-22).
  `rename_file` applies only to a live file, and `delete_versions` returns how many versions it deleted (design `RenameOnlyLiveFiles`, `DeleteVersionsReportsItsCount`); MongoDB's `delete_versions` reads the newest content versions before the pointers, and a directory move keeps only the occupants of its remaining sources' destinations.

- **`move` decides from the records it locked, and a displacement is a compare-and-swap on the occupant's path and state; no lock by path** (decided with the user on 2026-10-21).
  The locked records give the right outcome on SQLite and PostgreSQL; the compare-and-swap is what stops a wrong displacement on MongoDB, which has no locks.

- **GC never deletes a file's current version or its newest content version, and `keep_current_version` is removed** (decided with the user on 2026-10-21).
  No code path sets the field to false, the session history records no reason to, and a false value leaves a file pointing at a deleted version.

- **A move acts on the file that holds each path when it changes it** (decided with the user on 2026-10-21).
  When another file takes the source path during a move, the move moves that file, as it would if it ran after the other writer; it raises `NotFoundError` only when no movable file holds the source path.
  The first wording raised `NotFoundError` whenever the source the move first read had left, which matches no order of the two operations when another file took the path.

- **The first-admin bootstrap is a single-use claim** (decided with the user on 2026-10-21).

- **PostgreSQL stays at READ COMMITTED** (confirmed with the user on 2026-10-21, after the two reviews).
  The worst races span two transactions, which no isolation level protects, and a stricter level needs a retry around every transaction.

- **Publishing after a move is fixed here, not in operation-journal** (decided with the user on 2026-10-21; this changes the placement the user chose on 2026-10-02).
  A write, copy, rollback, or delete that resolved a file before a concurrent move could publish onto that file at its new path, including the trash prefix (reproduced on SQLite). operation-journal specified the fix (`PublishConditionedOnPathOwnership`, `PathOperationsTargetPathAtPublish`); this change adopts both requirements without their journal clauses, so the race closes before operation-telemetry and operation-access-plans land. operation-journal drops both requirements when it rebases.

## Open Questions

None.
