# Delta for session

## MODIFIED Requirements

### Requirement: SessionProxiesVFS

> Previously: the proxied operations did not include `history` or `undo`.

The Session SHALL expose the same file operations as VFS (`read`, `write`, `delete`, `stat`, `list`, `search`, `versions`, `rollback`, `copy`, `move`, `execute`, `history`, `undo`), each resolving path arguments through `cwd` before delegating to the underlying VFS instance.
`history` and `undo` take no path argument; the Session SHALL delegate them with its namespace and principal.
`session.execute(code, ...)` SHALL resolve the caller's namespace and principal from the session context and delegate to `vfs.execute` with the session's current `cwd` as the `cwd` argument.
The `execute` permission check is performed inside `vfs.execute`, not on the `Session`; the `FsOperations` instance is constructed inside `vfs.execute`, not on the `Session`.

Serves: undo-an-operation, account-for-what-happened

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

#### Scenario: SessionHistoryAndUndoProxied

- **GIVEN** a `Session` constructed with `namespace_id` and `principal_id`
- **WHEN** `session.history(limit=5)` and `session.undo(entry_id)` are called
- **THEN** `vfs.history(namespace_id, principal_id=principal_id, limit=5)` and `vfs.undo(namespace_id, entry_id, principal_id=principal_id)` are invoked
