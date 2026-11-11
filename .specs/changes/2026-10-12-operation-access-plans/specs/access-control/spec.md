# Delta for access-control

## MODIFIED Requirements

### Requirement: PermissionCheck

> Previously: the requirement did not say how the check relates to an operation that decides several operation types on one path, so a literal reading had `require_permission` with `operation="write"` agree with a rollback to a tombstone, which also needs `delete`.

`VFS.require_permission` SHALL return `None` when the principal may perform `operation` on `path`.
Otherwise it SHALL raise the error that a VFS operation of that type raises for that principal and path: `PermissionDeniedError`, or `NotFoundError` for a trash path that the principal may not use or that no file holds (`InvisiblePruning`).
For a path in the trash prefix, `operation="write"` SHALL raise the `ValueError` that writing into the trash raises, `operation="execute"` SHALL raise the `ValueError` that running code there raises (file-operations `TrashPrefix`), and `operation="admin"` SHALL raise the `ValueError` that granting on that path raises (`PermissionGranting`), each with the same message.
These three refusals depend only on the path and SHALL be raised before any storage access.
A `read` or `delete` check on a path below the trash root depends on the stored entries.
The `read` check for a directory below the trash root, as for `cd` into it (session `CdOperation`), passes exactly when the directory holds an entry the principal may read.
For every principal and path, its decision SHALL equal the permission decision of a VFS operation that addresses that single path with that operation type (for example `stat`, `read`, `versions`, `write`, `rollback`, `delete`, and `cd`).
An operation that decides several operation types on one path, such as a rollback to a tombstone version, which needs `write` and `delete` (versioning `RollbackCreatesNewVersion`), SHALL agree with the check of each of those types; the check of one type makes no claim about the others.
It makes no claim about operations that decide over a set of paths: a directory move checks the whole subtree, and a listing hides what the principal may not read instead of raising.
`operation` SHALL be one of the operation types of `OperationGranularity`; any other value SHALL be refused with `ValueError` before any storage access.
`path` SHALL be canonical (file-operations `AbsolutePathsOnly`).
Each call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

Serves: check-answers-as-the-action

#### Scenario: PermittedCheckReturns

- **GIVEN** a principal with read on `/workspace/`
- **WHEN** `require_permission("/workspace/", namespace_id=namespace_id, principal_id=principal_id, operation="read")` is called
- **THEN** it returns `None`

#### Scenario: CheckMatchesOperationDecision

- **GIVEN** a principal with read but not write on `/workspace/`
- **WHEN** `require_permission` is called for `/workspace/a.md` with `operation="write"`, and `write` is called for the same path
- **THEN** both raise `PermissionDeniedError`

#### Scenario: RollbackToTombstoneAgreesPerType

- **GIVEN** a file `/w/a.md` whose version 2 is a tombstone and whose version 3 has content, and a principal with write but not delete on `/w/`
- **WHEN** the principal calls `require_permission` for `/w/a.md` with `operation="write"` and with `operation="delete"`, and calls `rollback` for `/w/a.md` with `target_version=2`
- **THEN** the `write` check returns `None`, the `delete` check raises `PermissionDeniedError`, and the rollback raises `PermissionDeniedError` and leaves the file unchanged

#### Scenario: ExecuteCheckNeedsReadOnCwd

- **GIVEN** a principal with execute but not read on `/w/`
- **WHEN** `require_permission` is called for `/w/` with `operation="execute"`, and `vfs.execute` is called with `cwd="/w/"`
- **THEN** both raise `PermissionDeniedError`, because a run reads its `cwd`

#### Scenario: HiddenTrashEntryCheckNotFound

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, a principal with read on `/` and a rule on `/secret/` that holds no operations, and a trash path `/.trash/<other-id>/plan.md` that no file holds
- **WHEN** the principal calls `require_permission` with `operation="read"` for each of the two trash paths
- **THEN** both calls raise `NotFoundError`

#### Scenario: TrashCheckMatchesRefusal

- **GIVEN** the displaced file above and a principal with every operation on `/`
- **WHEN** the principal calls `require_permission` for `/.trash/<id>/plan.md` with `operation="write"`, `"execute"`, and `"admin"`, and writes to, rolls back, runs code in, and grants on that path
- **THEN** each check raises `ValueError` with the message its operations raise, and with `operation="read"` or `operation="delete"` the check returns `None` and reading and deleting the entry succeed

#### Scenario: TrashDirectoryCheckFollowsReadableEntry

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, a principal that may read `/secret/`, and a principal that may not
- **WHEN** each principal calls `require_permission` for `/.trash/<id>/` with `operation="read"`
- **THEN** the check returns `None` for the first principal and raises `NotFoundError` for the second

#### Scenario: UnknownOperationRefused

- **GIVEN** any principal
- **WHEN** `require_permission` is called with `operation="rename"`
- **THEN** `ValueError` is raised before any storage access
