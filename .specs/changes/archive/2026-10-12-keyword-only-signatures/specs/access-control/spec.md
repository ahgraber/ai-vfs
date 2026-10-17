# Delta for Access Control

## MODIFIED Requirements

### Requirement: OperationGranularity

> Previously: a scenario passed `namespace_id` to `vfs.execute` by position.

The system SHALL support the following operation types: read, write, delete, execute, and admin.
The admin operation SHALL grant permission management on the associated subtree.
The system SHALL enforce the `execute` permission at the `vfs.execute` entry point.
A principal that does not have `execute` permission on the provided `cwd` SHALL cause `vfs.execute` to raise `PermissionDeniedError` before the provider is resolved and before any code runs or any file is touched, consistent with every other VFS operation.
All other operation types (`read`, `write`, `delete`, `admin`) are unchanged.

Serves: calls-name-their-values

#### Scenario: ReadOnlyPrincipal

- **GIVEN** a principal with only {read} operations
- **WHEN** the principal attempts a write
- **THEN** a PermissionDeniedError is raised

#### Scenario: ExecutePermissionEnforced

- **GIVEN** a principal with `{read, write}` but not `{execute}` on `/workspace/`
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="monty", cwd="/workspace/")` is called
- **THEN** `PermissionDeniedError` is raised, no code runs, and no file is touched

#### Scenario: ExecutePermissionStorable

- **GIVEN** an admin grants {execute} on /workspace/ to a principal
- **WHEN** the permission is persisted and queried
- **THEN** the {execute} operation is present in the stored operations set

### Requirement: HumanFriendlyNames

> Previously: the requirement stated the helper as `resolve_name(entity_type, display_name)`, although `display_name` is keyword-only.

The system SHALL maintain a names table mapping entity identifiers (UUID4 or ULID, depending on the entity type's privacy classification) to human-friendly display names for namespaces, principals, and other entities.
The VFS API SHALL expose a `resolve_name` helper that returns the underlying identifier (or `None`) for a given entity type and display name.
Callers are responsible for translating display names to identifiers at their own boundary before invoking other VFS operations.
The names table stores identifiers as opaque text regardless of format.

> **Note:** VFS operations (`stat`, `read`, `write`, etc.) accept raw identifiers only.
> Auto-resolution of display names at the operation boundary is not implemented; the lookup-helper pattern is the explicit, predictable primitive.
> A higher-level service surface (Phase 3 RPC/MCP layer) may add request-time name resolution above this API.

Serves: calls-name-their-values

#### Scenario: ResolveNameToULID

- **GIVEN** a namespace with ULID `"01JQX..."` and `display_name="my-workspace"`
- **WHEN** a name lookup for `"my-workspace"` is performed
- **THEN** the ULID `"01JQX..."` is returned

#### Scenario: ResolveNameToUUID4

- **GIVEN** a principal with UUID4 `"550e8400-..."` and `display_name="agent-bob"`
- **WHEN** a name lookup for `"agent-bob"` is performed
- **THEN** the UUID4 `"550e8400-..."` is returned

### Requirement: PermissionCheck

> Previously: the requirement restated the signature `VFS.require_permission(namespace_id, path, *, principal_id, operation)`, and a scenario passed the namespace and path by position.

`VFS.require_permission` SHALL return `None` when the principal may perform `operation` on `path`.
Otherwise it SHALL raise the error that a VFS operation of that type raises for that principal and path: `PermissionDeniedError`, or `NotFoundError` for a trash path that the principal may not use or that no file holds (`InvisiblePruning`).
For a path in the trash prefix, `operation="write"` SHALL raise the `ValueError` that writing into the trash raises, `operation="execute"` SHALL raise the `ValueError` that running code there raises (file-operations `TrashPrefix`), and `operation="admin"` SHALL raise the `ValueError` that granting on that path raises (`PermissionGranting`), each with the same message.
These three refusals depend only on the path and SHALL be raised before any storage access.
A `read` or `delete` check on a path below the trash root depends on the stored entries.
The `read` check for a directory below the trash root, as for `cd` into it (session `CdOperation`), passes exactly when the directory holds an entry the principal may read.
For every principal and path, its decision SHALL equal the permission decision of a VFS operation that addresses that single path with that operation type (for example `stat`, `read`, `versions`, `write`, `rollback`, `delete`, and `cd`).
It makes no claim about operations that decide over a set of paths: a directory move checks the whole subtree, and a listing hides what the principal may not read instead of raising.
`operation` SHALL be one of the operation types of `OperationGranularity`; any other value SHALL be refused with `ValueError` before any storage access.
`path` SHALL be canonical (file-operations `AbsolutePathsOnly`).
Each call SHALL be one VFS operation (observability `OTelSpansOnAllOperations`).

Serves: calls-name-their-values

#### Scenario: PermittedCheckReturns

- **GIVEN** a principal with read on `/workspace/`
- **WHEN** `require_permission("/workspace/", namespace_id=namespace_id, principal_id=principal_id, operation="read")` is called
- **THEN** it returns `None`

#### Scenario: CheckMatchesOperationDecision

- **GIVEN** a principal with read but not write on `/workspace/`
- **WHEN** `require_permission` is called for `/workspace/a.md` with `operation="write"`, and `write` is called for the same path
- **THEN** both raise `PermissionDeniedError`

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
