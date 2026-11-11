# Tasks: Operation access plans

## 1. Access requirements and builders (pure)

- [x] 1.1 Create `src/vfs/access/requirements.py` with `AccessRequirement(path, operation, scope)` and its two scopes (the path itself, every path beneath it); import nothing from `vfs.stores`.
- [x] 1.2 Move `_require_writable`, `_require_runnable_cwd`, and `_require_grantable` from `src/vfs/vfs.py` into `requirements.py` with their messages unchanged, and add the table that maps each operation type to its rules (`write`, `execute`, `admin` to one rule each; `read` and `delete` to none).
- [x] 1.3 Move `_require_movable_paths`'s move-only rules (file mixed with directory, destination inside source, trash directory as source) into `requirements.py` as `move`'s operation rules.
- [x] 1.4 Add one builder per operation (`stat`, `read`, `versions`, `write`, `delete`, `copy`, file `move`, directory `move`, `rollback`, `execute`, `grant`) that returns its requirements in today's decision order and its operation rules.
- [x] 1.5 Write `tests/unit/test_access_requirements.py`: each operation type yields exactly its table rules; each rule refuses a trash path with today's message and accepts a path outside the trash; each `move` rule refuses its case.

## 2. Evaluator

- [x] 2.1 Add `VFS._authorize(access, principal_id, namespace_id)`, where `access` is a builder's `OperationAccess`: run every rule of every requirement and every operation rule, then decide the single-path requirements in order through `_require_perm`, raising on the first refusal, and the subtree requirements after them (no builder mixes the two scopes).
- [x] 2.2 Decide a directory move's subtree requirements together in `_authorize`: one `get_permissions` read, `_grants_uniform_over_subtree` for both sides, and the combined message `_require_subtree_move_perm` raises today, pinned first by `test_subtree_move_refusal_names_both_prefixes_from_one_grants_read` in `tests/unit/test_move.py`; route file and directory `move` through `_authorize` so that `_require_subtree_move_perm` and `_require_movable_paths` have no caller, and remove both.
- [x] 2.3 Route `require_permission` through `_authorize` with one requirement, or with `execute`'s builder for `operation="execute"` because that check also needs `read` on `cwd` (`ExecuteCheckNeedsReadOnCwd`); remove its `if`/`elif` of path rules on the operation type.
- [x] 2.4 Run `tests/unit/test_permission_check.py` and `tests/unit/test_trash.py`; both pass unchanged, including `test_unknown_operation_refused_before_storage` and the trash refusal tests.

## 3. Operations on the evaluator

- [x] 3.1 Route `write`, `read`, `delete`, `versions`, `copy`, and `_file_stat` (shared by `stat` and `lookup`) through `_authorize` with their builders; `lookup` keeps its `try`/`except`.
- [x] 3.2 Route file and directory `move` through `_authorize` (done with the subtree decision); make the per-member destination check inside the transaction call the `write` rule function from `requirements.py`.
- [x] 3.3 Route `rollback` through `_authorize` for its `write` requirement, and `_rollback_to_tombstone` through `_authorize` for its `delete` requirement after the target version is read.
- [x] 3.4 Route search's file-path guard through `_authorize` after its file read, keeping its `try`/`except`.
- [x] 3.5 Change `test_unknown_provider_raises_value_error` in `tests/unit/test_execute.py` to grant `read` as well as `execute` (approved by the user on 2026-11-09), and add `test_execute_without_read_denied_before_provider`: a principal with `execute` and without `read` on `/w/` and `provider_name="nonexistent"` gets `PermissionDeniedError` and no provider is resolved (`ExecuteWithoutReadDeniedBeforeProvider`); run both, the new test fails.
- [x] 3.6 Route `execute` through `_authorize` with both requirements before `registry.resolve_execution_provider`; run task 3.5's tests and `tests/unit/test_execute.py`; all pass.
- [x] 3.7 Check that the `ExecuteGrantedAllows` tests (`tests/unit/test_execute.py`, `tests/unit/test_monty_provider.py`) grant `read` as well as `execute`, and that `test_unknown_provider_raises_value_error` asserts the message names the provider (`ExecuteUnknownProviderRefused`).
- [x] 3.8 Add `test_grant_refusal_matches_admin_check` in `tests/unit/test_permission_check.py`: a principal without `admin` gets the same `PermissionDeniedError` message from `grant` and from `require_permission(..., operation="admin")`; run it, it fails.
- [x] 3.9 Route `grant` through `_authorize` with its `admin` requirement; run task 3.8's test; it passes.
- [x] 3.10 Remove the helpers and imports in `src/vfs/vfs.py` that tasks 1 to 3 left unused.

## 4. Evidence

- [x] 4.1 Add `tests/unit/test_check_versus_action.py` with a hand-written table of (action, path, operation type) cases, not read from the builders: for each, build a world in which only that permission is missing, run the action and `require_permission`, and assert the same error class and message (`PermissionCheck`, `CheckMatchesOperationDecision`).
  Cover `stat`, `read`, `versions`, `write`, `delete`, `copy` (each side), file `move` (each requirement), `rollback` to a content version, `execute` (both requirements), `grant`, and `Session.cd`.
  For each action, also grant exactly the checks the table lists for it and assert that the action succeeds, so a builder that adds a requirement fails too.
- [x] 4.2 Add the case `RollbackToTombstoneAgreesPerType` to task 4.1's test: with `write` and without `delete`, the `write` check returns `None`, the `delete` check raises `PermissionDeniedError`, and `rollback` to the tombstone raises `PermissionDeniedError` and leaves the file unchanged.
- [x] 4.3 Add trash cases to task 4.1's test: for a trash entry, the `write`, `execute`, and `admin` checks raise the action's `ValueError` message, and for an entry the principal may not use, the `read` and `delete` checks and the actions raise the same `NotFoundError`.
  The `ValueError` cases already run in `test_trash_check_refuses_as_the_operation_does` in `tests/unit/test_permission_check.py`, which also covers `rollback` and asserts no store call, so task 4.1's test adds only the `NotFoundError` cases.
- [x] 4.4 Add a Hypothesis property to `tests/access_search_contract.py`: generated rule sets and paths (trash entries with former paths included); the paths a store's compiled visibility filter admits for list and search equal the paths `vfs.access.evaluate.allowed` admits for `read` on each governing path (`InvisiblePruning`).
- [x] 4.5 Run task 4.4's property on SQLite from `tests/unit/test_permission_aggregate.py` and on every backend from `tests/integration/test_vfs_access_control.py`, following `prefix_literal_contract`'s wiring.
- [x] 4.6 Run `just test` and `just test integration`; record any failure in this file before changing code.
