# Delta for Session

## ADDED Requirements

### Requirement: IterateAll

`VFS` and `Session` SHALL provide `iter_list`, `iter_children`, `iter_search`, and `iter_versions`, each an asynchronous iterator over the items of the corresponding operation (`list`, `list_children`, `search`, `versions`) with the same arguments other than `limit` and `cursor`.
Each iterator SHALL yield the items that paging the operation from its first page to its last page returns, in the same order, and SHALL stop after the last page.
Each iterator SHALL fetch a page only when the consumer asks for an item beyond the pages already fetched, so a consumer that stops early causes no further page requests.
The iterators SHALL take no total cap; a consumer bounds the result by stopping.

Serves: stream-when-you-mean-all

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

## MODIFIED Requirements

### Requirement: SessionProxiesVFS

> Previously: the proxied collection operations returned the VFS's mixed shapes (tuple, bare list, or union), and `list_children` was not named.

The Session SHALL expose the same file operations as VFS (`read`, `write`, `delete`, `stat`, `list`, `list_children`, `search`, `versions`, `rollback`, `copy`, `move`, `execute`), each resolving path arguments through `cwd` before delegating to the underlying VFS instance.
The collection operations (`list`, `list_children`, `search`, `versions`) SHALL return the VFS's `Page` unchanged (file-operations `CollectionPaging`).
`session.execute(code, ...)` SHALL resolve the caller's namespace and principal from the session context and delegate to `vfs.execute` with the session's current `cwd` as the `cwd` argument.
The `execute` permission check is performed inside `vfs.execute`, not on the `Session`; the `FsOperations` instance is constructed inside `vfs.execute`, not on the `Session`.

Serves: one-paging-contract

#### Scenario: AllPathArgsResolved

- **GIVEN** `cwd` is `"/workspace/"`
- **WHEN** a principal calls `session.list("src/")` (relative)
- **THEN** the VFS receives `list("/workspace/src/")`

#### Scenario: CopyBothPathsResolved

- **GIVEN** `cwd` is `"/workspace/"`
- **WHEN** a principal calls `session.copy("a.py", "../archive/a.py")`
- **THEN** the VFS receives `copy("/workspace/a.py", "/archive/a.py")`

#### Scenario: SessionExecuteProxiesToVfs

- **GIVEN** a `Session` constructed with `namespace_id` and `principal_id`
- **WHEN** `session.execute(code, provider_name="monty", ...)` is called
- **THEN** `vfs.execute(code, namespace_id=session.namespace_id, principal_id=session.principal_id, cwd=session.cwd, ...)` is invoked

#### Scenario: SessionCollectionsReturnPage

- **GIVEN** a `Session` over a namespace with files and version history
- **WHEN** `list`, `list_children`, `search`, and `versions` are called through the session, with and without `limit`
- **THEN** each returns a `Page` with `items`, `next_cursor`, and `truncated_by`

## REMOVED Requirements

### Requirement: SessionListAll

Removed because: `iter_list` (`IterateAll`) streams every entry of a listing a page at a time, and a caller that wants a list collects the iterator; a second whole-scope listing method would duplicate it with different cost.
