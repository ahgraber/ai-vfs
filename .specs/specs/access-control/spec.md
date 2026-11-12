# Access Control — Spec

> **Why (trust thesis):** default-deny, path-prefix permissions, and invisible pruning are the _isolation_ facet of `NORTH-STAR.md` principle 2 (trust) — they make delegating write access to a non-deterministic agent defensible. The rationale lives in the north star; this spec is the contract.

## Purpose

An agent given write access to a workspace must reach only what the operator granted, and must not learn what lies outside that grant.
This capability covers default deny, path-prefix permissions, invisible pruning, the namespace boundary, the operation types, permission granting, a permission check that answers as the operation would, and human-friendly names for identifiers.

## Requirements

### Requirement: DefaultDeny

The system SHALL deny all operations for a principal that has no matching permission entry.

#### Scenario: NoPrincipalPermission

- **GIVEN** a principal with no permissions on a namespace
- **WHEN** the principal attempts to read any path
- **THEN** a PermissionDeniedError is raised

### Requirement: PathPrefixPermissions

The system SHALL evaluate permissions by matching the requested path against permission entries' `path_prefix` fields using **segment-boundary precision**, with most-specific-prefix-first (longest prefix) ordering.

A prefix P matches path X if and only if:

- `X == P` (exact match — covers single-file grants), or
- `X` starts with `P + "/"` when P does not end with `"/"`, or
- `X` starts with `P` when P already ends with `"/"`.

This ensures that a grant on `/work` covers `/work` and `/work/file.txt` but does **not** cover `/workspace/file.txt`.

The system SHALL validate that any `path_prefix` stored via `set_permission` or `grant` is canonical (absolute and normpath-equal after stripping at most one trailing `"/"`), raising `ValueError` otherwise.

#### Scenario: MostSpecificPrefixWins

- **GIVEN** principal has read-only on "/" and read-write on "/workspace/"
- **WHEN** the principal writes to "/workspace/file.txt"
- **THEN** the write is allowed (the /workspace/ rule is more specific)

#### Scenario: BroadRuleApplies

- **GIVEN** principal has read-only on "/" and read-write on "/workspace/"
- **WHEN** the principal writes to "/config.yaml"
- **THEN** the write is denied (only the broad "/" rule matches, which is read-only)

#### Scenario: SegmentBoundaryNotBypassed

- **GIVEN** principal has read-write on "/work"
- **WHEN** the principal attempts to read "/workspace/file.txt"
- **THEN** the read is denied (the "/work" grant does not cover "/workspace/")

#### Scenario: ExactGrantCoversFile

- **GIVEN** principal has read-write on "/work"
- **WHEN** the principal reads "/work"
- **THEN** the read is allowed (exact match on the grant path)

#### Scenario: DirectoryGrantCoversChildren

- **GIVEN** principal has read-write on "/work/"
- **WHEN** the principal reads "/work/file.txt"
- **THEN** the read is allowed (path falls under the /work/ subtree)

### Requirement: InvisiblePruning

The system SHALL exclude unauthorized paths from list and stat results.
An agent SHALL NOT be able to discover or reference paths it cannot read.
For any principal and any set of candidate paths, the visible subset produced by pruning SHALL equal the set of candidates for which the principal's read permission check passes (`PermissionCheck`).
The same rules, evaluated once for the whole candidate set or once per candidate, SHALL yield the same visible set.
The equivalence SHALL hold wherever pruning is evaluated, including inside a metadata store query that selects a page of list entries, child entries, search candidates, or search occurrences.
A file in the trash prefix (file-operations `TrashPrefix`) SHALL be visible to a principal if and only if the principal currently has read permission on the path the file owned before displacement, so a later change to the rules on that path applies to the file in the trash.
A permission rule whose path prefix lies in the trash prefix, which the VFS does not create, SHALL NOT affect the visibility of any file or the permission decision of any file operation, including a directory move.
Because that decision depends on the entry itself, an operation addressed to a trash path that the principal may not use SHALL fail exactly as one addressed to a trash path that does not exist, with `NotFoundError`, so the outcome never reveals which trash entries exist.

#### Scenario: ListExcludesUnauthorized

- **GIVEN** files /public/a.txt and /secret/b.txt exist
- **WHEN** a principal with read permission only on /public/ lists /
- **THEN** only /public/a.txt appears; /secret/b.txt is invisible

#### Scenario: SearchScopedToPermissions

- **GIVEN** files matching a search query exist in both /public/ and /secret/
- **WHEN** a principal with read permission only on /public/ searches
- **THEN** only matches in /public/ are returned

#### Scenario: AggregatePruningMatchesPerPathCheck

- **GIVEN** a principal with read on `/`, no operations on `/secret/`, and read on `/secret/shared/`, and 1000 candidate paths spread across those prefixes
- **WHEN** the candidates are pruned for a list or search
- **THEN** the visible set equals the set of candidates for which the read permission check individually passes, including `/secret/shared/*` and excluding every other `/secret/*`

#### Scenario: StorePrunedSearchMatchesPerPathCheck

- **GIVEN** the principal and grants above, and identical content at 1000 paths spread across those prefixes, on a store with and on a store without `NativeTextSearch`
- **WHEN** the principal runs GLOB and REGEX searches that match every path on both stores, and a FULLTEXT search that matches every path on the store with `NativeTextSearch`, and pages each to its last page
- **THEN** for each search the set of result paths equals the set of paths for which the read permission check individually passes

#### Scenario: TrashVisibilityFollowsFormerPath

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md`, principal A with read on `/secret/`, and principal B with read on `/` and a rule on `/secret/` that holds no operations
- **WHEN** each principal lists `/.trash/` recursively
- **THEN** A sees `/.trash/<id>/plan.md` and B does not

#### Scenario: TrashSearchVisibilityFollowsFormerPath

- **GIVEN** the displaced file and principals above, with content that a REGEX query matches
- **WHEN** each principal searches `/.trash/` with that query
- **THEN** A receives the match at `/.trash/<id>/plan.md` and B receives no result for it

#### Scenario: HiddenTrashEntryIndistinguishableFromMissing

- **GIVEN** the displaced file and principal B above, and a trash path `/.trash/<other-id>/plan.md` that no file holds
- **WHEN** B stats, reads, lists versions of, or moves out each of the two trash paths
- **THEN** both attempts raise `NotFoundError` with the same message apart from the path

#### Scenario: StoredTrashRuleExposesNothing

- **GIVEN** the displaced file and principal B above, and a rule written directly to the metadata store that gives B read on `/.trash/`
- **WHEN** B searches `/.trash/` and stats `/.trash/<id>/plan.md`
- **THEN** the search returns no result for the entry and the stat raises `NotFoundError`

#### Scenario: TrashRootSpellingsDecideAlike

- **GIVEN** a principal holding every operation through rules written directly to the metadata store on `/.trash` and on `/.trash/`
- **WHEN** `require_permission` is called on `/.trash` and on `/.trash/` with each operation type
- **THEN** both paths get the same decision: `read` passes, and every other operation raises the same error

#### Scenario: TrashRuleIgnoredByDirectoryMove

- **GIVEN** a principal with read, write, and delete on `/`, a file at `/a/f.md`, and a rule written directly to the metadata store that gives the principal only read on `/.trash/`
- **WHEN** the principal moves `/a/` to `/`
- **THEN** the move succeeds and the file is at `/f.md`

### Requirement: NamespaceBoundary

The system SHALL enforce complete isolation between namespaces.
Cross-namespace access requires an explicit permission entry for the foreign namespace.

> **Accepted risk:** Content-addressed blobs and `search_text_artifacts` are shared across
> namespaces at rest, so a successful idempotent `put`'s timing is observable as a
> cross-namespace existence oracle. Physical-row namespace isolation is deferred; this is
> accepted at the same level as the shared-at-rest content model.

#### Scenario: CrossNamespaceDenied

- **GIVEN** principal has permissions only in namespace A
- **WHEN** the principal attempts any operation in namespace B
- **THEN** a PermissionDeniedError is raised

### Requirement: OperationGranularity

The system SHALL support the following operation types: read, write, delete, execute, and admin.
The admin operation SHALL grant permission management on the associated subtree.
The system SHALL enforce the `execute` permission at the `vfs.execute` entry point.
A principal that does not have `execute` permission on the provided `cwd` SHALL cause `vfs.execute` to raise `PermissionDeniedError` before the provider is resolved and before any code runs or any file is touched, consistent with every other VFS operation.
All other operation types (`read`, `write`, `delete`, `admin`) are unchanged.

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

### Requirement: PermissionGranting

The system SHALL allow principals with admin permission on a path prefix to grant or modify permissions on that subtree.
The system SHALL deny permission-granting attempts by principals that lack admin on the target subtree.
The system SHALL refuse a grant that names an operation outside the operation types (`OperationGranularity`) with `ValueError`, before the admin check and before any storage access; the message SHALL name each unknown operation.
The system SHALL refuse a grant whose path prefix lies in the trash prefix (file-operations `TrashPrefix`) with `ValueError`, before the admin check and before any storage access, because a trash entry keeps the access of the path it held before displacement (`InvisiblePruning`).
The message SHALL tell the caller to restore the file by moving it out of the trash and to grant access on the path it was restored to; for a prefix that names a trash entry it SHALL name the entry's file name, and it SHALL name no other path.
A path prefix that only resembles the trash prefix (`/.trashy/`, `/x/.trash/`) SHALL be granted as usual.
The system SHALL provide a one-time bootstrap mechanism to create the initial admin in an empty namespace, since admin-gated granting is otherwise unreachable from a permissionless starting state.
Of concurrent bootstrap calls on one namespace that has no admin, exactly one SHALL succeed; every other SHALL be refused with `PermissionDeniedError` and SHALL store no permission.

#### Scenario: GrantPermission

- **GIVEN** a principal with admin on /
- **WHEN** that principal grants read+write on /workspace/ to another principal
- **THEN** the other principal can read and write under /workspace/

#### Scenario: NonAdminCannotGrant

- **GIVEN** a principal with read+write but no admin on /workspace/
- **WHEN** that principal attempts to grant any operation on /workspace/ to another principal
- **THEN** a PermissionDeniedError is raised and the permissions table is unchanged

#### Scenario: TrashGrantRefused

- **GIVEN** any principal, with or without admin anywhere
- **WHEN** it grants any operation on `/.trash`, `/.trash/`, `/.trash/<id>/`, or `/.trash/<id>/plan.md`
- **THEN** `ValueError` is raised before any storage access, no permission is stored, and for `/.trash/<id>/plan.md` the message reads "plan.md is in the trash.
  Restore it by moving it out of the trash, then grant access on the path you restored it to."

#### Scenario: GrantBesideTrashAccepted

- **GIVEN** a principal with admin on /
- **WHEN** it grants read on `/.trashy/` to another principal
- **THEN** the grant is stored

#### Scenario: BootstrapInitialAdmin

- **GIVEN** a namespace with no admin principals
- **WHEN** a caller invokes the bootstrap mechanism to grant admin on / to a principal
- **THEN** that principal holds admin on / and can subsequently grant further permissions via the normal admin-gated path
- **AND** subsequent bootstrap invocations on the same namespace are rejected (single-use guard)

#### Scenario: UnknownOperationRefused

- **GIVEN** a principal with admin on /
- **WHEN** it grants operations `read` and `erase` on `/workspace/` to another principal
- **THEN** `ValueError` naming `erase` is raised, and no permission is stored

#### Scenario: ConcurrentBootstrapOneWins

- **GIVEN** a namespace with no admin principals
- **WHEN** two callers invoke the bootstrap mechanism at once, for principals P and Q
- **THEN** exactly one call succeeds, the other raises PermissionDeniedError, and exactly one of P and Q holds admin on /

### Requirement: HumanFriendlyNames

The system SHALL maintain a names table mapping entity identifiers (UUID4 or ULID, depending on the entity type's privacy classification) to human-friendly display names for namespaces, principals, and other entities.
The VFS API SHALL expose a `resolve_name` helper that returns the underlying identifier (or `None`) for a given entity type and display name.
Callers are responsible for translating display names to identifiers at their own boundary before invoking other VFS operations.
The names table stores identifiers as opaque text regardless of format.

> **Note:** VFS operations (`stat`, `read`, `write`, etc.) accept raw identifiers only.
> Auto-resolution of display names at the operation boundary is not implemented; the lookup-helper pattern is the explicit, predictable primitive.
> A higher-level service surface (Phase 3 RPC/MCP layer) may add request-time name resolution above this API.

#### Scenario: ResolveNameToULID

- **GIVEN** a namespace with ULID `"01JQX..."` and `display_name="my-workspace"`
- **WHEN** a name lookup for `"my-workspace"` is performed
- **THEN** the ULID `"01JQX..."` is returned

#### Scenario: ResolveNameToUUID4

- **GIVEN** a principal with UUID4 `"550e8400-..."` and `display_name="agent-bob"`
- **WHEN** a name lookup for `"agent-bob"` is performed
- **THEN** the UUID4 `"550e8400-..."` is returned

### Requirement: PermissionCheck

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
