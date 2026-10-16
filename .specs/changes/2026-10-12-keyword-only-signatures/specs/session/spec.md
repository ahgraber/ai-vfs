# Delta for Session

## MODIFIED Requirements

### Requirement: SessionProxiesVFS

> Previously: a scenario passed both paths to `session.copy` by position.

The Session SHALL expose the same file operations as VFS (`read`, `write`, `delete`, `stat`, `stat_many`, `lookup`, `list`, `list_children`, `search`, `versions`, `rollback`, `copy`, `move`, `execute`), each behaving as the VFS operation of the same name called with its path arguments resolved against `cwd`.
The Session SHALL expose the VFS permission check as `require_permission(path, *, operation)`, which SHALL behave as `VFS.require_permission` called with `path` resolved against `cwd` and the session's namespace and principal (access-control `PermissionCheck`).
The collection operations (`list`, `list_children`, `search`, `versions`) SHALL return the VFS's `Page` unchanged (file-operations `CollectionPaging`).
`stat` and `stat_many` SHALL return the VFS's `FileStat` values unchanged (file-operations `StatReportsCurrentSize`, `BatchedStat`), and `lookup` SHALL return the VFS's result unchanged (file-operations `PathLookup`).
`session.execute(code, ...)` SHALL behave as `vfs.execute` called with the session's namespace, principal, and current `cwd`, including its permission checks and error results (execution `VfsExecutePermission`, `VfsExecuteErrorTranslation`).

Serves: calls-name-their-values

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
