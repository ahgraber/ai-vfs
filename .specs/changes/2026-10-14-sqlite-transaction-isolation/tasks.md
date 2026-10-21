# Tasks: Transactional-store guarantees, and SQLite transactions that include their reads

Prerequisite: `2026-10-11-spec-outcomes-not-call-paths` and `2026-10-12-keyword-only-signatures` are synced and archived.
Each group is one commit.

## 0. Recopy after the earlier syncs

- [x] 0.1 Diff the source text of each MODIFIED block (storage `MetadataTransactions`, file-operations `MoveFile`) against the requirement now in `.specs/specs/`; where the baseline differs, copy it again and re-apply this change's edits.
- [x] 0.2 Run the spec format check and the MODIFIED-completeness check on this change's specs.

## 1. Storage: SQLite transactions

- [x] 1.1 Test (fails before 1.2): `tests/unit/test_sqlite_metadata.py::test_second_writer_waits_for_an_open_transaction` — two `SQLiteMetadataStore` instances over one database file; a `transaction()` on the first reads file F; the second store changes F while the block is open; the block then changes F from what it read.
  Assert the second change completes only after the block ends, and both changes are present in that order.
  Evidences `MetadataTransactions` / `SecondSqliteWriterWaits`.
- [x] 1.2 Install the connect and begin hooks on the SQLite store's sync engine (design `ImmediateBeginForWriters`): driver `isolation_level` `None`, `PRAGMA busy_timeout` 5000, `BEGIN IMMEDIATE` unless the call is marked read-only.
- [x] 1.3 Add the read-only flag to `SQLMetadataStore._operation` and mark the read-only store methods; `transaction()` blocks stay writers.
- [x] 1.4 Test: `tests/unit/test_sqlite_metadata.py::test_read_only_calls_do_not_wait_for_a_writer` — while another store on the same file holds the write lock in an open block, every method marked read-only completes before the block ends.
  Evidences the read-only write-site of design `ImmediateBeginForWriters`.
- [x] 1.5 Test: `tests/unit/test_sqlite_metadata.py::test_stale_snapshot_write_is_retryable` — a call marked read-only that reads F, a second connection that commits a change to F, then a write in the first call: the store raises `RetryableTransactionError` and the driver's error is its cause, not the error the caller sees.
  The test reaches the read-only path directly; no public behavior creates it.
  Evidences the stale-read clause of `MetadataTransactions`.
- [x] 1.6 Override `_is_retryable` in the SQLite store to accept extended code 517 only (design `StaleReadIsRetryable`).
- [x] 1.7 Test: `tests/unit/test_sqlite_metadata.py::test_transaction_rollback_on_error` — a write inside `transaction()` that then raises leaves no write visible.
  Evidences `TransactionRollbackOnError` on SQLite (PostgreSQL already has `test_transaction_rollback_on_error`).
- [x] 1.8 Update the SQLite store's module docstring: the begin hooks, the read-only mark, `busy_timeout`, and why a busy timeout is not retryable.

## 2. Storage: the transactional-store contract

- [x] 2.1 Test module `tests/transaction_contract.py`: atomicity (a block that raises leaves no write) and no lost update (a second writer on a record the block locked waits, or the block's conditional write fails, or the block raises `RetryableTransactionError`), written so a third-party store can run it.
  Run it from `tests/unit/test_sqlite_metadata.py` and `tests/integration/test_postgres_metadata.py`.
- [x] 2.2 Test: `tests/integration/test_postgres_metadata.py::test_locked_record_makes_other_writer_wait` — evidences `LockedPostgresRecordWaits`.
- [ ] 2.3 Check the table in design `TransactionsThatReadBeforeTheyWrite` against `src/vfs/vfs.py` and the stores; record any transaction that reads before it writes without a lock or a conditional write, and stop for the user if one exists.
- [x] 2.4 Update the MongoDB store's `transaction()` docstring to say the store is not transactional (storage `MetadataTransactions`).

## 3. File operations

- [ ] 3.1 Test: `tests/unit/test_move.py::test_concurrent_moves_on_one_sqlite_file` — two VFS instances over one SQLite database move `/a.md` to `/b.md` and to `/c.md` at once; one succeeds with F's identity and history at its destination, and the other raises `NotFoundError`.
  Evidences `MoveFile` / `ConcurrentMovesOnOneSqliteFile`.
- [ ] 3.2 Confirm `tests/unit/test_move.py::test_move_atomic_on_failure` and the subtree-move refusal tests still pass; they evidence `MoveFile`'s atomicity rule on a transactional store.

## 4. Verification

- [ ] 4.1 Run `uv run pytest -n auto` with PostgreSQL and MongoDB running, and `uv run pytest -m isolate`; record the results.
- [ ] 4.2 Run the hooks on the changed files and `uv run ruff check --no-fix`.
- [ ] 4.3 Run `sdd-verify` for this change.
