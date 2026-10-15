# Delta for Access Control

## MODIFIED Requirements

### Requirement: OperationGranularity

> Previously: the requirement and a scenario named the internal objects that `vfs.execute` does not construct when it refuses a run.

The system SHALL support the following operation types: read, write, delete, execute, and admin.
The admin operation SHALL grant permission management on the associated subtree.
The system SHALL enforce the `execute` permission at the `vfs.execute` entry point.
A principal that does not have `execute` permission on the provided `cwd` SHALL cause `vfs.execute` to raise `PermissionDeniedError` before the provider is resolved and before any code runs or any file is touched, consistent with every other VFS operation.
All other operation types (`read`, `write`, `delete`, `admin`) are unchanged.

Serves: specs-survive-refactors

#### Scenario: ReadOnlyPrincipal

- **GIVEN** a principal with only {read} operations
- **WHEN** the principal attempts a write
- **THEN** a PermissionDeniedError is raised

#### Scenario: ExecutePermissionEnforced

- **GIVEN** a principal with `{read, write}` but not `{execute}` on `/workspace/`
- **WHEN** `vfs.execute(code, namespace_id, principal_id=principal_id, provider_name="monty", cwd="/workspace/")` is called
- **THEN** `PermissionDeniedError` is raised, no code runs, and no file is touched

#### Scenario: ExecutePermissionStorable

- **GIVEN** an admin grants {execute} on /workspace/ to a principal
- **WHEN** the permission is persisted and queried
- **THEN** the {execute} operation is present in the stored operations set

### Requirement: PermissionCheck

> Previously: one sentence stated the trash refusals and "before any storage access" together, so the phrase could be read as covering every check on a trash path.

`VFS.require_permission(namespace_id, path, *, principal_id, operation)` SHALL return `None` when the principal may perform `operation` on `path`.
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

Serves: specs-survive-refactors

#### Scenario: PermittedCheckReturns

- **GIVEN** a principal with read on `/workspace/`
- **WHEN** `require_permission(namespace_id, "/workspace/", principal_id=principal_id, operation="read")` is called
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

### Requirement: InvisiblePruning

> Previously: the requirement and two scenarios used the metadata store's `check_permission` as the per-path reference decision.

The system SHALL exclude unauthorized paths from list and stat results.
An agent SHALL NOT be able to discover or reference paths it cannot read.
For any principal and any set of candidate paths, the visible subset produced by pruning SHALL equal the set of candidates for which the principal's read permission check passes (`PermissionCheck`).
The same rules, evaluated once for the whole candidate set or once per candidate, SHALL yield the same visible set.
The equivalence SHALL hold wherever pruning is evaluated, including inside a metadata store query that selects a page of list entries, child entries, search candidates, or search occurrences.
A file in the trash prefix (file-operations `TrashPrefix`) SHALL be visible to a principal if and only if the principal currently has read permission on the path the file owned before displacement, so a later change to the rules on that path applies to the file in the trash.
A permission rule whose path prefix lies in the trash prefix, which the VFS does not create, SHALL NOT affect the visibility of any file or the permission decision of any file operation, including a directory move.
Because that decision depends on the entry itself, an operation addressed to a trash path that the principal may not use SHALL fail exactly as one addressed to a trash path that does not exist, with `NotFoundError`, so the outcome never reveals which trash entries exist.

Serves: specs-survive-refactors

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
