# Tasks: One guarded file path for sandboxed code

Follow TDD: write the named test, see it fail, then make the implementation task pass it.

## 1. Execution

- [x] Test `tests/unit/test_fs_ops.py::TestBudgetExceededOnOverflow::test_every_shell_verb_has_a_budget_case` — evidence for `OnlyShellVerbs`.
- [x] Remove the `read`, `stat`, and `delete` fields from `FsOperations`, their implementations, and their factory wiring in `src/vfs/execution/fs_ops.py`.
- [x] Test `tests/unit/test_fs_ops.py::TestBudgetExceededOnOverflow::test_each_shell_verb_charges_one_operation` — each shell verb counts one operation against the run's operation budget (`FsOperationsFactory`).
