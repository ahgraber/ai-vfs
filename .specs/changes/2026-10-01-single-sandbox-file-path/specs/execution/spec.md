# Delta for Execution

## MODIFIED Requirements

### Requirement: FsOperationsFactory

> Previously: `FsOperations` also carried internal `read`, `stat`, and `delete` fields that skipped the operation budget and the read size limit.

Serves: limits-hold-for-every-provider

The system SHALL provide an `FsOperations` dataclass whose callable fields are exactly the ten shell wrappers (`cd`, `pwd`, `cat`, `head`, `tail`, `ls`, `grep`, `find`, `glob`, `write`).
Whole-file `read`, `stat`, and `delete` for sandboxed code SHALL go through the FS-port, which `vfs.execute` binds to the same operation counter and read size limit.
The system SHALL provide a `fs_operations_for(session, resource_limits)` factory that constructs all wrappers bound to the session, wires the shared `OperationCounter`, and returns an `FsOperations` instance.
All shell wrappers except `pwd` and `cd` SHALL resolve relative paths through `session.cwd` before invoking the underlying VFS operation.

Each invocation of any shell wrapper SHALL increment a shared `OperationCounter`.
When the counter reaches `resource_limits.max_operations`, the next call SHALL raise `OperationBudgetExceededError` before invoking the underlying VFS operation.
The counter SHALL be scoped to a single `FsOperations` instance; separate calls to `fs_operations_for` produce independent counters.

#### Scenario: OnlyShellVerbs

- **GIVEN** the `FsOperations` dataclass
- **WHEN** its callable fields are listed
- **THEN** they are exactly the ten shell wrappers, each counted against the operation budget

#### Scenario: RelativePathResolved

- **GIVEN** an `FsOperations` instance bound to a session with `cwd="/src/"`
- **WHEN** `cat("utils.py")` is called
- **THEN** the session receives `read("/src/utils.py")`

#### Scenario: BudgetExceededOnOverflow

- **GIVEN** an `FsOperations` instance with `max_operations=1000`
- **WHEN** the 1001st shell wrapper call is made
- **THEN** `OperationBudgetExceededError` is raised and the underlying VFS operation is not invoked

#### Scenario: CounterFreshPerExecution

- **GIVEN** two separate `FsOperations` instances each with `max_operations=10`, both having
  exhausted their budgets
- **WHEN** each is inspected independently
- **THEN** calls against one instance do not affect the counter of the other
