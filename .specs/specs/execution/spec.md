# Execution — Spec

## Requirements

### Requirement: ExecutionProtocol

The system SHALL define an `ExecutionProvider` protocol with `execute`, `capabilities`, and
`reset` methods.
`execute(code, fs_ops, fs_port, resource_limits)` SHALL be an `async def` accepting a code
string, an `FsOperations` instance (the injected shell verbs), an `FsPort` instance (the
session-backed filesystem a provider mounts as the sandbox's native filesystem), and a
`ResourceLimits` value, and SHALL return an `ExecutionResult`.
(End-to-end timeout is enforced by `vfs.execute` via `asyncio.wait_for`; providers may use
`resource_limits.timeout_seconds` as a secondary inner limit.)
`capabilities()` SHALL return an `ExecutionCapabilities` value describing the provider's language,
tier, whether it supports async execution, and whether it enforces the in-sandbox memory limit.
`reset()` SHALL return `None` and perform any provider-level state reset.

`ExecutionResult` SHALL be a frozen dataclass with fields `success: bool`, `output: Any`, `error_type: str | None`, and `error_message: str | None`.
`ExecutionCapabilities` SHALL be a frozen dataclass with fields `supports_async: bool`, `language: str`, `tier: str`, and `enforces_memory_limit: bool` (default `False`).
`enforces_memory_limit` reports whether the provider honours `max_memory_bytes` inside the sandbox; the remaining limits are enforced uniformly regardless of provider, so memory is the only provider-variable guarantee callers must feature-detect.
`ResourceLimits` SHALL be a dataclass with fields `timeout_seconds: float`, `max_memory_bytes: int | None`, `max_operations: int`, `max_read_bytes: int | None`, `max_write_bytes: int | None`, and `max_result_items: int | None`, with defaults `timeout_seconds=30.0` and `max_operations=1000`.
`max_read_bytes` caps the content size returned by a single direct read (`cat`/`head`/`tail` or a native-mount read), and `max_write_bytes` caps the payload accepted by a single write (both the injected `write` verb and a native-mount write); an oversized read/write is refused (a structured error for the injected verbs, or `ResourceLimitExceededError` for the native-mount surface) rather than causing a host OOM.
`max_result_items` caps the number of items returned by `grep`/`find`/`ls`; truncation is flagged on the result object.
The operation budget (`max_operations`) and the `max_read_bytes`/`max_write_bytes` caps SHALL be enforced across BOTH the injected `FsOperations` verbs AND the `FsPort` native mount via a single shared counter, so native `open`/`pathlib` file I/O is governed identically to the injected verbs.

#### Scenario: ExecutionResultFields

- **GIVEN** `ExecutionResult(success=True, output=42)` is constructed
- **WHEN** the fields are inspected
- **THEN** `success` is `True`, `output` is `42`, `error_type` is `None`, and `error_message` is `None`

#### Scenario: ExecutionResultFailureFields

- **GIVEN** `ExecutionResult(success=False, error_type="conflict", error_message="Version conflict; re-read and retry")` is constructed
- **WHEN** the fields are inspected
- **THEN** `success` is `False`, `error_type` is `"conflict"`, and `error_message` is non-empty

#### Scenario: ResourceLimitsDefaults

- **GIVEN** `ResourceLimits()` is constructed with no arguments
- **WHEN** the fields are inspected
- **THEN** `timeout_seconds` is `30.0` and `max_operations` is `1000`

#### Scenario: CapabilitiesExposeMemoryEnforcement

- **GIVEN** a memory-capping provider (Monty) and a non-capping provider (just-bash)
- **WHEN** `capabilities()` is inspected on each
- **THEN** `enforces_memory_limit` is `True` for the capping provider and `False` for the non-capping one

### Requirement: FsPortContract

The system SHALL define an **FS-port**: an async, path-based filesystem interface, backed by a `Session`, exposing whole-file `read`, `write`, `list`, `stat`, `exists`, `delete`, and `move`, plus `mkdir` as a no-op over implicit directories.
`move(src, dst, replace=False)` SHALL have the `vfs.move` contract (file-operations `MoveFile`): identity and history follow the file, an occupied destination is refused unless `replace` is set, and a directory-style source moves the subtree.
Every FS-port operation SHALL route through the bound `Session`, so the principal's permissions are enforced and state-changing operations are audited exactly as for direct VFS calls.
The FS-port SHALL NOT expose the host operating system's filesystem.
A filesystem operation that has no VFS equivalent — symbolic links, permission-mode changes, modification-time changes — SHALL raise an unsupported-operation error rather than silently succeed.
When constructed with a `ResourceLimits` and a shared operation counter (as `vfs.execute` does for a sandboxed run), the FS-port SHALL charge each operation against the counter and SHALL refuse a read whose target exceeds `max_read_bytes` (checked via `stat` before the blob is fetched) or a write whose payload exceeds `max_write_bytes`, raising `ResourceLimitExceededError` — so a sandbox using the native mount is governed identically to the injected verbs.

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

- **GIVEN** an FS-port over the VFS (directories are implicit prefixes)
- **WHEN** `mkdir` is called for a path
- **THEN** the call succeeds without creating a directory entity, and writing a file under that
  prefix later still works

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
- **WHEN** `move("/a.md", "/b.md")` is called
- **THEN** `/b.md` has the same identity and three versions, `/a.md` is absent, the operation is charged against the shared budget, and one move audit event is recorded

#### Scenario: FsPortMoveRefusesOccupiedDestination

- **GIVEN** an FS-port and live files at `/a.md` and `/b.md`
- **WHEN** `move("/a.md", "/b.md")` is called without `replace`
- **THEN** `DestinationExistsError` is raised and both files are unchanged

### Requirement: FsOperationsFactory

The system SHALL provide an `FsOperations` dataclass whose fields are async callables corresponding to the ten shell wrappers (`cd`, `pwd`, `cat`, `head`, `tail`, `ls`, `grep`, `find`, `glob`, `write`) plus internal fields (`read`, `stat`, `delete`) for use within the execution layer.
The system SHALL provide a `fs_operations_for(session, resource_limits)` factory that constructs all wrappers bound to the session, wires the shared `OperationCounter`, and returns an `FsOperations` instance.
All shell wrappers except `pwd` and `cd` SHALL resolve relative paths through `session.cwd` before invoking the underlying VFS operation.

Each invocation of any shell wrapper SHALL increment a shared `OperationCounter`.
When the counter reaches `resource_limits.max_operations`, the next call SHALL raise `OperationBudgetExceededError` before invoking the underlying VFS operation.
The counter SHALL be scoped to a single `FsOperations` instance; separate calls to `fs_operations_for` produce independent counters.

#### Scenario: RelativePathResolved

- **GIVEN** an `FsOperations` instance bound to a session with `cwd="/src/"`
- **WHEN** `cat("utils.py")` is called
- **THEN** the session receives `read("/src/utils.py")`

#### Scenario: BudgetExceededOnOverflow

- **GIVEN** an `FsOperations` instance with `max_operations=1000`
- **WHEN** the 1001st shell wrapper call is made
- **THEN** `OperationBudgetExceededError` is raised and the underlying VFS operation is not invoked

#### Scenario: CounterFreshPerExecution

- **GIVEN** two separate `FsOperations` instances each with `max_operations=10`, both having
  exhausted their budgets
- **WHEN** each is inspected independently
- **THEN** calls against one instance do not affect the counter of the other

### Requirement: ShellOperationsLayer

The `FsOperations` shell wrappers SHALL implement the following dispatch:

- `grep(pattern, path, recursive=True)` → `session.search(query=pattern, scope=resolved_path, search_type=SearchType.REGEX)`, returning structured match dicts; re-raises `ReadBudgetExceededError`, `ReindexRequiredError`, and `IndexUnavailableError` unchanged.
  When `recursive=False`, results are post-filtered to depth-1 files only (files whose path has no additional `/` segment after the resolved scope); the underlying `session.search` always scans recursively.
- `find(path, **predicates)` → `session.search(scope=path, search_type=FIND, find_predicates=FindPredicates(**predicates))`.
- `glob(pattern)` → `session.search` with `search_type=GLOB`.
- `cat(path)` → `session.read(path)` decoded as strict UTF-8; undecodable content yields a structured error.
  Returns `{"lines": [...], "error": None}`; content split on `\n` only (`\r` kept in line content); trailing-newline presence preserved.
  A path beginning with `//` is accepted as a canonical absolute path by the POSIX path resolver and is permission-checked like any other absolute path.
  Raises a structured error (not host OOM) if content exceeds `resource_limits.max_read_bytes`; the size check is performed via `stat` before the blob is fetched when `max_read_bytes` is set.
- `head(path, n)` / `tail(path, n)` → same UTF-8 decode and line model as `cat`, returning the sliced lines as `{"lines": [...], "error": None}`.
- `ls(path)` → `session.list(path)` mapped to a list of dicts with fields `name`, `path`, `is_dir` (synthesized for implicit directory prefixes via an internal recursive scan), `version_number`, and `updated_at`.
  `size` is included only when `ls(path, long=True)` is called, which performs a batched `VersionMeta` lookup (`size` lives on `VersionMeta`, not `FileMeta`).
  Result count is capped by `resource_limits.max_result_items` with a truncation flag when exceeded.
- `write(path, data)` → `session.write(path, data)`; returns `{"version_number": int, "size": int}` (a plain marshalable dict, not the raw `VersionMeta` model).

**Budget independence:** `grep` and `find` each count as ONE operation against `ResourceLimits.max_operations`.
Their internal blob I/O is governed exclusively by the search layer's own `SearchLimits` budget; it does not draw from `max_read_bytes`.
`max_read_bytes` governs only direct content reads (`cat`/`head`/`tail`), not search-internal reads.

#### Scenario: GrepDispatchesToSearch

- **GIVEN** a session-backed `FsOperations` with `NativeTextSearch` active
- **WHEN** `grep(pattern, path)` is called
- **THEN** `session.search` is invoked with `search_type=REGEX` and matching lines are returned

#### Scenario: GrepPropagatesColdIndex

- **GIVEN** the active metadata store has a cold (unindexed) search index
- **WHEN** `grep(pattern, path)` is called
- **THEN** `ReindexRequiredError` propagates out of `grep` unchanged (not swallowed)

#### Scenario: FindWithPredicates

- **GIVEN** an `FsOperations` instance with files of varying names and sizes
- **WHEN** `find(path, name="*.py", size_max=10000)` is called
- **THEN** only `.py` files under the size limit are returned

#### Scenario: GlobPatternMatch

- **GIVEN** a directory containing `a.py`, `b.py`, and `c.txt`
- **WHEN** `glob("*.py")` is called
- **THEN** only `a.py` and `b.py` are returned

#### Scenario: LsStructuredOutput

- **GIVEN** a directory with known entries
- **WHEN** `ls(path)` is called
- **THEN** each entry is a dict containing `name`, `path`, `is_dir`, `version_number`, and `updated_at`; `size` is absent

#### Scenario: LsLongIncludesSize

- **GIVEN** a directory with known entries
- **WHEN** `ls(path, long=True)` is called
- **THEN** each entry additionally contains `size` (from a batched `VersionMeta` lookup)

#### Scenario: HeadTailSlice

- **GIVEN** a file with 20 lines
- **WHEN** `head(path, 5)` is called
- **THEN** the first 5 lines are returned
- **WHEN** `tail(path, 5)` is called
- **THEN** the last 5 lines are returned

#### Scenario: OversizedReadReturnsError

- **GIVEN** a file whose content size exceeds `resource_limits.max_read_bytes`
- **WHEN** `cat(path)` is called
- **THEN** a structured error is returned; the host does not OOM

#### Scenario: BinaryFileReturnsError

- **GIVEN** a file whose content is not valid UTF-8
- **WHEN** `cat(path)` is called
- **THEN** a structured error is returned

### Requirement: VfsExecutePermission

The system SHALL provide `vfs.execute(code, namespace_id, principal_id, provider_name, timeout, resource_limits, cwd="/")`.
`cwd` must be a canonical path and defaults to `"/"`.
`vfs.execute` uses a two-tier error contract:

**Tier 1 — raises for caller-side errors (before dispatch):**

- `ValueError` for malformed arguments (non-canonical `cwd`) or unknown provider name.
- `PermissionDeniedError` if the principal does not have `execute` permission on `cwd`
  (consistent with every other VFS operation; no session or FsOperations is constructed).

**Tier 2 — returns `ExecutionResult(success=False, ...)` for errors arising during execution.**

If the caller-side checks pass, `vfs.execute` SHALL construct a `Session` bound to `cwd` via `session.cd(cwd)` (which also enforces read permission on `cwd`), construct an `FsOperations` and the FS-port the provider mounts, resolve the named provider via `resolve_execution_provider`, and dispatch to the provider's `execute` method wrapped in `asyncio.wait_for(..., timeout=timeout)`.
Sandbox filesystem access is NOT confined to the execute scope (`cwd`); it is governed by the principal's normal read/write/delete permissions.
The `execute` permission gates entry at a scope; per-operation permissions gate every FS call inside.

#### Scenario: ExecuteRequiresPermission

- **GIVEN** a principal with no `execute` permission on the namespace
- **WHEN** `vfs.execute(code, namespace_id, principal_id, ...)` is called
- **THEN** `PermissionDeniedError` is raised and no session, `FsOperations`, or provider is constructed

#### Scenario: ExecuteGrantedAllows

> Requires the `monty` extra; mark `pytest.mark.skipif(not HAS_MONTY, ...)`.

- **GIVEN** a principal with `execute` permission on `/workspace/` and `cwd="/workspace/"`
- **WHEN** `vfs.execute` is called with `MontyExecutionProvider` and a simple expression (`"1 + 1"`)
- **THEN** `ExecutionResult(success=True, output=2)` is returned

#### Scenario: ExecuteCwdDenied

- **GIVEN** a principal with `execute` permission on `/workspace/` only
- **WHEN** `vfs.execute(code, ..., cwd="/")` is called (cwd not covered by the grant)
- **THEN** `PermissionDeniedError` is raised before any session or FsOperations is constructed

### Requirement: VfsExecuteErrorTranslation

`vfs.execute` SHALL translate exceptions raised after provider dispatch begins into a structured
`ExecutionResult(success=False, error_type=...)` per the following table; no raw traceback, host
path, or adapter-internal detail SHALL appear in `error_message`.

| Source                         | `error_type`           |
| ------------------------------ | ---------------------- |
| `asyncio.TimeoutError`         | `"timeout"`            |
| `PermissionDeniedError`        | `"permission_denied"`  |
| `NotFoundError`                | `"not_found"`          |
| `ConflictError`                | `"conflict"`           |
| `VersionCollisionError`        | `"conflict"`           |
| `OperationBudgetExceededError` | `"budget_exceeded"`    |
| `ResourceLimitExceededError`   | `"budget_exceeded"`    |
| `ReadBudgetExceededError`      | `"search_unavailable"` |
| `ReindexRequiredError`         | `"search_unavailable"` |
| `IndexUnavailableError`        | `"search_unavailable"` |
| Unexpected `Exception`         | `"internal_error"`     |

A provider MAY additionally return a provider-specific `error_type` for an outcome that is not a
VFS error — e.g. the just-bash provider returns `error_type="nonzero_exit"` when a script runs to
completion but exits non-zero.

`vfs.execute` wraps provider dispatch in `asyncio.wait_for(..., timeout=resource_limits.timeout_seconds)`;
on expiry the provider task is cancelled and `ExecutionResult(success=False, error_type="timeout")` is returned.

#### Scenario: PermissionErrorTranslated

- **GIVEN** a shell operation inside the sandbox raises `PermissionDeniedError` for an unauthorized path
- **WHEN** `vfs.execute` catches it
- **THEN** `ExecutionResult(success=False, error_type="permission_denied")` is returned; `error_message` does not contain any host path

#### Scenario: NotFoundErrorTranslated

- **GIVEN** a shell operation raises `NotFoundError`
- **WHEN** `vfs.execute` catches it
- **THEN** `ExecutionResult(success=False, error_type="not_found")` is returned

#### Scenario: BudgetExceededTranslated

- **GIVEN** the sandbox exhausts its `max_operations` budget
- **WHEN** `OperationBudgetExceededError` propagates to `vfs.execute`
- **THEN** `ExecutionResult(success=False, error_type="budget_exceeded")` is returned

#### Scenario: ResourceLimitExceededTranslated

- **GIVEN** a sandbox native read/write that exceeds `max_read_bytes`/`max_write_bytes`
- **WHEN** `ResourceLimitExceededError` propagates to `vfs.execute`
- **THEN** `ExecutionResult(success=False, error_type="budget_exceeded")` is returned

#### Scenario: SearchUnavailableTranslated

- **GIVEN** `grep` surfaces `ReindexRequiredError` and it propagates to `vfs.execute`
- **WHEN** `vfs.execute` catches it
- **THEN** `ExecutionResult(success=False, error_type="search_unavailable")` is returned

#### Scenario: TimeoutReturnsStructuredResult

- **GIVEN** a sandbox that exceeds the outer `asyncio.wait_for` timeout
- **WHEN** `vfs.execute` catches `asyncio.TimeoutError`
- **THEN** `ExecutionResult(success=False, error_type="timeout")` is returned and the provider task is cancelled

#### Scenario: UnexpectedExceptionSanitized

- **GIVEN** an unexpected exception (not a known VFS error) is raised inside the sandbox
- **WHEN** `vfs.execute` catches it
- **THEN** `ExecutionResult(success=False, error_type="internal_error")` is returned; `error_message` contains no traceback or host path

### Requirement: MontyProviderIntegration

> **Note:** All scenarios in this requirement depend on the `monty` optional extra
> (`pydantic-monty>=0.0.18,<0.1`). Tests are marked
> `pytest.mark.skipif(not HAS_MONTY, reason="pydantic-monty not installed")`.

The system SHALL provide `MontyExecutionProvider` as an optional execution provider behind the `monty` extra.
Its `execute` method SHALL run the sandboxed code with both surfaces wired: the async `FsOperations` callables passed as `external_functions` (the injected verbs, kept additively — `grep`/`find`/`glob` and the file-I/O verbs), and the FS-port mounted as the sandbox's native filesystem (see `MontyNativeFilesystemMount`). pydantic-monty awaits coroutine-returning external functions on the host event loop, so no thread bridging is used for `external_functions`; the native filesystem mount uses the FS-port bridge.
The provider SHALL resolve directly to the output value and construct `ExecutionResult` from it.
VFS `ResourceLimits` SHALL be mapped onto pydantic-monty's `ResourceLimits`: `timeout_seconds` → `max_duration_secs`; `max_memory_bytes` → `max_memory`.
Field names are verified against the installed package at integration time; unmapped fields are documented as unenforced at the provider level.
Monty-internal errors (sandbox timeout, memory limit, syntax error) SHALL be mapped to `ExecutionResult(success=False, error_type="provider_error", ...)` with no host path in `error_message`.

#### Scenario: SimpleExpressionReturnsOutput

- **GIVEN** `MontyExecutionProvider` is instantiated and `pydantic-monty` is installed
- **WHEN** `vfs.execute("1 + 2", ...)` is called
- **THEN** `ExecutionResult(success=True, output=3)` is returned

#### Scenario: NativeFilesystemAccessFromSandbox

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** Monty sandbox code reads it via native `open`/`pathlib` and writes it back via
  native `open(path, "w").write(...)` (no injected verb)
- **THEN** the VFS content is returned and the native write persists a new version,
  demonstrating the mount is wired alongside `external_functions`

#### Scenario: GrepBridgesAsyncSearch

- **GIVEN** a session with files indexed for native text search
- **WHEN** Monty sandbox code calls `grep(pattern, path)` via its `external_functions`
- **THEN** the call reaches `session.search` as a coroutine awaited on the host event loop and
  returns results

#### Scenario: MontyInternalTimeoutProducesProviderError

- **GIVEN** Monty sandbox code that exceeds Monty's own inner duration limit
- **WHEN** `MontyExecutionProvider.execute` receives the timeout result from Monty
- **THEN** `ExecutionResult(success=False, error_type="provider_error")` is returned;
  `error_message` contains no host path

#### Scenario: EventLoopHeartbeatDuringExecution

- **GIVEN** a concurrent `asyncio.Task` that records ticks at a regular interval
- **WHEN** `vfs.execute` runs a compute-heavy sandbox script via `MontyExecutionProvider`
- **THEN** the heartbeat task continues ticking throughout execution (event loop is not starved)

### Requirement: MontyNativeFilesystemMount

The system SHALL mount the FS-port into the Monty sandbox so that the sandboxed code's native filesystem operations (`open`, `pathlib.Path`, `os` path calls) resolve to FS-port operations on the governed VFS.
The mount SHALL be an interpreter-level virtual filesystem — a proxy into the VFS — and SHALL NOT attach or expose any host operating-system filesystem to the sandbox.
Every rename verb the sandbox exposes SHALL resolve to `FsPort.move` without `replace`, so a sandboxed rename never displaces an occupant.
The sandbox interpreter exposes one rename verb, `Path.rename`; it provides neither `Path.replace` nor `os.rename` / `os.replace`, so sandboxed code has no replacing form.
The replacing form is reachable through `FsPort.move(replace=True)` and the just-bash `mv -f` builtin (`JustBashProvider`).
Because Monty dispatches these filesystem callbacks off the host event-loop thread, the mount SHALL bridge each synchronous callback to the asynchronous FS-port without blocking the host event loop and without losing the VFS's permission and audit enforcement.
A VFS error raised inside a bridged callback (e.g. `PermissionDeniedError`, `NotFoundError`, `DestinationExistsError`) SHALL retain its identity through Monty's exception downcast, so `vfs.execute`'s error-translation table maps it to its structured `error_type` rather than a generic provider/internal error.

#### Scenario: NativeOpenReadsVfsFile

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** sandboxed Monty code calls `open("/path").read()` (or `Path("/path").read_text()`)
- **THEN** the VFS file's current content is returned to the sandbox

#### Scenario: NativeWritePersistsVersion

- **GIVEN** the principal has write permission on a path
- **WHEN** sandboxed Monty code writes to that path via native filesystem calls — both
  `open(path, "w").write(...)` (the append-callback path) and `pathlib.Path.write_text`
- **THEN** a new VFS version is created with the written content

#### Scenario: MountEnforcesPermissions

- **GIVEN** the principal lacks read permission on a path
- **WHEN** sandboxed code attempts a native read of that path
- **THEN** the read fails (permission denied); the mount does not bypass access control

#### Scenario: NativeMountDenialTranslatesToPermissionDenied

- **GIVEN** a principal that lacks read permission on a path
- **WHEN** sandbox code performs a native read of it through the mount and the resulting failure
  reaches `vfs.execute`
- **THEN** the structured result has `error_type="permission_denied"` (the VFS error survived
  Monty's downcast), not `provider_error`/`internal_error`, and `error_message` carries no host path

#### Scenario: MountDoesNotExposeHostFilesystem

- **GIVEN** a mounted sandbox
- **WHEN** sandboxed code attempts to read a host path that is not a VFS path
- **THEN** the host filesystem is not reachable through the mount

#### Scenario: HostEventLoopNotBlockedDuringNativeFsCalls

- **GIVEN** a concurrent `asyncio.Task` recording heartbeat ticks
- **WHEN** sandboxed code performs native filesystem operations through the mount
- **THEN** the heartbeat task keeps ticking (the host event loop is not blocked by the bridge)

#### Scenario: NativeRenameRefusesOccupiedDestination

- **GIVEN** live VFS files at `/a.md` and `/b.md` and a principal with the needed permissions
- **WHEN** sandboxed code calls `Path("/a.md").rename("/b.md")`
- **THEN** the call fails, both files are unchanged, and the structured result reaching `vfs.execute` carries a destination-exists `error_type`, not `internal_error`

#### Scenario: NativeReplaceIsNotAvailableInSandbox

- **GIVEN** live VFS files at `/a.md` and `/b.md`
- **WHEN** sandboxed code calls `Path("/a.md").replace("/b.md")`
- **THEN** the call fails and both files are unchanged — the replacing form is not silently
  accepted, and no occupant is displaced

### Requirement: JustBashProvider

The system SHALL provide a just-bash execution provider that runs bash over the governed VFS by injecting an FS-port-backed filesystem, so that bash builtins (`cat`, `ls`, pipes, redirection) operate on VFS files with the principal's permissions enforced.
The provider SHALL replace the `grep`, `find`, and `glob` builtins so they resolve to the VFS search index — parity with the Monty search verbs — rather than brute-force file enumeration.
`mv SRC DST` SHALL resolve to `FsPort.move` without `replace`; `mv -f SRC DST` SHALL resolve to `FsPort.move` with `replace`.
Filesystem operations with no VFS equivalent SHALL raise unsupported, consistent with the FS-port.
When a script runs to completion but exits non-zero, the provider SHALL return `ExecutionResult(success=False, error_type="nonzero_exit")` carrying the script's stderr in `error_message` (and stdout in `output`), so a failing command is not reported as a success.

#### Scenario: BashCatReadsVfsFile

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** sandboxed bash runs `cat /path`
- **THEN** the VFS file's current content is produced on stdout

#### Scenario: BashWritePersistsVersion

- **GIVEN** the principal has write permission
- **WHEN** sandboxed bash writes a file (e.g. redirection `> /path`)
- **THEN** a new VFS version is created with the written content

#### Scenario: GrepRoutesToSearchIndex

- **GIVEN** a metadata store exposing the native search index and matching indexed files
- **WHEN** sandboxed bash runs `grep PATTERN /scope`
- **THEN** results come from the VFS search index (the overridden builtin), not brute-force
  enumeration of every file

#### Scenario: BashRespectsPermissions

- **GIVEN** the principal lacks read permission on a path
- **WHEN** sandboxed bash runs `cat` on that path
- **THEN** the read is denied; the bash provider does not bypass access control

#### Scenario: BashNonZeroExitReportsFailure

- **GIVEN** the principal has execute permission
- **WHEN** sandboxed bash runs a script that writes to stderr and exits non-zero
- **THEN** `ExecutionResult(success=False, error_type="nonzero_exit")` is returned with the stderr in `error_message`

#### Scenario: BashMvRefusesOccupiedDestination

- **GIVEN** live VFS files at `/a.md` and `/b.md`
- **WHEN** sandboxed bash runs `mv /a.md /b.md`
- **THEN** the command exits non-zero with a destination-exists message on stderr and both files are unchanged

#### Scenario: BashMvForceReplaces

- **GIVEN** live VFS files at `/a.md` (three versions) and `/b.md`
- **WHEN** sandboxed bash runs `mv -f /a.md /b.md`
- **THEN** `/b.md` is the file formerly at `/a.md` with its three versions, and the former `/b.md` is live at its trash path `/.trash/<id>/b.md`

### Requirement: ExecutionProviderRegistry

The system SHALL provide `resolve_execution_provider(name, config)` that maps a provider name string to an `ExecutionProvider` instance, using lazy imports following the same pattern as the metadata and blob resolver factories.
When a provider name is unknown, `resolve_execution_provider` SHALL raise with a clear actionable message (e.g. "Unknown provider 'X'").
When a provider requires an optional extra that is not installed, `resolve_execution_provider` SHALL raise with a clear "install ai-vfs[extra]" message naming that provider's extra, rather than an import-error traceback.
`MontyExecutionProvider` SHALL be registered behind the `monty` extra and the just-bash provider behind the `just-bash` extra; the `codemode` umbrella extra installs both.
The VFS layer SHALL import and operate with no execution provider installed; providers are resolved only on demand.

#### Scenario: UnknownProviderRejected

- **GIVEN** `resolve_execution_provider("nonexistent", config)` is called
- **WHEN** the factory looks up the name
- **THEN** an error is raised with a message identifying the unknown name before any
  `FsOperations` or session is constructed

#### Scenario: MissingMontyExtraRaises

- **GIVEN** the `pydantic-monty` package is not installed
- **WHEN** `resolve_execution_provider("monty", config)` is called
- **THEN** an error is raised instructing the caller to run `pip install ai-vfs[monty]` (or
  equivalent); no `ImportError` traceback is exposed

#### Scenario: MissingJustBashExtraRaises

- **GIVEN** the `just-bash` package is not installed
- **WHEN** `resolve_execution_provider("just-bash", config)` is called
- **THEN** an error is raised instructing the caller to run `pip install ai-vfs[just-bash]` (or
  equivalent); no `ImportError` traceback is exposed

#### Scenario: VfsImportsWithoutAnyProvider

- **GIVEN** neither execution extra is installed
- **WHEN** the `vfs` package is imported and a non-execute VFS operation is performed
- **THEN** it succeeds; the absence of any execution provider does not break the VFS layer
