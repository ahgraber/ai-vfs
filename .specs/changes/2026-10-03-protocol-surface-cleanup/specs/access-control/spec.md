# Delta for Access Control

## ADDED Requirements

### Requirement: PermissionCheck

`VFS.require_permission(namespace_id, path, *, principal_id, operation)` SHALL return `None` when the principal may perform `operation` on `path`.
Otherwise it SHALL raise the error that a VFS operation of that type raises for that principal and path: `PermissionDeniedError`, or `NotFoundError` for a trash path that the principal may not use or that no file holds (`InvisiblePruning`).
For every principal and path, its decision SHALL equal the permission decision of a VFS operation that addresses that single path with that operation type (for example `stat`, `read`, `versions`, `write`, `rollback`, `delete`, and `cd`).
It makes no claim about operations that decide over a set of paths: a directory move checks the whole subtree, and a listing hides what the principal may not read instead of raising.
`operation` SHALL be one of the operation types of `OperationGranularity`; any other value SHALL be refused with `ValueError` before any storage access.
`path` SHALL be canonical (file-operations `AbsolutePathsOnly`).
Each call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

Serves: sandbox-calls-are-governed

#### Scenario: PermittedCheckReturns

- **GIVEN** a principal with read on `/workspace/`
- **WHEN** `require_permission(namespace_id, "/workspace/", principal_id=principal_id, operation="read")` is called
- **THEN** it returns `None`

#### Scenario: CheckMatchesOperationDecision

- **GIVEN** a principal with read but not write on `/workspace/`
- **WHEN** `require_permission` is called for `/workspace/a.md` with `operation="write"`, and `write` is called for the same path
- **THEN** both raise `PermissionDeniedError`

#### Scenario: HiddenTrashEntryCheckNotFound

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, a principal with read on `/.trash/` but not on `/secret/`, and a trash path `/.trash/<other-id>/plan.md` that no file holds
- **WHEN** the principal calls `require_permission` with `operation="read"` for each of the two trash paths
- **THEN** both calls raise `NotFoundError`

#### Scenario: UnknownOperationRefused

- **GIVEN** any principal
- **WHEN** `require_permission` is called with `operation="rename"`
- **THEN** `ValueError` is raised before any storage access

## MODIFIED Requirements

### Requirement: OperationGranularity

> Previously: the `ExecutePermissionEnforced` scenario showed `vfs.execute` with `principal_id` as a positional argument.

The system SHALL support the following operation types: read, write, delete, execute, and admin.
The admin operation SHALL grant permission management on the associated subtree.
The system SHALL enforce the `execute` permission at the `vfs.execute` entry point.
A principal that does not have `execute` permission on the provided `cwd` SHALL cause `vfs.execute` to raise `PermissionDeniedError` before any session, `FsOperations`, or provider is constructed — consistent with every other VFS operation.
All other operation types (`read`, `write`, `delete`, `admin`) are unchanged.

Serves: examples-run-as-written

#### Scenario: ReadOnlyPrincipal

- **GIVEN** a principal with only {read} operations
- **WHEN** the principal attempts a write
- **THEN** a PermissionDeniedError is raised

#### Scenario: ExecutePermissionEnforced

- **GIVEN** a principal with `{read, write}` but not `{execute}` on `/workspace/`
- **WHEN** `vfs.execute(code, namespace_id, principal_id=principal_id, provider_name="monty", cwd="/workspace/")` is called
- **THEN** `PermissionDeniedError` is raised immediately — no session is created, no FsOperations
  is constructed, and no provider dispatch occurs

#### Scenario: ExecutePermissionStorable

- **GIVEN** an admin grants {execute} on /workspace/ to a principal
- **WHEN** the permission is persisted and queried
- **THEN** the {execute} operation is present in the stored operations set
