# Tasks: Concurrent publish retry for rollback and delete

Follow TDD: write the named test, see it fail, then make the implementation task pass it.

## 1. File operations

- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_rollback_retries_on_injected_race` — evidence for `RollbackCollisionRetries`.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_delete_retries_on_injected_race` — evidence for `DeleteCollisionRetries`.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_rollback_refuses_a_path_no_longer_holding_its_file` (another file, no file) — evidence for `RollbackKeepsFileIdentity`.
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_copy_retries_on_injected_race` — evidence for `CopyCollisionRetries` (the retry already existed; the test pins it).
- [x] Test `tests/unit/test_boundary_hardening.py::TestVersionCollisionError::test_vfs_publish_raises_collision_when_retries_run_out` (write, rollback, delete) — evidence for `PublishCollisionRetriesExhausted`.
- [x] Give `VFS.rollback` a per-attempt re-read with the file-identity check and retry on `VersionCollisionError`.
- [x] Give `VFS.delete` the bounded retry loop, re-reading the path on each attempt.
