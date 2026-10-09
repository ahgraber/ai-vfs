# Tasks: Concurrent publish retry for rollback and delete, and publish only on the observed current version

Follow TDD: write the named test, see it fail, then make the implementation task pass it.

## 1. File operations

- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_rollback_retries_on_injected_race` — evidence for `RollbackCollisionRetries`.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_delete_retries_on_injected_race` — evidence for `DeleteCollisionRetries`.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_rollback_refuses_a_path_no_longer_holding_its_file` (another file, no file) — evidence for `RollbackKeepsFileIdentity`.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_copy_retries_on_injected_race` — evidence for `CopyCollisionRetries` (the retry already existed; the test pins it).
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_publish_raises_collision_when_retries_run_out` (write, rollback, delete) — evidence for `PublishCollisionRetriesExhausted`.
- [x] Give `VFS.rollback` a per-attempt re-read with the file-identity check and retry on `VersionCollisionError`.
- [x] Give `VFS.delete` the bounded retry loop, re-reading the path on each attempt.

## 2. Publish only on the observed current version

- [x] Test `tests/publish_contract.py::check_stale_publish_does_not_hide_newer_version`, run for write, copy, rollback, and delete in `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_stale_publish_does_not_hide_newer_version` (SQLite) and `tests/integration/test_publish_on_observed_current_version.py` (PostgreSQL, MongoDB) — evidence for `StalePublishDoesNotHideNewerVersion` and `StaleCopyRollbackDeleteRetry`; fails before the change on every backend.
- [x] Test `tests/publish_contract.py::check_current_version_moved_before_every_attempt_exhausts`, run the same way, with the reused version number reclaimed so only the current-version check can stop the publish — evidence for `PublishCollisionRetriesExhausted` when another version is current before every attempt; fails before the change on every backend.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_compare_and_swap_publish_of_an_existing_number_raises_version_collision` — write-site: the SQL publish conditioned on the current version translates a duplicate version number to `VersionCollisionError`; make the SQL compare-and-swap insert raise it.
- [x] Route every publish in `VFS` through one helper that passes the observed current version as the store's compare-and-swap value and turns a mismatch into a retry when the caller passed no `expected_version`.
- [x] Test `tests/publish_contract.py::check_concurrent_create_lands_as_next_version`, run for write and copy on SQLite (`tests/unit/test_boundary_hardening.py`) and PostgreSQL and MongoDB (`tests/integration/test_publish_on_observed_current_version.py`) — evidence for `ConcurrentCreateBothSucceed`; fails before the change on every backend.
- [x] Turn a `DestinationExistsError` from creating the file record into a retry in `write` and `copy` when the caller passed no `expected_version`.
- [x] Test `tests/publish_contract.py::check_create_race_with_expected_version_raises_destination_exists`, run for write and copy on SQLite, PostgreSQL, and MongoDB — write-site: with `expected_version`, a lost create race raises `DestinationExistsError` and changes nothing.

## 3. Audit

Audit the commits after the unified-paging audit (`0e86283`) through the end of this change, which also covers the observability-coverage change and the refactor moves.

- [x] /simplify and /refactor audit
- [x] good tests audit
- [x] Test `tests/unit/test_write_failure_paths.py::test_compare_and_swap_copy_does_not_retry_a_collision` — a copy with `expected_version` re-raises a version collision on its first attempt.
- [x] Move the fence and collision handling of `write`, `copy`, and `rollback` into one retry helper that each operation's attempt runs through; `VFS._publish` stays the single publish path.
- [x] Test `tests/unit/test_file_identity.py::test_delete_of_a_path_with_no_file_raises_not_found` — a `delete` of a path no file holds raises `NotFoundError` (`OptimisticConcurrency`).
