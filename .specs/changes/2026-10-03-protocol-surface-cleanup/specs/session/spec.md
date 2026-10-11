# Delta for Session

## MODIFIED Requirements

### Requirement: CdOperation

> Previously: `cd` checked permission through a private VFS method, so the check ran outside any VFS operation and produced no span; `cd` into the trash root failed for a principal that could read no entry in it.

The Session SHALL provide a `cd(path)` operation that updates `cwd`.
The path (absolute or relative) SHALL be resolved, then validated for read permission through the public VFS permission check (access-control `PermissionCheck`), so a `cd` is traced like any other VFS operation.
If the principal lacks read permission on the target, `PermissionDeniedError` SHALL be raised and `cwd` SHALL remain unchanged.
`cd` into the trash root `/.trash/` SHALL succeed for every principal (file-operations `TrashPrefix`).
A target below the trash root is a trash directory with no record of its own: `cd` into it SHALL succeed when it holds an entry the principal may read (access-control `InvisiblePruning`), and SHALL otherwise raise `NotFoundError`, the same error and message a trash directory that does not exist raises.

Serves: sandbox-calls-are-governed, grants-mean-what-they-say

#### Scenario: CdAbsolute

- **GIVEN** the principal has read permission on `"/workspace/"`
- **WHEN** `cd("/workspace/")` is called
- **THEN** `cwd` is updated to `"/workspace/"`

#### Scenario: CdRelative

- **GIVEN** `cwd` is `"/workspace/"` and the principal has read permission on `"/workspace/src/"`
- **WHEN** `cd("src/")` is called
- **THEN** `cwd` is updated to `"/workspace/src/"`

#### Scenario: CdPermissionDenied

- **GIVEN** the principal has no read permission on `"/secret/"`
- **WHEN** `cd("/secret/")` is called
- **THEN** `PermissionDeniedError` is raised and `cwd` is unchanged

#### Scenario: CdDotDot

- **GIVEN** `cwd` is `"/workspace/src/"`
- **WHEN** `cd("..")` is called
- **THEN** `cwd` is updated to `"/workspace/"`

#### Scenario: CdAtRoot

- **GIVEN** `cwd` is `"/"`
- **WHEN** `cd("..")` is called
- **THEN** `cwd` remains `"/"`

#### Scenario: CdIntoTrashDirectoryWithReadableEntry

- **GIVEN** a file displaced from `/secret/plan.md` to `/.trash/<id>/plan.md` and a principal with read permission on `/secret/`
- **WHEN** the principal calls `cd("/.trash/<id>/")`, then `cd("/.trash/")`
- **THEN** each call succeeds and `cwd` becomes the target

#### Scenario: CdIntoHiddenTrashDirectoryLooksMissing

- **GIVEN** the displaced file above and a principal with read permission on `/` and a rule on `/secret/` that holds no operations
- **WHEN** the principal calls `cd` on `/.trash/<id>/` and on a trash directory that does not exist
- **THEN** both raise `NotFoundError` with the same message apart from the path, and `cwd` is unchanged
- **AND** `cd("/.trash/")` succeeds for the same principal

#### Scenario: CdTraced

- **GIVEN** OTel is configured and the principal has read permission on `"/workspace/"`
- **WHEN** `cd("/workspace/")` is called
- **THEN** a `vfs.require_permission` span exists carrying vfs.path `"/workspace/"`, and every metadata store call the check makes is a child span of it

### Requirement: SessionProxiesVFS

> Previously: the Session did not expose a batched stat, the path lookup, or the permission check, and `stat` returned the file record without the current version's size.

The Session SHALL expose the same file operations as VFS (`read`, `write`, `delete`, `stat`, `stat_many`, `lookup`, `list`, `list_children`, `search`, `versions`, `rollback`, `copy`, `move`, `execute`), each resolving path arguments through `cwd` before delegating to the underlying VFS instance.
The Session SHALL expose the VFS permission check as `require_permission(path, *, operation)`, which resolves `path` through `cwd` and delegates to `VFS.require_permission` with the session's namespace and principal (access-control `PermissionCheck`).
The collection operations (`list`, `list_children`, `search`, `versions`) SHALL return the VFS's `Page` unchanged (file-operations `CollectionPaging`).
`stat` and `stat_many` SHALL return the VFS's `FileStat` values unchanged (file-operations `StatReportsCurrentSize`, `BatchedStat`), and `lookup` SHALL return the VFS's result unchanged (file-operations `PathLookup`).
`session.execute(code, ...)` SHALL resolve the caller's namespace and principal from the session context and delegate to `vfs.execute` with the session's current `cwd` as the `cwd` argument.
The `execute` permission check is performed inside `vfs.execute`, not on the `Session`; the `FsOperations` instance is constructed inside `vfs.execute`, not on the `Session`.

Serves: sandbox-calls-are-governed

#### Scenario: AllPathArgsResolved

- **GIVEN** `cwd` is `"/workspace/"`
- **WHEN** a principal calls `session.list("src/")` (relative)
- **THEN** the VFS receives `list("/workspace/src/")`

#### Scenario: CopyBothPathsResolved

- **GIVEN** `cwd` is `"/workspace/"`
- **WHEN** a principal calls `session.copy("a.py", "../archive/a.py")`
- **THEN** the VFS receives `copy("/workspace/a.py", "/archive/a.py")`

#### Scenario: SessionRequirePermissionResolved

- **GIVEN** `cwd` is `"/workspace/"`
- **WHEN** a principal calls `session.require_permission("src/a.py", operation="write")`
- **THEN** the VFS receives `require_permission(namespace_id, "/workspace/src/a.py", principal_id=..., operation="write")` with the session's namespace and principal

#### Scenario: SessionLookupResolved

- **GIVEN** `cwd` is `"/workspace/"`
- **WHEN** a principal calls `session.lookup("src/")`
- **THEN** the VFS receives `lookup(namespace_id, "/workspace/src/", principal_id=...)` with the session's namespace and principal

#### Scenario: SessionExecuteProxiesToVfs

- **GIVEN** a `Session` constructed with `namespace_id` and `principal_id`
- **WHEN** `session.execute(code, provider_name="monty", ...)` is called
- **THEN** `vfs.execute(code, namespace_id=session.namespace_id, principal_id=session.principal_id, cwd=session.cwd, ...)` is invoked

#### Scenario: SessionCollectionsReturnPage

- **GIVEN** a `Session` over a namespace with files and version history
- **WHEN** `list`, `list_children`, `search`, and `versions` are called through the session, with and without `limit`
- **THEN** each returns a `Page` with `items`, `next_cursor`, and `truncated_by`

#### Scenario: SessionStatReportsSize

- **GIVEN** `cwd` is `"/w/"` and a readable file `/w/a.txt` whose current version holds 5 bytes
- **WHEN** a principal calls `session.stat("a.txt")` and `session.stat_many(["a.txt"])`
- **THEN** both report `size` 5 for `/w/a.txt`

### Requirement: SessionSearch

> Previously: the requirement showed `session.search(query, scope, search_type, find_predicates=None)` with `scope` and `search_type` positional.

The `Session.search` method SHALL accept a `find_predicates` passthrough parameter: `session.search(query, *, scope, search_type, find_predicates=None, match_mode=FullTextMatchMode.ALL, recursive=True, limit=None, cursor=None)`.
Every parameter after `query` SHALL be keyword-only.
The `find_predicates` value SHALL be forwarded to the underlying `vfs.search` call unchanged; all other parameters and behavior are unchanged.

Serves: examples-run-as-written

#### Scenario: FindPredicatesPassthrough

- **GIVEN** a `Session` and a `FindPredicates` value
- **WHEN** `session.search(query, scope=scope, search_type=SearchType.FIND, find_predicates=pred)` is called
- **THEN** `vfs.search` is invoked with the same `find_predicates` value forwarded unchanged

#### Scenario: PositionalScopeRefused

- **GIVEN** a `Session`
- **WHEN** `session.search("*.py", "/src/", SearchType.GLOB)` is called with the scope and search type as positional arguments
- **THEN** `TypeError` is raised
