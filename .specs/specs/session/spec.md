# Session — Spec

## Purpose

Agents and sandboxes work as a shell user does: in one place, with relative paths.
This capability defines the session that binds one principal and one namespace to a current working directory, path resolution that cannot leave the namespace root, `cd` and `pwd`, and the session's proxies to the VFS operations.

## Requirements

### Requirement: CWDState

A Session SHALL maintain a current working directory (`cwd`) scoped within a single namespace.
The `cwd` SHALL default to `"/"` on construction and SHALL always be an absolute path.

#### Scenario: DefaultCWD

- **GIVEN** a new Session is constructed with a namespace and principal
- **WHEN** `pwd()` is called immediately
- **THEN** `"/"` is returned

#### Scenario: CWDIsAbsolute

- **GIVEN** any Session state
- **WHEN** `cwd` is inspected
- **THEN** it begins with `"/"`

### Requirement: RelativePathResolution

The Session SHALL resolve all path arguments against the current `cwd`.
Absolute paths SHALL pass through unchanged (after normalization).
Relative paths SHALL be joined with `cwd` and normalized using POSIX path semantics.

#### Scenario: RelativePathResolved

- **GIVEN** `cwd` is `"/src/"` and a readable file `"/src/utils.py"`
- **WHEN** a principal reads `"./utils.py"`
- **THEN** the content of `"/src/utils.py"` is returned

#### Scenario: DotDotResolved

- **GIVEN** `cwd` is `"/src/app/"`
- **WHEN** a principal writes to `"../config.py"`
- **THEN** `"/src/config.py"` holds the written content

#### Scenario: AbsolutePathPassthrough

- **GIVEN** `cwd` is `"/src/"` and a readable file `"/data/file.txt"`
- **WHEN** a principal stats `"/data/file.txt"`
- **THEN** the returned stat is for `"/data/file.txt"` (unchanged)

### Requirement: PathTraversalPrevention

The path resolution algorithm SHALL guarantee resolved paths cannot escape the namespace root `"/"`.
Traversal above `"/"` SHALL be silently clamped (POSIX normpath behavior: `normpath("/../x") == "/x"`).

#### Scenario: TraversalClampedAtRoot

- **GIVEN** `cwd` is `"/"`
- **WHEN** a principal accesses `"../../../../etc/passwd"`
- **THEN** the resolved path is `"/etc/passwd"` (not above `"/"`)
- **AND** the VFS permission check determines whether access is allowed

### Requirement: CdOperation

The Session SHALL provide a `cd(path)` operation that updates `cwd`.
The path (absolute or relative) SHALL be resolved, then validated for read permission as access-control `PermissionCheck` decides it, and the check SHALL be traced like any other VFS operation.
If the principal lacks read permission on the target, `PermissionDeniedError` SHALL be raised and `cwd` SHALL remain unchanged.
`cd` into the trash root `/.trash/` SHALL succeed for every principal (file-operations `TrashPrefix`).
A target below the trash root is a trash directory with no record of its own: `cd` into it SHALL succeed when it holds an entry the principal may read (access-control `InvisiblePruning`), and SHALL otherwise raise `NotFoundError`, the same error and message a trash directory that does not exist raises.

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
- **THEN** a VFS operation span exists carrying vfs.path `"/workspace/"`, and every metadata store call is a child span of it, or of the store call span that made it

### Requirement: PwdOperation

The Session SHALL provide a `pwd()` operation that returns the current `cwd` string.

#### Scenario: PwdReflectsCd

- **GIVEN** `cd("/workspace/")` was called successfully
- **WHEN** `pwd()` is called
- **THEN** `"/workspace/"` is returned

### Requirement: SessionProxiesVFS

The Session SHALL expose the same file operations as VFS (`read`, `write`, `delete`, `stat`, `stat_many`, `lookup`, `list`, `list_children`, `search`, `versions`, `rollback`, `copy`, `move`, `execute`), each behaving as the VFS operation of the same name called with its path arguments resolved against `cwd`.
The Session SHALL expose the VFS permission check as `require_permission(path, *, operation)`, which SHALL behave as `VFS.require_permission` called with `path` resolved against `cwd` and the session's namespace and principal (access-control `PermissionCheck`).
The collection operations (`list`, `list_children`, `search`, `versions`) SHALL return the VFS's `Page` unchanged (file-operations `CollectionPaging`).
`stat` and `stat_many` SHALL return the VFS's `FileStat` values unchanged (file-operations `StatReportsCurrentSize`, `BatchedStat`), and `lookup` SHALL return the VFS's result unchanged (file-operations `PathLookup`).
`session.execute(code, ...)` SHALL behave as `vfs.execute` called with the session's namespace, principal, and current `cwd`, including its permission checks and error results (execution `VfsExecutePermission`, `VfsExecuteErrorTranslation`).

#### Scenario: AllPathArgsResolved

- **GIVEN** `cwd` is `"/workspace/"` and readable files under `"/workspace/src/"`
- **WHEN** a principal calls `session.list("src/")` (relative)
- **THEN** the result equals the VFS's `list("/workspace/src/")` for the same principal

#### Scenario: CopyBothPathsResolved

- **GIVEN** `cwd` is `"/workspace/"` and a readable file `"/workspace/a.py"`
- **WHEN** a principal calls `session.copy(src="a.py", dst="../archive/a.py")`
- **THEN** `"/archive/a.py"` holds the content of `"/workspace/a.py"`, and `"/workspace/a.py"` is unchanged

#### Scenario: SessionRequirePermissionResolved

- **GIVEN** `cwd` is `"/workspace/"` and the principal may write only under `"/workspace/src/"`
- **WHEN** a principal calls `session.require_permission("src/a.py", operation="write")`
- **THEN** the call returns without error, as `VFS.require_permission` does for `"/workspace/src/a.py"` with the session's namespace and principal

#### Scenario: SessionLookupResolved

- **GIVEN** `cwd` is `"/workspace/"` and a readable file `"/workspace/src/a.py"`
- **WHEN** a principal calls `session.lookup("src/")`
- **THEN** the result equals the VFS's `lookup` of `"/workspace/src/"` with the session's namespace and principal: a directory entry for `"/workspace/src/"`

#### Scenario: SessionExecuteProxiesToVfs

- **GIVEN** a `Session` constructed with `namespace_id` and `principal_id`
- **WHEN** `session.execute(code, provider_name="monty", ...)` is called
- **THEN** the code runs in the session's namespace as the session's principal, with `cwd` equal to `session.cwd` (the execute audit event records that principal and cwd)

#### Scenario: SessionCollectionsReturnPage

- **GIVEN** a `Session` over a namespace with files and version history
- **WHEN** `list`, `list_children`, `search`, and `versions` are called through the session, with and without `limit`
- **THEN** each returns a `Page` with `items`, `next_cursor`, and `truncated_by`

#### Scenario: SessionStatReportsSize

- **GIVEN** `cwd` is `"/w/"` and a readable file `/w/a.txt` whose current version holds 5 bytes
- **WHEN** a principal calls `session.stat("a.txt")` and `session.stat_many(["a.txt"])`
- **THEN** both report `size` 5 for `/w/a.txt`

### Requirement: SessionSearch

The `Session.search` method SHALL accept a `find_predicates` passthrough parameter: `session.search(query, *, scope, search_type, find_predicates=None, match_mode=FullTextMatchMode.ALL, recursive=True, limit=None, cursor=None)`.
Every parameter after `query` SHALL be keyword-only.
A search through the session with a `find_predicates` value SHALL return what `vfs.search` returns with that value for the same resolved scope; all other parameters and behavior are unchanged.

#### Scenario: FindPredicatesPassthrough

- **GIVEN** a `Session`, a `FindPredicates` value, and files in scope that it does and does not select
- **WHEN** `session.search(query, scope=scope, search_type=SearchType.FIND, find_predicates=pred)` is called
- **THEN** the result holds exactly the files `vfs.search` returns for the same scope and `find_predicates` value

#### Scenario: PositionalScopeRefused

- **GIVEN** a `Session`
- **WHEN** `session.search("*.py", "/src/", SearchType.GLOB)` is called with the scope and search type as positional arguments
- **THEN** `TypeError` is raised

### Requirement: PublicApiSurface

The package SHALL expose `Session` and `resolve_path` as top-level imports from `vfs` so callers can construct a session without reaching into submodules.

#### Scenario: TopLevelImport

- **GIVEN** the `vfs` package is installed
- **WHEN** a caller executes `from vfs import Session, resolve_path`
- **THEN** the import succeeds and both names are present in `vfs.__all__`

### Requirement: IterateAll

`VFS` and `Session` SHALL provide `iter_list`, `iter_children`, `iter_search`, and `iter_versions`, each an asynchronous iterator over the items of the corresponding operation (`list`, `list_children`, `search`, `versions`) with the same arguments other than `limit` and `cursor`.
Each iterator SHALL yield the items that paging the operation from its first page to its last page returns, in the same order, and SHALL stop after the last page.
Each iterator SHALL fetch a page only when the consumer asks for an item beyond the pages already fetched, so a consumer that stops early causes no further page requests.
The iterators SHALL take no total cap; a consumer bounds the result by stopping.

#### Scenario: IterListSpansPages

- **GIVEN** five readable files under `/data/` and a list page size of 2
- **WHEN** a principal consumes `session.iter_list("/data/", recursive=True)`
- **THEN** all five files are yielded once each, in path order

#### Scenario: IterListExcludesUnreadable

- **GIVEN** files under `/data/public/` and `/data/secret/`, and a principal with read permission only on `/data/public/`
- **WHEN** the principal consumes `session.iter_list("/data/", recursive=True)`
- **THEN** only the `/data/public/` files are yielded

#### Scenario: IterStopsEarly

- **GIVEN** 1,000 readable files under `/data/` and a list page size of 100
- **WHEN** a principal consumes 5 items of `iter_list("/data/", recursive=True)` and stops
- **THEN** exactly one page was requested

#### Scenario: IterMatchesPagedResults

- **GIVEN** a corpus that is not written during the test
- **WHEN** a principal consumes `iter_children`, `iter_search` for each search type, and `iter_versions`, and separately pages the corresponding operations to their last pages
- **THEN** each iterator yields exactly the concatenation of the corresponding pages, in order

## Technical Notes

- **Resolution algorithm**: `posixpath.join(cwd, input_path)` → `posixpath.normpath(result)`, with the input's trailing `/` preserved when present (so directory-style arguments reach the VFS as directory prefixes)
- **Ephemeral state**: `cwd` is in-memory only; resets to `"/"` on Session construction
- **No directory existence check on `cd`**: VFS directories are implicit (path prefixes);
  permission check alone gates `cd`
- **`cd` directory-prefix normalization**: `cd` appends a trailing `/` to the resolved target (except for root `/`) so the stored `cwd` matches the conventional shape of permission `path_prefix` values
- **Dependencies**: file-operations (VFS operations), access-control (permission check in `cd`)
