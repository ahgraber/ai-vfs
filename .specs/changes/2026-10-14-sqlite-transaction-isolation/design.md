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

| Transaction                                     | Reads                                                        | Protection on PostgreSQL                                                                                                      | Protection on SQLite                      |
| ----------------------------------------------- | ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------- |
| `move`, single file                             | source and destination records                               | locks both, then reads them again                                                                                             | write lock from `BEGIN IMMEDIATE`         |
| `move`, subtree                                 | the records under the source prefix, the destination records | locks them; the prefix rename acts on the rows under the prefix when it runs; the unique path key refuses a taken destination | write lock from `BEGIN IMMEDIATE`         |
| publish (`write`, `copy`, `rollback`, `delete`) | the file's current version                                   | compare-and-swap on the current-version pointer (`MetadataCASSemantics`)                                                      | write lock, and the same compare-and-swap |

The other `transaction()` blocks (namespace and principal creation, the GC fence) start with a write or a conditional update.
Task 2.3 confirms the table against the code.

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

## Risks

- A store method that writes but is marked read-only fails with `RetryableTransactionError` under contention.
  Mitigation: the default is writer; a test runs every read-only-marked method against a store whose write lock another connection holds and checks that it completes.
- `busy_timeout` too short makes a busy multi-process deployment see driver errors.
  Mitigation: keep Python's `sqlite3` default of 5 seconds, set explicitly so the value is visible.
- The SQLAlchemy hook recipe changes between releases.
  Mitigation: the two-store tests fail if the hooks stop taking effect.
