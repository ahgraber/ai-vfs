# Delta for session

## MODIFIED Requirements

### Requirement: SessionProxiesVFS

> Previously: each `Session` operation was defined as the `VFS` operation of the same name called with the session's namespace and principal, and `VFS` carried those operations too.

A `Session` SHALL carry the file operations of its principal in its namespace (`read`, `write`, `delete`, `stat`, `stat_many`, `lookup`, `list`, `list_children`, `search`, `versions`, `rollback`, `copy`, `move`, `execute`), each behaving as its capability states for that principal and namespace, with its path arguments resolved against `cwd`.
The `Session` SHALL be the only public object that carries these operations (access-control `HandleSeparation`).
The `Session` SHALL provide `require_permission(path, *, operation)`, which SHALL decide as access-control `PermissionCheck` states for `path` resolved against `cwd`.
The collection operations (`list`, `list_children`, `search`, `versions`) SHALL return a `Page` (file-operations `CollectionPaging`).
`stat` and `stat_many` SHALL return `FileStat` values (file-operations `StatReportsCurrentSize`, `BatchedStat`), and `lookup` SHALL return what file-operations `PathLookup` states.
`session.execute(code, ...)` SHALL run the code in the session's namespace, as the session's principal, with the session's current `cwd` as the run's `cwd`, and with the permission checks and error results of execution `VfsExecutePermission` and `VfsExecuteErrorTranslation`.

Serves: identity-enters-at-one-point, request-code-holds-least-power

<!-- modified-removes: SessionExecuteProxiesToVfs -->

#### Scenario: AllPathArgsResolved

- **GIVEN** `cwd` is `"/workspace/"` and readable files under `"/workspace/src/"`
- **WHEN** a principal calls `session.list("src/")` (relative)
- **THEN** the result equals that of `session.list("/workspace/src/")`

#### Scenario: CopyBothPathsResolved

- **GIVEN** `cwd` is `"/workspace/"` and a readable file `"/workspace/a.py"`
- **WHEN** a principal calls `session.copy(src="a.py", dst="../archive/a.py")`
- **THEN** `"/archive/a.py"` holds the content of `"/workspace/a.py"`, and `"/workspace/a.py"` is unchanged

#### Scenario: SessionRequirePermissionResolved

- **GIVEN** `cwd` is `"/workspace/"` and the principal may write only under `"/workspace/src/"`
- **WHEN** a principal calls `session.require_permission("src/a.py", operation="write")`, and then `session.require_permission("a.py", operation="write")`
- **THEN** the first call returns without error, and the second raises `PermissionDeniedError`

#### Scenario: SessionLookupResolved

- **GIVEN** `cwd` is `"/workspace/"` and a readable file `"/workspace/src/a.py"`
- **WHEN** a principal calls `session.lookup("src/")`
- **THEN** the result is a directory entry for `"/workspace/src/"`

#### Scenario: SessionExecuteUsesSessionContext

- **GIVEN** a `Session` opened for principal P in namespace N, after `cd("/workspace/")`
- **WHEN** `session.execute(code, provider_name="monty", ...)` is called
- **THEN** the code runs in N as P, with `cwd` equal to `"/workspace/"` (the execute audit event records that principal and cwd)

#### Scenario: SessionCollectionsReturnPage

- **GIVEN** a `Session` over a namespace with files and version history
- **WHEN** `list`, `list_children`, `search`, and `versions` are called through the session, with and without `limit`
- **THEN** each returns a `Page` with `items`, `next_cursor`, and `truncated_by`

#### Scenario: SessionStatReportsSize

- **GIVEN** `cwd` is `"/w/"` and a readable file `/w/a.txt` whose current version holds 5 bytes
- **WHEN** a principal calls `session.stat("a.txt")` and `session.stat_many(["a.txt"])`
- **THEN** both report `size` 5 for `/w/a.txt`

### Requirement: SessionSearch

> Previously: the result of a search with `find_predicates` was defined as what `vfs.search` returns for the same scope.

The `Session.search` method SHALL accept a `find_predicates` parameter: `session.search(query, *, scope, search_type, find_predicates=None, match_mode=FullTextMatchMode.ALL, recursive=True, limit=None, cursor=None)`.
Every parameter after `query` SHALL be keyword-only.
A search with a `find_predicates` value SHALL apply it to the resolved scope as search `FindSearchPredicates` states; all other parameters and behavior are unchanged.

Serves: identity-enters-at-one-point

#### Scenario: FindPredicatesPassthrough

- **GIVEN** a `Session`, a `FindPredicates` value, and files in scope that it does and does not select
- **WHEN** `session.search(query, scope=scope, search_type=SearchType.FIND, find_predicates=pred)` is called
- **THEN** the result holds exactly the readable files in scope that the `FindPredicates` value selects

#### Scenario: PositionalScopeRefused

- **GIVEN** a `Session`
- **WHEN** `session.search("*.py", "/src/", SearchType.GLOB)` is called with the scope and search type as positional arguments
- **THEN** `TypeError` is raised

### Requirement: PublicApiSurface

> Previously: the package exported `Session` and `resolve_path` so that a caller could construct a session, and a caller constructed a `Session` from a `VFS`, a namespace id, and a principal id.

The package SHALL expose `VFS`, `Namespace`, `Session`, `AccessManager`, and `resolve_path` as top-level imports from `vfs`.
A caller SHALL obtain a `Namespace` from `VFS.namespace(namespace_id=...)`, a `Session` from `Namespace.session(principal_id=...)`, and an `AccessManager` from `Namespace.access_manager(principal_id=...)` (access-control `HandleSeparation`, `NamespaceObjectScope`, `PrincipalMustExist`).
A `Session` obtained this way SHALL act as that principal in that namespace, with `cwd` `"/"`.
The constructors of `Namespace`, `Session`, and `AccessManager` are outside the public contract: no requirement holds for an object that a caller constructs directly.

Serves: identity-enters-at-one-point, request-code-holds-least-power

#### Scenario: TopLevelImport

- **GIVEN** the `vfs` package is installed
- **WHEN** a caller executes `from vfs import VFS, Namespace, Session, AccessManager, resolve_path`
- **THEN** the import succeeds and all five names are present in `vfs.__all__`

#### Scenario: SessionOpenedFromNamespace

- **GIVEN** an initialized `VFS`, a namespace N, and a principal P with read and write on `/` in N
- **WHEN** a caller opens a `Namespace` for N, opens a `Session` for P from it, and writes `/a.md` through the `Session`
- **THEN** `pwd()` returned `"/"` before the write, and `/a.md` exists in N with P as the writer of its version

### Requirement: IterateAll

> Previously: `VFS` provided the same four iterators, each taking a namespace id and a principal id.

A `Session` SHALL provide `iter_list`, `iter_children`, `iter_search`, and `iter_versions`, each an asynchronous iterator over the items of the corresponding operation (`list`, `list_children`, `search`, `versions`) with the same arguments other than `limit` and `cursor`.
Each iterator SHALL yield the items that paging the operation from its first page to its last page returns, in the same order, and SHALL stop after the last page.
Each iterator SHALL fetch a page only when the consumer asks for an item beyond the pages already fetched, so a consumer that stops early causes no further page requests.
The iterators SHALL take no total cap; a consumer bounds the result by stopping.

Serves: identity-enters-at-one-point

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
