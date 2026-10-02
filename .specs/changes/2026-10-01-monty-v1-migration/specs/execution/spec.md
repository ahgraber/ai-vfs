# Delta for Execution

## MODIFIED Requirements

### Requirement: ExecutionProtocol

> Previously: the protocol had no `close`; providers held no resources across calls.

The system SHALL define an `ExecutionProvider` protocol with `execute`, `capabilities`,
`reset`, and `close` methods.
`execute(code, fs_ops, fs_port, resource_limits)` SHALL be an `async def` accepting a code
string, an `FsOperations` instance (the injected shell verbs), an `FsPort` instance (the
session-backed filesystem a provider mounts as the sandbox's native filesystem), and a
`ResourceLimits` value, and SHALL return an `ExecutionResult`.
(End-to-end timeout is enforced by `vfs.execute` via `asyncio.wait_for`; providers may use
`resource_limits.timeout_seconds` as a secondary inner limit.)
`capabilities()` SHALL return an `ExecutionCapabilities` value describing the provider's language,
tier, whether it supports async execution, and whether it enforces the in-sandbox memory limit.
`reset()` SHALL return `None` and perform any provider-level state reset.
`close()` SHALL be an `async def` that releases every resource the provider holds, such as sandbox worker processes; a provider that holds none returns without effect.

`ExecutionResult` SHALL be a frozen dataclass with fields `success: bool`, `output: Any`, `error_type: str | None`, `error_message: str | None`, `stderr: str` (default `""`), and `output_truncated: bool` (default `False`).
`stderr` SHALL carry the diagnostic text the run wrote to standard error, whether the run succeeded or failed; a provider with no standard-error stream leaves it empty.
`output_truncated` SHALL be `True` if and only if a command in the run delivered fewer results than existed because of `max_result_items` without a cursor to continue (the just-bash `ls`/`grep`/`find`/`glob` builtins), so a caller learns of truncation even when a pipeline or a zero exit status hides it.
`ExecutionCapabilities` SHALL be a frozen dataclass with fields `supports_async: bool`, `language: str`, `tier: str`, and `enforces_memory_limit: bool` (default `False`).
`enforces_memory_limit` reports whether the provider honours `max_memory_bytes` inside the sandbox; the remaining limits are enforced uniformly regardless of provider, so memory is the only provider-variable guarantee callers must feature-detect.
`ResourceLimits` SHALL be a dataclass with fields `timeout_seconds: float`, `max_memory_bytes: int | None`, `max_operations: int`, `max_read_bytes: int | None`, `max_write_bytes: int | None`, and `max_result_items: int | None`, with defaults `timeout_seconds=30.0`, `max_operations=1000`, and `max_result_items=100`.
`max_read_bytes` caps the content size returned by a single direct read (`cat`/`head`/`tail` or a native-mount read), and `max_write_bytes` caps the payload accepted by a single write (both the injected `write` verb and a native-mount write); an oversized read/write is refused (a structured error for the injected verbs, or `ResourceLimitExceededError` for the native-mount surface) rather than causing a host OOM.
`max_result_items` caps the items one call returns from the injected `ls`/`grep`/`find`/`glob` verbs, the output of the just-bash `ls`/`grep`/`find`/`glob` builtins, and a directory listing through the FS-port; `None` removes the cap.
A capped result SHALL say so: the injected verbs through `next_cursor` and `truncated_by`, the just-bash builtins through a stderr line and `ExecutionResult.output_truncated`, and the FS-port listing by refusing the call.
The operation budget (`max_operations`) and the `max_read_bytes`/`max_write_bytes` caps SHALL be enforced across BOTH the injected `FsOperations` verbs AND the `FsPort` native mount via a single shared counter, so native `open`/`pathlib` file I/O is governed identically to the injected verbs.

Serves: crash-isolated-sandbox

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

#### Scenario: CloseWithoutResourcesIsNoOp

- **GIVEN** a provider that holds no resources (just-bash)
- **WHEN** `close()` is awaited
- **THEN** it returns without error

### Requirement: ExecutionProviderRegistry

> Previously: `vfs.execute` resolved a new provider on every call and ignored `config`; no provider outlived one call.

The system SHALL provide `resolve_execution_provider(name, config)` that maps a provider name string to an `ExecutionProvider` instance configured from `config`, using lazy imports following the same pattern as the metadata and blob resolver factories.
A VFS SHALL resolve each provider name at most once, on the first `execute` that names it, SHALL reuse that provider for every later `execute` that names it, and SHALL close every provider it resolved when the VFS closes.
A VFS on which no `execute` runs SHALL start no provider and no sandbox worker.
When a provider name is unknown, `resolve_execution_provider` SHALL raise with a clear actionable message (e.g. "Unknown provider 'X'").
When a provider requires an optional extra that is not installed, `resolve_execution_provider` SHALL raise with a clear "install ai-vfs[extra]" message naming that provider's extra, rather than an import-error traceback.
`MontyExecutionProvider` SHALL be registered behind the `monty` extra and the just-bash provider behind the `just-bash` extra; the `codemode` umbrella extra installs both.
The VFS layer SHALL import and operate with no execution provider installed; providers are resolved only on demand.

Serves: crash-isolated-sandbox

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

#### Scenario: ProviderReusedAcrossExecuteCalls

- **GIVEN** a VFS and the `monty` extra installed
- **WHEN** `vfs.execute` runs twice with `provider_name="monty"`, including twice concurrently on a VFS that has not run code before
- **THEN** both runs use one provider instance

#### Scenario: VfsCloseClosesResolvedProviders

- **GIVEN** a VFS that has run code with the Monty provider
- **WHEN** `vfs.close()` is awaited
- **THEN** the provider is closed and no sandbox worker process remains

#### Scenario: NoProviderWithoutExecute

- **GIVEN** a VFS on which no `execute` has run
- **WHEN** it is initialized, used for file operations, and closed
- **THEN** no provider was resolved and no sandbox worker process was started

### Requirement: FsPortContract

> Previously: the FS-port had no `rename`; the only way onto an occupied path was `move` with `replace`, which moves the source's identity onto the path and displaces the occupant to the trash prefix.

The system SHALL define an **FS-port**: an async, path-based filesystem interface, backed by a `Session`, exposing whole-file `read`, `write`, `list`, `stat`, `exists`, `delete`, `move`, and `rename`, plus `mkdir` as a no-op over implicit directories.
`list(path)` SHALL return the immediate children of `path` that the principal may see — the files directly under it and its child directory prefixes (file-operations `ListDirectoryChildren`) — in the same name order.
When constructed with a `ResourceLimits` whose `max_result_items` is set, the FS-port SHALL refuse a `list` whose directory holds more children than `max_result_items` with `ResourceLimitExceededError` naming the limit, rather than return part of the directory.
`move(src, dst, replace=False)` SHALL have the `vfs.move` contract (file-operations `MoveFile`): identity and history follow the file, an occupied destination is refused unless `replace` is set, and a directory-style source moves the subtree.
`rename(src, dst)` SHALL rename one file with the outcome of POSIX `rename`: when no live file owns `dst`, it SHALL have the `move` contract without `replace`; when a live file owns `dst`, that file SHALL keep its identity and history and gain a new version with the source's current content, and the source SHALL then be deleted, so the destination path's history and `rollback` reach the content it held before.
`rename` SHALL require the permissions of a single-file `move`, SHALL reject a directory-style source with `ValueError`, and SHALL change nothing when `src` and `dst` are the same path.
A failure after the destination's new version is published SHALL leave the source in place, so no content is lost.
Every FS-port operation SHALL route through the bound `Session`, so the principal's permissions are enforced and state-changing operations are audited exactly as for direct VFS calls.
The FS-port SHALL NOT expose the host operating system's filesystem.
A filesystem operation that has no VFS equivalent — symbolic links, permission-mode changes, modification-time changes — SHALL raise an unsupported-operation error rather than silently succeed.
When constructed with a `ResourceLimits` and a shared operation counter (as `vfs.execute` does for a sandboxed run), the FS-port SHALL charge each operation against the counter and SHALL refuse a read whose target exceeds `max_read_bytes` (checked via `stat` before the blob is fetched) or a write whose payload exceeds `max_write_bytes`, raising `ResourceLimitExceededError` — so a sandbox using the native mount is governed identically to the injected verbs.

Serves: posix-rename-in-sandbox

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

#### Scenario: FsPortListIncludesChildDirectories

- **GIVEN** files `/p/b.txt`, `/p/a/x.txt`, and `/p/c/d/y.txt`
- **WHEN** `list("/p")` is called on an FS-port
- **THEN** it returns `/p/a/`, `/p/b.txt`, and `/p/c/` in that order

#### Scenario: FsPortListOverCeilingRefused

- **GIVEN** an FS-port constructed with `ResourceLimits(max_result_items=3)` and a directory with four children
- **WHEN** `list` is called on that directory
- **THEN** `ResourceLimitExceededError` naming `max_result_items` is raised, and a `list` of a directory with three children succeeds

#### Scenario: FsPortRenameOntoLiveFileOverwritesInPlace

- **GIVEN** an FS-port whose principal has read, delete, and write permission, a file G at `/report.md` with versions 1 through 3, and a file at `/report.tmp`
- **WHEN** `rename("/report.tmp", "/report.md")` is called
- **THEN** `/report.md` is still G, its version 4 has `/report.tmp`'s content, `/report.tmp` is absent, nothing is added under `/.trash/`, and a rollback of `/report.md` to version 3 restores the prior content

#### Scenario: FsPortRenameOntoSamePathChangesNothing

- **GIVEN** an FS-port and a file at `/a.md` with three versions
- **WHEN** `rename("/a.md", "/a.md")` is called
- **THEN** `/a.md` still has three versions and its content is unchanged

#### Scenario: FsPortRenameOntoFreePathMoves

- **GIVEN** an FS-port and a file F at `/a.md` with three versions, and no live file at `/b.md`
- **WHEN** `rename("/a.md", "/b.md")` is called
- **THEN** `/b.md` is F with its three versions and `/a.md` is absent

### Requirement: MontyProviderIntegration

> Previously: Monty ran sandboxed code inside the host process (pydantic-monty 0.0.18), one interpreter per call, with no worker pool; a run could also be stopped by Monty's own limit on host calls.
>
> **Note:** All scenarios in this requirement depend on the `monty` optional extra
> (`pydantic-monty>=1,<2`). Tests are marked
> `pytest.mark.skipif(not HAS_MONTY, reason="pydantic-monty not installed")`.

The system SHALL provide `MontyExecutionProvider` as an optional execution provider behind the `monty` extra.
Its `execute` method SHALL run the sandboxed code in a sandbox worker process separate from the host process, with both surfaces wired: the async `FsOperations` callables callable by name from sandboxed code (the injected verbs — `grep`/`find`/`glob` and the file-I/O verbs), and the FS-port mounted as the sandbox's native filesystem (see `MontyNativeFilesystemMount`).
Each `execute` SHALL start from fresh interpreter state: names a previous run defined SHALL NOT be visible to the next run.
A sandbox worker that crashes or exceeds its memory limit SHALL produce `ExecutionResult(success=False, error_type="provider_error")` with no host path in `error_message`, SHALL NOT terminate the host process, and SHALL NOT affect later `execute` calls.
The provider SHALL run sandbox workers from a pool configured by `VFSConfig`: `monty_max_workers` caps the runs that execute at once (default: the host CPU count), `monty_min_workers` workers stay started while the provider is open (default 1), and a worker is replaced after `monty_max_runs_per_worker` runs (default: never).
An `execute` that finds every worker busy SHALL wait for one, and the wait SHALL count toward `timeout_seconds`.
The provider SHALL resolve directly to the output value and construct `ExecutionResult` from it.
`timeout_seconds` SHALL also bound the run's execution time inside the sandbox, and `max_memory_bytes` SHALL bound its memory.
The sandbox SHALL NOT end a run for the number of file operations it performs before the run exhausts `max_operations`, so the VFS operation budget is the only cap on a run's file operations.
Monty-internal errors (sandbox timeout, memory limit, syntax error, worker crash) SHALL be mapped to `ExecutionResult(success=False, error_type="provider_error", ...)` with no host path in `error_message`.

Serves: crash-isolated-sandbox, one-io-budget

#### Scenario: SimpleExpressionReturnsOutput

- **GIVEN** `MontyExecutionProvider` is instantiated and `pydantic-monty` is installed
- **WHEN** `vfs.execute("1 + 2", ...)` is called
- **THEN** `ExecutionResult(success=True, output=3)` is returned

#### Scenario: NativeFilesystemAccessFromSandbox

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** Monty sandbox code reads it via native `open`/`pathlib` and writes it back via
  native `open(path, "w").write(...)` (no injected verb)
- **THEN** the VFS content is returned and the native write persists a new version,
  demonstrating the mount is wired alongside the injected verbs

#### Scenario: GrepBridgesAsyncSearch

- **GIVEN** a session with files indexed for native text search
- **WHEN** Monty sandbox code calls `grep(pattern, path)` by name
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

#### Scenario: RunsDoNotShareState

- **GIVEN** a run that defines `x = 1`
- **WHEN** a later `execute` evaluates `x`
- **THEN** the later run fails with a name error reported as `provider_error`

#### Scenario: WorkerCrashLeavesHostRunning

- **GIVEN** sandbox code that exceeds `max_memory_bytes`
- **WHEN** `vfs.execute` runs it, then runs `1 + 1`
- **THEN** the first result is `provider_error` with no host path, the host process is still running, and the second returns `2`

#### Scenario: OperationBudgetIsTheOnlyIoCap

- **GIVEN** sandbox code that reads a file 1500 times through the native mount
- **WHEN** it runs with `max_operations=2000`, then with `max_operations=1000`
- **THEN** the first run succeeds, and the second fails with `error_type="budget_exceeded"`

#### Scenario: BusyPoolQueuesRuns

- **GIVEN** `monty_max_workers=1`
- **WHEN** two `execute` calls run concurrently
- **THEN** both succeed and they do not run in the sandbox at the same time

### Requirement: MontyNativeFilesystemMount

> Previously: every sandbox rename refused an occupied destination, and the interpreter exposed no `os.rename`, `os.replace`, or `os.listdir`.

The system SHALL mount the FS-port into the Monty sandbox so that the sandboxed code's native filesystem operations (`open`, `pathlib.Path`, `os` path calls) resolve to FS-port operations on the governed VFS.
The mount SHALL be an interpreter-level virtual filesystem — a proxy into the VFS — and SHALL NOT attach or expose any host operating-system filesystem to the sandbox.
Every native directory listing the sandbox interpreter exposes SHALL return the files and child directories the FS-port `list` returns, and SHALL fail when that `list` is refused for exceeding `max_result_items`.
The interpreter exposes two listing calls, `Path.iterdir` and `os.listdir`; it provides no `os.scandir`, `os.walk`, `Path.glob`, `Path.rglob`, or `glob` module.
Every rename verb the sandbox exposes — `Path.rename`, `os.rename`, and `os.replace` — SHALL resolve to the FS-port `rename`: a file renamed onto a path no live file owns moves with its identity and history, and a file renamed onto a live file overwrites that file in place.
The mount SHALL serve the sandbox's filesystem calls without blocking the host event loop and without losing the VFS's permission and audit enforcement.
A VFS error raised inside a bridged callback (e.g. `PermissionDeniedError`, `NotFoundError`, `DestinationExistsError`) SHALL retain its identity across the sandbox worker boundary, so `vfs.execute`'s error-translation table maps it to its structured `error_type` rather than a generic provider/internal error.

Serves: posix-rename-in-sandbox, crash-isolated-sandbox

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

#### Scenario: NativeIterdirShowsSubdirectories

- **GIVEN** files `/p/b.txt` and `/p/a/x.txt`
- **WHEN** sandboxed code calls `list(Path("/p").iterdir())`
- **THEN** the result names the child directory `a` and the file `b.txt`

#### Scenario: NativeIterdirOverCeilingFails

- **GIVEN** `ResourceLimits(max_result_items=3)` and a directory with four children
- **WHEN** sandboxed code calls `Path.iterdir` on that directory
- **THEN** the call fails, and the structured result reaching `vfs.execute` carries the resource-limit `error_type`

#### Scenario: NativeRenameOntoLiveFileOverwritesInPlace

- **GIVEN** a file G at `/report.md` with versions 1 through 3 and a file at `/report.tmp`
- **WHEN** sandboxed code renames `/report.tmp` onto `/report.md` with each of `os.replace`, `os.rename`, and `Path.rename` in turn
- **THEN** each time `/report.md` is still G with one more version holding the renamed content, `/report.tmp` is absent, and nothing is added under `/.trash/`

#### Scenario: NativeRenameOntoFreePathMoves

- **GIVEN** a file F at `/a.md` with three versions and no file at `/b.md`
- **WHEN** sandboxed code calls `os.rename("/a.md", "/b.md")`
- **THEN** `/b.md` is F with its three versions and `/a.md` is absent

#### Scenario: NativeListdirShowsSubdirectories

- **GIVEN** files `/p/b.txt` and `/p/a/x.txt`
- **WHEN** sandboxed code calls `os.listdir("/p")`
- **THEN** the result names `a` and `b.txt`

### Requirement: JustBashProvider

> Previously: `mv` refused an occupied file destination unless `-f`, and `mv -f` moved the source's identity onto the path and displaced the occupant to the trash prefix.

The system SHALL provide a just-bash execution provider that runs bash over the governed VFS by injecting an FS-port-backed filesystem, so that bash builtins (`cat`, `ls`, pipes, redirection) operate on VFS files with the principal's permissions enforced.
The provider SHALL replace the `grep`, `find`, and `glob` builtins so they resolve to the VFS search index — parity with the Monty search verbs — rather than brute-force file enumeration.
The provider SHALL replace the `ls` builtin so it resolves to the injected `ls` verb: it lists files, dot-named files included, and child directories in name order, and `ls -l` adds sizes.
`ls` of a path that is neither a visible file nor a prefix with a visible entry beneath it SHALL write `ls: cannot access '<path>': No such file or directory` to stderr and exit 2; `ls` of a visible file SHALL print that file.
The `ls`, `grep`, `find`, and `glob` builtins SHALL write at most `max_result_items` results to stdout; when more results exist, each SHALL write exactly one stderr line of the form `<verb>: output truncated after <n> results; narrow the pattern or path`, SHALL set `ExecutionResult.output_truncated`, and SHALL exit with the status it would have had without truncation.
These builtins SHALL accept no paging flags.
The replaced builtins SHALL accept only these options, alone or combined as short flags, and each option listed as a no-op SHALL NOT change the output:

| Builtin | Supported       | Accepted as no-ops |
| ------- | --------------- | ------------------ |
| `ls`    | `-l`            | `-1`, `-a`, `-A`   |
| `grep`  | `-r`, `-R`      | `-n`, `-H`, `-E`   |
| `find`  | `-name PATTERN` | none               |
| `glob`  | none            | none               |
| `mv`    | `-f`, `-n`      | none               |

Any other option SHALL make the builtin write `<verb>: unsupported option <option>; supported: <list>` to stderr and exit 2 without running the operation.
An argument `--` SHALL end the options, so every later argument is an operand.
`grep`, `find`, and `ls` SHALL process each path operand in turn, and relative operands and the `glob` scope SHALL resolve against the shell's current directory, including after a `cd` in the script.
`grep PATTERN` with no path operand SHALL match the lines of its standard input (none when nothing was piped), printing each matching line and exiting 1 when none matches, as GNU `grep` does; with `-r` or `-R` and no path operand it SHALL search the current directory.
Unlike GNU `grep`, which refuses a directory operand without `-r`, `grep` SHALL search a directory operand recursively whether or not `-r` is given, because agents address directories directly; POSIX leaves directory operands undefined.
The provider SHALL return the run's stderr in `ExecutionResult.stderr` whether the run succeeded or failed.
When the FS-port refuses a listing for exceeding `max_result_items` during a run, the run SHALL fail with `error_type="budget_exceeded"` even if a command caught the error, so a command that swallows the refusal cannot turn it into a successful partial result.
`mv SRC DST` with a file source SHALL resolve to the FS-port `rename`, so a live destination file is overwritten in place; `mv -f` SHALL behave the same for a file source.
`mv -n SRC DST` SHALL leave a live destination file unchanged, write `mv: not replacing '<DST>'` to stderr, and exit 1.
With a directory-style source, `mv` and `mv -n` SHALL refuse when a live file owns any destination path the move would take, exit 1, and name no path below the destination prefix; `mv -f` SHALL move the subtree with `replace`, displacing each live occupant to the trash prefix.
Filesystem operations with no VFS equivalent SHALL raise unsupported, consistent with the FS-port.
When a script runs to completion but exits non-zero, the provider SHALL return `ExecutionResult(success=False, error_type="nonzero_exit")` carrying the script's stderr in `error_message` (and stdout in `output`), so a failing command is not reported as a success.

Serves: posix-rename-in-sandbox, hidden-names-stay-hidden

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

#### Scenario: BashLsShowsSubdirectoriesInNameOrder

- **GIVEN** files `/p/b.txt`, `/p/a.txt`, and `/p/a/x.txt`
- **WHEN** sandboxed bash runs `ls /p`
- **THEN** stdout lists `a`, `a.txt`, and `b.txt` in that order

#### Scenario: BashOutputTruncationNamed

- **GIVEN** `max_result_items=10` and more than 10 results for each of `ls /p`, `grep PATTERN /p`, `find /p`, and `glob '**/*'`
- **WHEN** sandboxed bash runs each command
- **THEN** each writes 10 results to stdout and exactly one stderr line `<verb>: output truncated after 10 results; narrow the pattern or path`, and `grep`, `find`, and `glob` exit 0

#### Scenario: BashOutputUntruncatedHasNoNotice

- **GIVEN** `max_result_items=10` and 10 results for `grep PATTERN /p`
- **WHEN** sandboxed bash runs the command
- **THEN** it writes 10 results and nothing to stderr, and `ExecutionResult.output_truncated` is `False`

#### Scenario: TruncationSurvivesPipeline

- **GIVEN** `max_result_items=10` and 25 matches for `grep PATTERN /p`
- **WHEN** `vfs.execute` runs `grep PATTERN /p | wc -l` with the just-bash provider
- **THEN** the result has `success=True`, `output` holding `10`, `output_truncated=True`, and `stderr` holding the `grep` truncation notice

#### Scenario: SwallowedListingRefusalFailsRun

- **GIVEN** `max_result_items=3` and a directory `/big/` with four children
- **WHEN** `vfs.execute` runs `du /big` with the just-bash provider
- **THEN** the result has `success=False` and `error_type="budget_exceeded"`

#### Scenario: UnsupportedOptionRejected

- **GIVEN** files that `grep -i foo /p`, `grep -l foo /p`, `find /p -type d`, and `ls -R /p` would address
- **WHEN** sandboxed bash runs each command
- **THEN** each exits 2 with `<verb>: unsupported option <option>; supported: <list>` on stderr and writes nothing to stdout

#### Scenario: NoOpOptionsAccepted

- **GIVEN** files under `/p/`, including `/p/.env`
- **WHEN** sandboxed bash runs `ls -la /p`, `ls -1A /p`, and `grep -rnE PATTERN /p`
- **THEN** each succeeds; the `ls` output includes `.env` and matches `ls -l /p` and `ls /p` respectively, and the `grep` output matches `grep PATTERN /p`

#### Scenario: LsMissingPath

- **GIVEN** no file at `/nope` and no visible entry beneath `/nope/`, and a directory `/secret/` whose only files the principal may not read
- **WHEN** sandboxed bash runs `ls /nope` and `ls /secret`
- **THEN** each exits 2 with `ls: cannot access '<path>': No such file or directory` on stderr

#### Scenario: LsOfFilePrintsFile

- **GIVEN** a visible file `/p/a.txt`
- **WHEN** sandboxed bash runs `ls /p/a.txt`
- **THEN** stdout lists `/p/a.txt` and the exit status is 0

#### Scenario: GrepFiltersPipedInput

- **GIVEN** a file `/p/a.txt` holding the lines `alpha`, `needle one`, and `needle two`
- **WHEN** sandboxed bash runs `cat /p/a.txt | grep needle`
- **THEN** stdout is `needle one` and `needle two`, one per line, and the exit status is 0

#### Scenario: GrepWithoutPathReadsInput

- **GIVEN** a matching file `/w/a.txt` and a shell whose current directory is `/w/`
- **WHEN** sandboxed bash runs `grep needle` with nothing piped, then `grep -r needle`
- **THEN** the first writes nothing and exits 1, and the second writes the match in `/w/a.txt`

#### Scenario: GrepAndFindEachOperand

- **GIVEN** matching files under `/a/` and `/b/`
- **WHEN** sandboxed bash runs `grep PATTERN /a /b` and `find /a /b`
- **THEN** each command writes the results for `/a` followed by the results for `/b`

#### Scenario: RelativeOperandsFollowShellCwd

- **GIVEN** files `/w/sub/a.txt` and `/sub/decoy.txt`
- **WHEN** sandboxed bash runs `cd /w && ls sub && grep PATTERN sub && find sub && glob 'sub/*'`
- **THEN** every command addresses `/w/sub/` and none addresses `/sub/`

#### Scenario: BashMvOverwritesFileInPlace

- **GIVEN** a live file G at `/b.md` with versions 1 through 3 and a file at `/a.md`
- **WHEN** sandboxed bash runs `mv /a.md /b.md`, and in a second setup `mv -f /a.md /b.md`
- **THEN** each time the command exits 0, `/b.md` is still G with a version 4 holding `/a.md`'s content, `/a.md` is absent, and nothing is added under `/.trash/`

#### Scenario: BashMvNoClobberKeepsDestination

- **GIVEN** live files at `/a.md` and `/b.md`
- **WHEN** sandboxed bash runs `mv -n /a.md /b.md`
- **THEN** stderr has `mv: not replacing '/b.md'`, the command exits 1, and both files are unchanged

#### Scenario: BashMvDirectoryRefusesOccupiedDestination

- **GIVEN** files under `/src/` and a live file at `/dst/b.md` that the principal can write but not read
- **WHEN** sandboxed bash runs `mv /src/ /dst/`
- **THEN** the command exits 1, stderr names no path below `/dst/`, and no file has changed path

#### Scenario: BashMvForceMergesDirectory

- **GIVEN** files `/src/a.md` and `/src/b.md`, and a live file G at `/dst/b.md`
- **WHEN** sandboxed bash runs `mv -f /src/ /dst/`
- **THEN** both source files are under `/dst/` with their histories, and G is live at its trash path `/.trash/<G-id>/b.md`
