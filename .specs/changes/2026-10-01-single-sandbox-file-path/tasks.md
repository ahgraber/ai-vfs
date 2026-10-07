# Tasks: One guarded file path for sandboxed code

Follow TDD: write the named test, see it fail, then make the implementation task pass it.

## 1. Execution

- [x] Test `tests/unit/test_fs_ops.py::test_fs_operations_exposes_only_counted_shell_verbs` — evidence for `OnlyShellVerbs`.
- [x] Remove the `read`, `stat`, and `delete` fields from `FsOperations`, their implementations, and their factory wiring in `src/vfs/execution/fs_ops.py`.
- [x] Test `tests/unit/test_fs_ops.py::TestBudgetExceededOnOverflow::test_cd_and_write_each_charge_one_operation` — `cd` and `write` each count against the run's operation budget (`FsOperationsFactory`).
