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
- [x] 2.3 Check the table in design `TransactionsThatReadBeforeTheyWrite` against `src/vfs/vfs.py` and the stores; record any transaction that reads before it writes without a lock or a conditional write, and stop for the user if one exists.
- [x] 2.4 Update the MongoDB store's `transaction()` docstring to say the store is not transactional (storage `MetadataTransactions`).

## 3. GC keeps the current and newest content versions

- [x] 3.1 Contract test `check_delete_versions_keeps_current_and_newest_content` in `tests/store_collection_contract.py`, run on SQLite, PostgreSQL, and MongoDB: `delete_versions` given a file's current version, its newest content version, and an older version deletes only the older one; on a deleted file it keeps the last content version.
  Evidences `VersionGarbageCollection` (design `GcKeepsCurrentAndNewestContent`).
- [x] 3.2 Test (fails before 3.3): `tests/unit/test_gc.py::test_version_published_during_tier_sweep_kept` — the reviewers' reproduction: a tier sweep reads the current version, a writer publishes a newer version in a window that has a survivor, and the sweep keeps it current and readable.
  Evidences `VersionGarbageCollection` / `VersionPublishedDuringSweepKept`.
- [x] 3.3 Add the guard to `delete_versions` in the SQL stores (one statement) and the MongoDB store (pointer and newest-content read, then a filtered delete); state it in the protocol docstring.
- [x] 3.4 Remove `RetentionPolicy.keep_current_version` and its uses in `gc.py` and the stores; update the tests that set it and the model docstring; add a changelog entry.

## 4. Move decides from locked records and displaces conditionally

- [x] 4.1 Contract test `check_displacement_cas_on_path_and_state` in `tests/store_collection_contract.py`, run on all three stores: displacing an occupant that was revived or moved after the caller read it raises `ConflictError` and changes nothing.
  Evidences `MetadataCASSemantics` / `DisplacementCASOnPathAndState`, `DisplacementCASOnMovedOccupant`.
- [x] 4.2 Add the expected path and deleted-or-live state to `displace_to_trash` in the protocol and the three stores; the SQL stores check the row count.
- [x] 4.3 Tests (fail before 4.4) on PostgreSQL with two stores and on MongoDB: `MoveFile` / `OccupantRevivedDuringMoveRefused`, `OccupantThatLeftIsNotDisplaced`, `SourceDeletedDuringMove`, `SubtreeSourceEmptiedDuringMove`.
- [x] 4.4 Rewrite the move transaction to decide from the records `lock_files_for_update` returns, lock an occupant that appears after the lock, pass the observed path and state to `displace_to_trash`, and raise `NotFoundError` when no source remains.

## 5. Publish only onto the file that owns the path

- [x] 5.1 Contract test `check_publish_conditioned_on_path_ownership` in `tests/store_collection_contract.py`, run on all three stores: a publish with the observed version and a path the file no longer owns raises `VersionCollisionError`, the file keeps its version, and no version row remains.
  Evidences `PublishConditionedOnPathOwnership` / `PathMismatchRejectsPublish`, `MongoPathMismatchRejectsPublish`.
- [x] 5.2 Tests (fail before 5.4) from the reviewers' reproduction: `PathOperationsTargetPathAtPublish` / `WriteAfterConcurrentMoveLandsAtNamedPath`, `WriteDoesNotFollowFileIntoTrash`, `WriteAfterMoveOntoNewOwner`, and the same race for `copy`, `rollback`, and `delete`.
- [x] 5.3 Add the resolved path to `put_version` in the protocol and the three stores; a MongoDB mismatch removes the version document it inserted.
- [x] 5.4 Pass the resolved path from `write`, `copy`, `rollback`, and `delete`.

## 6. Single-use bootstrap

- [x] 6.1 Test (fails before 6.2): `tests/integration/test_vfs_access_control.py::TestAccessControl::test_concurrent_bootstrap_one_wins` (SQLite) and `::test_concurrent_bootstrap_one_wins` (PostgreSQL, MongoDB).
  Evidences `PermissionGranting` / `ConcurrentBootstrapOneWins`.
- [x] 6.2 Claim the namespace through the unique-name gate before the admin check in `bootstrap_admin` (design `SingleUseBootstrapClaim`).

## 7. File operations

- [x] 7.1 Test: `tests/unit/test_move.py::test_concurrent_moves_on_one_sqlite_file` — two VFS instances over one SQLite database move `/a.md` to `/b.md` and to `/c.md` at once; one succeeds with F's identity and history at its destination, and the other raises `NotFoundError`.
  Evidences `MoveFile` / `ConcurrentMovesOnOneSqliteFile`.
- [x] 7.2 Confirm `tests/unit/test_move.py::test_move_atomic_on_failure` and the subtree-move refusal tests still pass; they evidence `MoveFile`'s atomicity rule on a transactional store.

## 8. Code review fixes

- [x] 8.1 Tests (fail before 8.2): `check_rename_refuses_a_deleted_file` and the count assertions in `check_delete_versions_keeps_current_and_newest_content`, on all three stores; `tests/integration/test_mongo_metadata.py::test_delete_versions_keeps_a_version_that_became_current_between_its_reads`; `tests/integration/test_move_races.py::test_directory_source_lost_before_its_lock_keeps_its_occupant` (PostgreSQL, MongoDB), `::test_source_deleted_after_the_move_locked_it_on_mongo`, `::test_occupant_deleted_after_the_move_locked_it_is_displaced_on_mongo`, and `::test_source_deleted_just_before_the_rename_on_mongo`; `check_expected_version_ahead_of_the_read_conflicts` in `tests/publish_contract.py`, on all three stores; the reclaimed count in `tests/unit/test_gc.py::test_version_published_during_tier_sweep_kept`.
  `::test_occupant_revived_after_the_move_read_it_refused_on_mongo` now revives the occupant just before the displacement, after the move's last read of it; its earlier interleave preceded that read, where `DestinationExistsError` is the outcome (test change approved by the user on 2026-10-22).
  Evidences `OptimisticConcurrency`, `MetadataCASSemantics` / `RenameRefusesDeletedFile`, `VersionGarbageCollection` / `VersionPublishedDuringSweepKept`, `MoveFile` / `SourceDeletedDuringMoveOnMongo`, `DirectoryMoveIgnoresOccupantOfDepartedSource`.
- [x] 8.2 `rename_file` live-only on all stores (SQL `restore_from_trash` keeps restoring deleted entries); `_still_at` compares the deleted state; a directory move locks again each file whose record differs from its second listing, and filters occupants by its remaining sources' destinations; MongoDB `delete_versions` reads the newest content versions first; `delete_versions` returns its count and GC sums it; a write or copy whose read is not at `expected_version` raises `ConflictError` (design `RenameOnlyLiveFiles`, `DeleteVersionsReportsItsCount`, `PublishConditionedOnPath`).

## 9. Verification fixes

- [x] 9.1 Tests (fail before 9.2 where a fix exists): `tests/integration/test_move_races.py::test_directory_source_deleted_just_before_the_renames_on_mongo`, `::test_deleted_file_arriving_just_before_the_rename_is_displaced`, `::test_deleted_file_arriving_just_before_the_directory_renames_is_displaced`, and `::test_retried_move_on_mongo_audits_the_first_attempts_displacement` (PostgreSQL, MongoDB as named); `::test_partly_applied_move_on_mongo_is_not_retried`; `::test_live_file_arriving_just_before_the_rename_refuses_the_move`; `check_rename_dir_into_an_ancestor_with_a_shadowed_name` on all three stores; evidence added without a code change: the tier GC count in `tests/unit/test_gc.py::test_tier_gc_checkpoints_every_batch_of_versions_read_within_one_file`, `check_rollback_to_tombstone_after_move_conflicts` on all three stores, `tests/integration/test_vfs_access_control.py::TestAccessControl::test_bootstrap_admin_rejected_when_an_admin_exists_without_a_claim`, and the audit assertion in `tests/integration/test_move_races.py::test_occupant_that_left_is_not_displaced`.
  Evidences `MoveFile` (deleted occupant taken, `DirectoryMoveIgnoresOccupantOfDepartedSource`, non-transactional `ConflictError`), `VersionGarbageCollection`, `OptimisticConcurrency`, `PermissionGranting`, `OccupantThatLeftIsNotDisplaced`.
- [x] 9.2 A directory move raises `ConflictError` when `rename_dir` skips a planned source; a move runs its attempt again when the rename step finds a destination taken after the decision, auditing each failed attempt first and not when that attempt kept a rename; `rename_dir` moves shorter source paths first; the `put_version` docstring states how a store chooses its error; the wording fixes and the MongoDB bootstrap decision (design `DecideFromLockedRowsAndDisplaceConditionally`, `PublishConditionedOnPath`, `SingleUseBootstrapClaim`).
- [x] 9.3 Test (fails before 9.4): `tests/integration/test_move_races.py::test_move_whose_destination_keeps_changing_raises_conflict_on_mongo`; `::test_partly_applied_move_on_mongo_is_not_retried` now expects `ConflictError`.
- [x] 9.4 A move whose destination changed during it raises `ConflictError` instead of `DestinationExistsError` when its attempts run out or a kept rename stops the retry; the `move` docstring and `MoveFile` say so (decided with the user on 2026-10-22).

## 10. Verification

- [x] 10.1 Run `uv run pytest -n auto` with PostgreSQL and MongoDB running, and `uv run pytest -m isolate`; record the results.
  2026-10-22 at a891f50: 2403 passed, 2 skipped (the pip-audit fallbacks); `-m isolate` selects no tests.
- [x] 10.2 Run the hooks on the changed files and `uv run ruff check --no-fix`.
  2026-10-22: the hooks pass on the 210 files the change touched, with no changes; `ruff check --no-fix` is clean.
- [x] 10.3 Run `sdd-verify` for this change.
  2026-10-22: a separate session verified a891f50 with no CRITICAL findings; the remaining warnings are coverage gaps.
