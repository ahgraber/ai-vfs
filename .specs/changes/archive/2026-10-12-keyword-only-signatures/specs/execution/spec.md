# Delta for Execution

## MODIFIED Requirements

### Requirement: ExecutionProtocol

> Previously: `execute` took its four arguments by position.

The system SHALL define an `ExecutionProvider` protocol with `execute` and `capabilities` methods, and no other method.
`execute(*, code, fs_ops, fs_port, resource_limits)` SHALL be an `async def` accepting a code string, an `FsOperations` instance (the injected shell verbs), an `FsPort` instance (the session-backed filesystem a provider mounts as the sandbox's native filesystem), and a `ResourceLimits` value, and SHALL return an `ExecutionResult`.
(`vfs.execute` enforces the end-to-end timeout; providers may use `resource_limits.timeout_seconds` as a secondary inner limit.)
`capabilities()` SHALL return an `ExecutionCapabilities` value describing the provider's language, tier, whether it supports async execution, and whether it enforces the in-sandbox memory limit.

`ExecutionResult` SHALL be a frozen dataclass with fields `success: bool`, `output: Any`, `error_type: str | None`, `error_message: str | None`, `stderr: str` (default `""`), and `output_truncated: bool` (default `False`).
`stderr` SHALL carry the diagnostic text that reached the run's standard error, whether the run succeeded or failed; a provider with no standard-error stream leaves it empty.
When the run's timeout cancels it, `stderr` SHALL carry the truncation notices the run wrote and MAY omit the rest of its standard error.
A run's `error_type` SHALL name the first error that ended it.
A VFS error that a sandbox script observes SHALL name neither the principal nor the namespace.
`output_truncated` SHALL be `True` if and only if a command in the run delivered fewer results than existed because of `max_result_items` without a cursor to continue (the just-bash `ls`/`grep`/`find`/`glob` builtins), so a caller learns of truncation even when a pipeline or a zero exit status hides it.
`ExecutionCapabilities` SHALL be a frozen dataclass with fields `supports_async: bool`, `language: str`, `tier: str`, and `enforces_memory_limit: bool` (default `False`).
`enforces_memory_limit` reports whether the provider honours `max_memory_bytes` inside the sandbox; the remaining limits are enforced uniformly regardless of provider, so memory is the only provider-variable guarantee callers must feature-detect.
`ResourceLimits` SHALL be a dataclass with fields `timeout_seconds: float`, `max_memory_bytes: int | None`, `max_operations: int`, `max_read_bytes: int | None`, `max_write_bytes: int | None`, and `max_result_items: int | None`, with defaults `timeout_seconds=30.0`, `max_operations=1000`, and `max_result_items=100`.
`max_read_bytes` caps the content size returned by a single direct read (`cat`/`head`/`tail` or a native-mount read), and `max_write_bytes` caps the payload accepted by a single write (both the injected `write` verb and a native-mount write); an oversized read/write is refused (a structured error for the injected verbs, or `ResourceLimitExceededError` for the native-mount surface) rather than causing a host OOM.
`max_result_items` caps the items one call returns from the injected `ls`/`grep`/`find`/`glob` verbs, the output of the just-bash `ls`/`grep`/`find`/`glob` builtins, and a directory listing through the FS-port; `None` removes the cap.
A capped result SHALL say so: the injected verbs through `next_cursor` and `truncated_by`, the just-bash builtins through a stderr line and `ExecutionResult.output_truncated`, and the FS-port listing by refusing the call.
The operation budget (`max_operations`) and the `max_read_bytes`/`max_write_bytes` caps SHALL be enforced across BOTH the injected `FsOperations` verbs AND the `FsPort` native mount as one shared budget, so native `open`/`pathlib` file I/O is governed identically to the injected verbs.
Each call to an injected verb or an FS-port method SHALL be charged one operation when it starts, before any argument, permission, or size check, whatever operations it performs inside and whether it then succeeds or fails.
A provider adapter SHALL refuse a filesystem operation with no VFS equivalent, and SHALL charge the refusal like any other call.

Serves: store-contract-by-name

#### Scenario: SandboxCallsChargedOnEntry

- **GIVEN** a sandboxed run with `max_operations=2`
- **WHEN** the code makes two calls the VFS refuses (a `mkdir` where the principal may not write, or an `ln -s` in just-bash), then reads a file
- **THEN** each refused call is charged one operation and the read raises `OperationBudgetExceededError`

#### Scenario: ExecutionResultFields

- **GIVEN** `ExecutionResult(success=True, output=42)` is constructed
- **WHEN** the fields are inspected
- **THEN** `success` is `True`, `output` is `42`, `error_type` is `None`, `error_message` is `None`, `stderr` is `""`, and `output_truncated` is `False`

#### Scenario: ExecutionResultFailureFields

- **GIVEN** `ExecutionResult(success=False, error_type="conflict", error_message="Version conflict; re-read and retry")` is constructed
- **WHEN** the fields are inspected
- **THEN** `success` is `False`, `error_type` is `"conflict"`, and `error_message` is non-empty

#### Scenario: ResourceLimitsDefaults

- **GIVEN** `ResourceLimits()` is constructed with no arguments
- **WHEN** the fields are inspected
- **THEN** `timeout_seconds` is `30.0`, `max_operations` is `1000`, and `max_result_items` is `100`

#### Scenario: CapabilitiesExposeMemoryEnforcement

- **GIVEN** a memory-capping provider (Monty) and a non-capping provider (just-bash)
- **WHEN** `capabilities()` is inspected on each
- **THEN** `enforces_memory_limit` is `True` for the capping provider and `False` for the non-capping one

#### Scenario: ProviderWithoutResetSatisfiesProtocol

- **GIVEN** a third-party provider class that defines only `execute` and `capabilities`
- **WHEN** it is checked against the `ExecutionProvider` protocol and `vfs.execute` runs code with it
- **THEN** the check passes, the run returns an `ExecutionResult`, and the protocol declares no `reset` member

#### Scenario: TimedOutRunKeepsItsTruncationNotices

- **GIVEN** a just-bash script whose first `grep` truncates at `max_result_items` and whose next command runs past the timeout
- **WHEN** the timeout cancels the run
- **THEN** the result has `error_type="timeout"` and `stderr` holding the `grep` truncation notice

#### Scenario: FailureBeforeTheTimeoutIsReported

- **GIVEN** a sandbox command that a VFS error ended (`max_read_bytes` exceeded inside a subshell), followed by a command that runs past the timeout
- **WHEN** the timeout fires
- **THEN** the result reports the VFS error's `error_type` (`"budget_exceeded"`), not `"timeout"`

#### Scenario: ProviderReceivesArgumentsByName

- **GIVEN** a registered third-party provider whose `execute` declares every parameter keyword-only
- **WHEN** `vfs.execute` runs code on that provider
- **THEN** the provider receives each value under its name, and the run returns the provider's `ExecutionResult`

### Requirement: FsPortContract

> Previously: `move` took `src`, `dst`, and `replace` by position, and every other method took its path by position.

The system SHALL define an **FS-port**: an async, path-based filesystem interface, backed by a `Session`, exposing whole-file `read`, `write`, `list`, `stat`, `exists`, `delete`, and `move`, plus `mkdir`, which creates nothing because directories are implicit.
`mkdir` SHALL check that the principal may write the given `path`, deciding as access-control `PermissionCheck` does, and SHALL raise `PermissionDeniedError` where the principal may not write.
`list` SHALL return the immediate children of the given `path` that the principal may see — the files directly under it and its child directory prefixes (file-operations `ListDirectoryChildren`) — in the same name order.
When constructed with a `ResourceLimits` whose `max_result_items` is set, the FS-port SHALL refuse a `list` whose directory holds more children than `max_result_items` with `ResourceLimitExceededError` naming the limit, rather than return part of the directory.
`move(*, src, dst, replace=False)` SHALL have the `vfs.move` contract (file-operations `MoveFile`): identity and history follow the file, an occupied destination is refused unless `replace` is set, and a directory-style source moves the subtree.
Every FS-port operation SHALL route through the bound `Session`, so the principal's permissions are enforced and state-changing operations are audited exactly as for direct VFS calls.
The FS-port SHALL reach the metadata store and the blob store only through `Session` operations, so every store call it makes is permission-checked and made inside a VFS operation span.
Asking what is at a missing path SHALL NOT be a failed VFS operation (`FsPortProbeMissIsNotAnError`), and reading a missing file SHALL raise `NotFoundError`.
The FS-port SHALL NOT expose the host operating system's filesystem.
Every FS-port method SHALL take its arguments as file-operations `KeywordOnlyArguments` states.
A filesystem operation that has no VFS equivalent — symbolic links, permission-mode changes, modification-time changes — SHALL raise an unsupported-operation error rather than silently succeed; the FS-port declares `symlink`, `readlink`, `chmod`, and `utime` for these, each taking `path` by keyword.
When constructed with a `ResourceLimits` and a shared operation counter (as `vfs.execute` does for a sandboxed run), the FS-port SHALL charge each operation against the counter and SHALL refuse a read whose target exceeds `max_read_bytes` before any of its content is fetched, or a write whose payload exceeds `max_write_bytes`, raising `ResourceLimitExceededError` — so a sandbox using the native mount is governed identically to the injected verbs.

Serves: calls-name-their-values

#### Scenario: FsPortReadWriteRouteThroughSession

- **GIVEN** an FS-port bound to a `(namespace, principal)` with read+write permission
- **WHEN** `write` then `read` are called for a path
- **THEN** the write creates a new VFS version and the read returns its content — both subject
  to the principal's permission checks

#### Scenario: FsPortRejectsUnauthorizedPath

- **GIVEN** an FS-port whose principal lacks read permission on a path
- **WHEN** `read` is called for that path
- **THEN** `PermissionDeniedError` is raised

#### Scenario: FsPortMkdirIsNoOp

- **GIVEN** an FS-port over the VFS (directories are implicit prefixes) whose principal may write a path
- **WHEN** `mkdir` is called for that path
- **THEN** the call succeeds without creating a directory entity, and writing a file under that
  prefix later still works

#### Scenario: FsPortMkdirRequiresWrite

- **GIVEN** an FS-port with an operation budget of 2 whose principal may read but not write `/ro/`
- **WHEN** `mkdir(path="/ro/d")` is called, then `mkdir` of a writable path twice
- **THEN** the first raises `PermissionDeniedError`, the second succeeds, and the third raises `OperationBudgetExceededError`, and in just-bash `mkdir /ro/d; echo after` writes `mkdir: cannot create directory '/ro/d': Permission denied`, exits 1, and prints `after`

#### Scenario: FsPortProbeMissIsNotAnError

- **GIVEN** OTel is configured and an FS-port whose principal may read `/`
- **WHEN** `exists(path="/missing.txt")` is called
- **THEN** it returns false, and no VFS operation span recorded for the call has error status

#### Scenario: FsPortDeletedFileDoesNotExist

- **GIVEN** an FS-port whose principal may read and delete `/d/x.txt`, and no other file beneath `/d/`
- **WHEN** `/d/x.txt` is deleted and `exists` is called on `/d/x.txt` and on `/d/`
- **THEN** both return false

#### Scenario: FsPortUnsupportedOperationRaises

- **GIVEN** an FS-port
- **WHEN** a symlink, mode-change, or mtime-change operation is requested
- **THEN** an unsupported-operation error is raised (the operation is not silently accepted)

#### Scenario: FsPortEnforcesResourceLimits

- **GIVEN** an FS-port constructed with `ResourceLimits(max_read_bytes=N)` and a shared counter
- **WHEN** a read targets a file larger than `N` bytes
- **THEN** `ResourceLimitExceededError` is raised before the blob is fetched, and the operation is charged against the shared budget

#### Scenario: FsPortMoveKeepsHistory

- **GIVEN** an FS-port whose principal has read, delete, and write permission, and a file at `/a.md` with three versions
- **WHEN** `move(src="/a.md", dst="/b.md")` is called
- **THEN** `/b.md` has the same identity and three versions, `/a.md` is absent, the operation is charged against the shared budget, and one move audit event is recorded

#### Scenario: FsPortMoveRefusesOccupiedDestination

- **GIVEN** an FS-port and live files at `/a.md` and `/b.md`
- **WHEN** `move(src="/a.md", dst="/b.md")` is called without `replace`
- **THEN** `DestinationExistsError` is raised and both files are unchanged

#### Scenario: FsPortListIncludesChildDirectories

- **GIVEN** files `/p/b.txt`, `/p/a/x.txt`, and `/p/c/d/y.txt`
- **WHEN** `list(path="/p")` is called on an FS-port
- **THEN** it returns `/p/a/`, `/p/b.txt`, and `/p/c/` in that order

#### Scenario: FsPortListOverCeilingRefused

- **GIVEN** an FS-port constructed with `ResourceLimits(max_result_items=3)` and a directory with four children
- **WHEN** `list` is called on that directory
- **THEN** `ResourceLimitExceededError` naming `max_result_items` is raised, and a `list` of a directory with three children succeeds

#### Scenario: FsPortStatThroughSession

- **GIVEN** OTel is configured, and an FS-port bound inside `vfs.execute` to a principal that may read a file whose current version holds 1,234 bytes
- **WHEN** `stat` is called for that file
- **THEN** it returns size 1,234 and the file's current version number, and every metadata store call it makes is made while a VFS operation span is open

#### Scenario: FsPortMoveDestinationByName

- **GIVEN** an FS-port bound to a principal with read and write permission on `/`, and a file `/a.md`
- **WHEN** `move("/a.md", "/b.md")` is called with the destination positional
- **THEN** the call raises `TypeError` and `/a.md` stays in place

### Requirement: FsOperationsFactory

> Previously: the factory took `session` and `resource_limits` by position.

The system SHALL provide an `FsOperations` dataclass whose callable fields are exactly the ten shell wrappers (`cd`, `pwd`, `cat`, `head`, `tail`, `ls`, `grep`, `find`, `glob`, `write`).
Whole-file `read`, `stat`, and `delete` for sandboxed code SHALL go through the FS-port, which shares the operation budget and the read size limit with the injected verbs (`ExecutionProtocol`).
The system SHALL provide a `fs_operations_for(session, *, resource_limits)` factory that returns an `FsOperations` instance whose wrappers are bound to the session and share one operation budget.
All shell wrappers except `pwd` and `cd` SHALL resolve relative paths against the session's current directory.

Each invocation of any shell wrapper SHALL be charged one operation against the shared operation budget.
When the charged operations reach `resource_limits.max_operations`, the next call SHALL raise `OperationBudgetExceededError` and SHALL perform no VFS operation.
The counter SHALL be scoped to a single `FsOperations` instance; separate calls to `fs_operations_for` produce independent counters.

Serves: calls-name-their-values

#### Scenario: OnlyShellVerbs

- **GIVEN** the `FsOperations` dataclass
- **WHEN** its callable fields are listed
- **THEN** they are exactly the ten shell wrappers, each counted against the operation budget

#### Scenario: RelativePathResolved

- **GIVEN** an `FsOperations` instance bound to a session with `cwd="/src/"`
- **WHEN** `cat("utils.py")` is called
- **THEN** the lines of `/src/utils.py` are returned

#### Scenario: BudgetExceededOnOverflow

- **GIVEN** an `FsOperations` instance with `max_operations=1000`
- **WHEN** the 1001st shell wrapper call is made
- **THEN** `OperationBudgetExceededError` is raised and no VFS operation is performed

#### Scenario: CounterFreshPerExecution

- **GIVEN** two separate `FsOperations` instances each with `max_operations=10`, both having
  exhausted their budgets
- **WHEN** each is inspected independently
- **THEN** calls against one instance do not affect the counter of the other

### Requirement: VfsExecutePermission

> Previously: `code` and `namespace_id` were positional, and every argument after `namespace_id` was keyword-only.

The system SHALL provide `vfs.execute(code, *, namespace_id, principal_id, provider_name, timeout=None, resource_limits=None, cwd="/")`; every argument after `code` SHALL be keyword-only (file-operations `KeywordOnlyArguments`).
`cwd` must be a canonical path and defaults to `"/"`.
`vfs.execute` uses a two-tier error contract:

**Tier 1 — raises for caller-side errors (before dispatch):**

- `ValueError` for malformed arguments (non-canonical `cwd`), a `cwd` in the trash prefix (file-operations `TrashPrefix`), or unknown provider name.
- `PermissionDeniedError` if the principal does not have `execute` permission on `cwd`
  (consistent with every other VFS operation; no code runs and no file is touched).

**Tier 2 — returns `ExecutionResult(success=False, ...)` for errors arising during execution.**

If the caller-side checks pass, `vfs.execute` SHALL check that the principal may read `cwd`, SHALL run the code on the named provider with the injected verbs and the FS-port bound to the principal, the namespace, and `cwd`, and SHALL end the run when `timeout` elapses.
Sandbox filesystem access is NOT confined to the execute scope (`cwd`); it is governed by the principal's normal read/write/delete permissions.
The `execute` permission gates entry at a scope; per-operation permissions gate every FS call inside.

Serves: calls-name-their-values

#### Scenario: ExecuteRequiresPermission

- **GIVEN** a principal with no `execute` permission on the namespace
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="monty")` is called
- **THEN** `PermissionDeniedError` is raised, no provider is resolved, no code runs, and no file is touched

#### Scenario: ExecuteGrantedAllows

> Requires the `monty` extra; mark `pytest.mark.skipif(not HAS_MONTY, ...)`.

- **GIVEN** a principal with `execute` permission on `/workspace/` and `cwd="/workspace/"`
- **WHEN** `vfs.execute` is called with `MontyExecutionProvider` and a simple expression (`"1 + 1"`)
- **THEN** `ExecutionResult(success=True, output=2)` is returned

#### Scenario: ExecuteCwdDenied

- **GIVEN** a principal with `execute` permission on `/workspace/` only
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="monty", cwd="/")` is called (cwd not covered by the grant)
- **THEN** `PermissionDeniedError` is raised before any code runs or any file is touched

#### Scenario: ExecuteArgumentsKeywordOnly

- **GIVEN** a principal with `execute` permission on `/`
- **WHEN** `vfs.execute(code, namespace_id, principal_id=principal_id, provider_name="monty")` is called with the namespace as a positional argument
- **THEN** `TypeError` is raised and no provider is resolved
