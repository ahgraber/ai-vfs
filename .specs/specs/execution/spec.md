# Execution — Spec

## Purpose

Agents work by writing code, and that code must reach files only as the principal running it could.
This capability covers the execution provider protocol, the FS-port and shell verbs that are a sandbox's only access to files, `vfs.execute` with its permission check, resource limits, and error translation, the Monty and just-bash providers, and the provider registry.

## Requirements

### Requirement: ExecutionProtocol

The system SHALL define an `ExecutionProvider` protocol with `execute` and `capabilities` methods, and no other method.
`execute(*, code, fs_ops, fs_port, resource_limits)` SHALL be an `async def` accepting a code string, an `FsOperations` instance (the injected shell verbs), an `FsPort` instance (the session-backed filesystem a provider mounts as the sandbox's native filesystem), and a `ResourceLimits` value, and SHALL return an `ExecutionResult`.
(`vfs.execute` enforces the end-to-end timeout; providers may use `resource_limits.timeout_seconds` as a secondary inner limit.) `capabilities()` SHALL return an `ExecutionCapabilities` value describing the provider's language, tier, whether it supports async execution, and whether it enforces the in-sandbox memory limit.

`ExecutionResult` SHALL be a frozen dataclass with fields `success: bool`, `output: Any`, `error_type: str | None`, `error_message: str | None`, `stderr: str` (default `""`), `output_truncated: bool` (default `False`), and `exit_code: int | None` (default `None`).
`stderr` SHALL carry the diagnostic text that reached the run's standard error, whether the run succeeded or failed; a provider with no standard-error stream leaves it empty.
`exit_code` SHALL be the script's exit status whenever a run ends because the script exited, `0` included; it SHALL be `None` when the run ended for another reason (a timeout, a VFS error, a provider failure), and a provider whose scripts have no exit status leaves it `None`.
An `ExecutionResult` SHALL refuse construction with `ValueError` when `success` is `True` and `error_type` is set, when `success` is `False` and `error_type` is `None`, or when `error_type` is `"nonzero_exit"` and `exit_code` is `None` or `0`; `vfs.execute` SHALL report a provider that builds such a result as a failed run with `error_type="internal_error"`.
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

#### Scenario: SandboxCallsChargedOnEntry

- **GIVEN** a sandboxed run with `max_operations=2`
- **WHEN** the code makes two calls the VFS refuses (a `mkdir` where the principal may not write, or an `ln -s` in just-bash), then reads a file
- **THEN** each refused call is charged one operation and the read raises `OperationBudgetExceededError`

#### Scenario: ExecutionResultFields

- **GIVEN** `ExecutionResult(success=True, output=42)` is constructed
- **WHEN** the fields are inspected
- **THEN** `success` is `True`, `output` is `42`, `error_type` is `None`, `error_message` is `None`, `stderr` is `""`, `output_truncated` is `False`, and `exit_code` is `None`

#### Scenario: ExecutionResultFailureFields

- **GIVEN** `ExecutionResult(success=False, error_type="conflict", error_message="Version conflict; re-read and retry")` is constructed
- **WHEN** the fields are inspected
- **THEN** `success` is `False`, `error_type` is `"conflict"`, and `error_message` is non-empty

#### Scenario: ContradictoryResultRefused

- **GIVEN** `ExecutionResult` fields that contradict each other: `success=True` with `error_type="timeout"`, `success=False` with no `error_type`, or `error_type="nonzero_exit"` with `exit_code` `None` or `0`
- **WHEN** the result is constructed
- **THEN** construction raises `ValueError`

#### Scenario: ContradictoryProviderResultFailsRun

- **GIVEN** a provider whose `execute` builds `ExecutionResult(success=True, error_type="timeout")`
- **WHEN** `vfs.execute` runs code through it
- **THEN** the run returns `success=False` and `error_type="internal_error"`

#### Scenario: ShellRunReportsExitCode

- **GIVEN** a shell provider (just-bash)
- **WHEN** one script runs `grep needle /p/a.txt` where no line matches, and another runs `echo ok`
- **THEN** the first result has `success=False`, `error_type="nonzero_exit"`, and `exit_code=1`, and the second has `success=True` and `exit_code=0`

#### Scenario: RunEndedByVfsErrorHasNoExitCode

- **GIVEN** a shell provider (just-bash)
- **WHEN** a script exceeds its operation budget and the run ends on the budget error
- **THEN** the result has `error_type="budget_exceeded"` and `exit_code=None`

#### Scenario: RefusedListingKeepsExitCode

- **GIVEN** a bash provider whose script can catch the FS-port's refused listing, and a directory holding more children than `max_result_items`
- **WHEN** a script lists that directory, catches the refusal, and exits 0
- **THEN** the result has `success=False`, `error_type="budget_exceeded"`, and `exit_code=0`, because the script itself exited

#### Scenario: ProviderWithoutExitStatus

- **GIVEN** a provider whose scripts have no exit status (Monty)
- **WHEN** code runs to completion, and other code raises an uncaught exception
- **THEN** both results have `exit_code=None`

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

#### Scenario: FsPortReadWriteRouteThroughSession

- **GIVEN** an FS-port bound to a `(namespace, principal)` with read+write permission
- **WHEN** `write` then `read` are called for a path
- **THEN** the write creates a new VFS version and the read returns its content — both subject to the principal's permission checks

#### Scenario: FsPortRejectsUnauthorizedPath

- **GIVEN** an FS-port whose principal lacks read permission on a path
- **WHEN** `read` is called for that path
- **THEN** `PermissionDeniedError` is raised

#### Scenario: FsPortMkdirIsNoOp

- **GIVEN** an FS-port over the VFS (directories are implicit prefixes) whose principal may write a path
- **WHEN** `mkdir` is called for that path
- **THEN** the call succeeds without creating a directory entity, and writing a file under that prefix later still works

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

The system SHALL provide an `FsOperations` dataclass whose callable fields are exactly the ten shell wrappers (`cd`, `pwd`, `cat`, `head`, `tail`, `ls`, `grep`, `find`, `glob`, `write`).
Whole-file `read`, `stat`, and `delete` for sandboxed code SHALL go through the FS-port, which shares the operation budget and the read size limit with the injected verbs (`ExecutionProtocol`).
The system SHALL provide a `fs_operations_for(session, *, resource_limits)` factory that returns an `FsOperations` instance whose wrappers are bound to the session and share one operation budget.
All shell wrappers except `pwd` and `cd` SHALL resolve relative paths against the session's current directory.

Each invocation of any shell wrapper SHALL be charged one operation against the shared operation budget.
When the charged operations reach `resource_limits.max_operations`, the next call SHALL raise `OperationBudgetExceededError` and SHALL perform no VFS operation.
The counter SHALL be scoped to a single `FsOperations` instance; separate calls to `fs_operations_for` produce independent counters.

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

- **GIVEN** two separate `FsOperations` instances each with `max_operations=10`, both having exhausted their budgets
- **WHEN** each is inspected independently
- **THEN** calls against one instance do not affect the counter of the other

### Requirement: ShellOperationsLayer

Each `FsOperations` shell wrapper SHALL return the result of the corresponding VFS operation on the resolved path, as follows:

- `grep(pattern, path, *, recursive=True, limit=None, cursor=None)` returns the matches of a REGEX search for `pattern` in the resolved scope, as match dicts with `path`, `line_number`, `match_context`, and `score`; re-raises `ReadBudgetExceededError`, `ReindexRequiredError`, and `IndexUnavailableError` unchanged.
  When `recursive=False`, only matches in files directly under the resolved scope are returned, and every page still meets `CollectionPaging` (no empty page that is not the last).
  When `path` names a visible file, only that file's lines are matched, in line order, and the matches page per `CollectionPaging` like any other result.
- `find(path, *, limit=None, cursor=None, **predicates)` returns the files a FIND search of `path` selects with `find_predicates=FindPredicates(**predicates)`.
- `glob(pattern, *, path=None, limit=None, cursor=None)` returns the files a GLOB search for `pattern` selects over `path`, or over the current directory when `path` is `None`.
- `cat(path)` returns the content of the file at `path` decoded as strict UTF-8; undecodable content yields a structured error.
  Returns `{"lines": [...], "error": None}`; content split on `\n` only (`\r` kept in line content); trailing-newline presence preserved.
  A path beginning with `//` is accepted as a canonical absolute path by the POSIX path resolver and is permission-checked like any other absolute path.
  Raises a structured error (not host OOM) if content exceeds `resource_limits.max_read_bytes`; when `max_read_bytes` is set, an oversized file is refused before any of its content is fetched.
- `head(path, n)` / `tail(path, n)` → same UTF-8 decode and line model as `cat`, returning the sliced lines as `{"lines": [...], "error": None}`.
- `ls(path, *, long=False, limit=None, cursor=None)` returns the immediate children of `path` (file-operations `ListDirectoryChildren`), each entry a dict with fields `name`, `path`, `is_dir`, `version_number`, and `updated_at` (`version_number` and `updated_at` are `None` for a directory).
  `size` is included only when `long=True`, from one batched stat of the files on the page (file-operations `BatchedStat`).
- `write(path, data)` writes `data` as a new version of `path`; returns `{"version_number": int, "size": int, "error": None}` (a plain marshalable dict, not the raw `VersionMeta` model).
  A payload over `resource_limits.max_write_bytes` writes nothing and returns `{"version_number": None, "size": 0, "error": {"code": "oversized_write", "message": ...}}`.

Every shell wrapper SHALL obtain file content, file metadata, sizes, and versions only through the bound `Session`, and SHALL NOT call the metadata store or the blob store directly, so every store call it makes is permission-checked and made inside a VFS operation span.

`ls`, `grep`, `find`, and `glob` SHALL return a plain marshalable page dict `{"items": [...], "next_cursor": str | None, "truncated_by": str | None}` with the meaning of file-operations `CollectionPaging`.
Each call SHALL return at most `min(limit, resource_limits.max_result_items)` items, where an absent `limit` counts as `max_result_items`.
When `max_result_items` reduced the page below the caller's `limit`, `truncated_by` SHALL be `"max_result_items"`.
A `next_cursor` passed back to the same verb with the same arguments SHALL continue from where the previous page ended.

**Budget independence:** `ls`, `grep`, `find`, and `glob` each count as ONE operation against `ResourceLimits.max_operations` per call, including a call that continues from a cursor.
Their internal blob I/O is governed exclusively by the search layer's own read budget (search `GuardedContentReader`); it does not draw from `max_read_bytes`.
`max_read_bytes` governs only direct content reads (`cat`/`head`/`tail`, and `grep` of a file operand, which reads the whole file), not search-internal reads.

#### Scenario: GrepDispatchesToSearch

- **GIVEN** a session-backed `FsOperations` with `NativeTextSearch` active
- **WHEN** `grep(pattern, path)` is called
- **THEN** the matching lines are returned, the same matches a REGEX search of that scope returns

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

- **GIVEN** a directory with known files and one child directory
- **WHEN** `ls(path)` is called
- **THEN** each item is a dict containing `name`, `path`, `is_dir`, `version_number`, and `updated_at`; `size` is absent; the child directory appears with `is_dir` true; items are in name order

#### Scenario: LsLongIncludesSize

- **GIVEN** a directory with known entries
- **WHEN** `ls(path, long=True)` is called
- **THEN** each file item additionally contains `size`, equal to the size of the file's current version, and the page's sizes cost at most one `vfs.stat_many` operation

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

#### Scenario: VerbPageClampedByCeiling

- **GIVEN** `ResourceLimits(max_result_items=50)` and 120 files that `find` selects
- **WHEN** `find(path, limit=100)` is called, and separately `find(path)` with no `limit`
- **THEN** each returns 50 items and a non-`None` `next_cursor`; the first has `truncated_by="max_result_items"`, the second has `truncated_by` `None`

#### Scenario: VerbCursorContinues

- **GIVEN** `ResourceLimits(max_result_items=50)` and 120 matches for a `grep` pattern
- **WHEN** `grep` is called, then called again with each returned `next_cursor` until it is `None`
- **THEN** three calls return all 120 matches exactly once, and each call is charged one operation against `max_operations`

#### Scenario: NonRecursiveGrepPages

- **GIVEN** 30 matching files directly under `/src/` and 300 matching files deeper under `/src/`, and `max_result_items=10`
- **WHEN** `grep(pattern, "/src/", recursive=False)` is called and paged to its end
- **THEN** exactly the matches in the 30 direct files are returned, and every page except the last holds 10 items

#### Scenario: LsPagesChildren

- **GIVEN** 250 children under `/p/` and `max_result_items=100`
- **WHEN** `ls("/p/")` is called and paged with `next_cursor`
- **THEN** three calls return 100, 100, and 50 items in name order, each child exactly once

#### Scenario: GrepFileOperand

- **GIVEN** files `/p/a.txt` and `/p/a.txt.bak` that both hold matching lines
- **WHEN** `grep(pattern, "/p/a.txt")` is called
- **THEN** only the matching lines of `/p/a.txt` are returned, in line order

#### Scenario: GlobInPath

- **GIVEN** the current directory is `/`, and files `/proj/a.py` and `/b.py`
- **WHEN** `glob("*.py", path="/proj/")` is called
- **THEN** only `/proj/a.py` is returned

#### Scenario: LsLongMetadataReadsTraced

- **GIVEN** OTel is configured, and executed code calls `ls(path, long=True)` on a directory with files
- **WHEN** the execution completes
- **THEN** every metadata store call the verb makes is made while a VFS operation span is open, and that span is a descendant of the `vfs.execute` span

#### Scenario: GrepFileOperandOversizedRefused

- **GIVEN** `ResourceLimits(max_read_bytes=N)` and a file larger than `N` bytes
- **WHEN** `grep(pattern, path)` names that file
- **THEN** `ResourceLimitExceededError` is raised before the file content is read, and every metadata store call the verb makes is made while a VFS operation span is open

### Requirement: VfsExecutePermission

The system SHALL provide `vfs.execute(code, *, namespace_id, principal_id, provider_name, timeout=None, resource_limits=None, cwd="/")`; every argument after `code` SHALL be keyword-only (file-operations `KeywordOnlyArguments`).
`cwd` must be a canonical path and defaults to `"/"`.
`vfs.execute` uses a two-tier error contract:

**Tier 1 — raises for caller-side errors (before dispatch):**

- `ValueError` for malformed arguments (non-canonical `cwd`), a `cwd` in the trash prefix (file-operations `TrashPrefix`), or unknown provider name.
- `PermissionDeniedError` if the principal does not have `execute` permission on `cwd`, or does not have `read` permission on `cwd`, because a run reads its `cwd` (consistent with every other VFS operation; no code runs and no file is touched).

Both permission checks SHALL run before the provider name is resolved, so a principal that lacks either permission gets `PermissionDeniedError` whatever `provider_name` it passes.

**Tier 2 — returns `ExecutionResult(success=False, ...)` for errors arising during execution.**

If the caller-side checks pass, `vfs.execute` SHALL run the code on the named provider with the injected verbs and the FS-port bound to the principal, the namespace, and `cwd`, and SHALL end the run when `timeout` elapses.
Sandbox filesystem access is NOT confined to the execute scope (`cwd`); it is governed by the principal's normal read/write/delete permissions.
The `execute` permission gates entry at a scope; per-operation permissions gate every FS call inside.

#### Scenario: ExecuteRequiresPermission

- **GIVEN** a principal with no `execute` permission on the namespace
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="monty")` is called
- **THEN** `PermissionDeniedError` is raised, no provider is resolved, no code runs, and no file is touched

#### Scenario: ExecuteWithoutReadDeniedBeforeProvider

- **GIVEN** a principal with `execute` and without `read` permission on `/w/`
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="nonexistent", cwd="/w/")` is called
- **THEN** `PermissionDeniedError` is raised, not `ValueError`, and no code runs and no file is touched

#### Scenario: ExecuteUnknownProviderRefused

- **GIVEN** a principal with `execute` and `read` permission on `/`
- **WHEN** `vfs.execute(code, namespace_id=namespace_id, principal_id=principal_id, provider_name="nonexistent")` is called
- **THEN** `ValueError` naming the provider is raised and no code runs

#### Scenario: ExecuteGrantedAllows

> Requires the `monty` extra; mark `pytest.mark.skipif(not HAS_MONTY, ...)`.

- **GIVEN** a principal with `execute` and `read` permission on `/workspace/` and `cwd="/workspace/"`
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

### Requirement: VfsExecuteErrorTranslation

`vfs.execute` SHALL translate exceptions raised after provider dispatch begins into a structured `ExecutionResult(success=False, error_type=...)` per the following table; no raw traceback, host path, or adapter-internal detail SHALL appear in `error_message`.

| Source                         | `error_type`           |
| ------------------------------ | ---------------------- |
| `asyncio.TimeoutError`         | `"timeout"`            |
| `PermissionDeniedError`        | `"permission_denied"`  |
| `NotFoundError`                | `"not_found"`          |
| `ConflictError`                | `"conflict"`           |
| `RetryableTransactionError`    | `"conflict"`           |
| `VersionCollisionError`        | `"conflict"`           |
| `OperationBudgetExceededError` | `"budget_exceeded"`    |
| `ResourceLimitExceededError`   | `"budget_exceeded"`    |
| `ReadBudgetExceededError`      | `"search_unavailable"` |
| `ReindexRequiredError`         | `"search_unavailable"` |
| `IndexUnavailableError`        | `"search_unavailable"` |
| `DestinationExistsError`       | `"destination_exists"` |
| `UnsupportedOperationError`    | `"unsupported"`        |
| `SearchTypeUnsupportedError`   | `"unsupported"`        |
| `PathRefusedError`             | `"path_refused"`       |
| Unexpected `Exception`         | `"internal_error"`     |

Every VFS error class SHALL have a row, so a VFS error never reports `"internal_error"`.

A provider MAY additionally return a provider-specific `error_type` for an outcome that is not a VFS error — e.g. the just-bash provider returns `error_type="nonzero_exit"` when a script runs to completion but exits non-zero.

When the run's timeout elapses (the `timeout` argument, or else the `timeout_seconds` of the run's resource limits), `vfs.execute` cancels the provider's run and returns `ExecutionResult(success=False, error_type="timeout")`, unless a VFS error ended the run's VFS work before the timeout; the result then reports that error's `error_type`.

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

- **GIVEN** a sandbox run that exceeds its timeout
- **WHEN** the timeout elapses
- **THEN** `ExecutionResult(success=False, error_type="timeout")` is returned and the provider task is cancelled

#### Scenario: UnexpectedExceptionSanitized

- **GIVEN** an unexpected exception (not a known VFS error) is raised inside the sandbox
- **WHEN** `vfs.execute` catches it
- **THEN** `ExecutionResult(success=False, error_type="internal_error")` is returned; `error_message` contains no traceback or host path

#### Scenario: UnsupportedTranslated

- **GIVEN** a sandbox operation raises `UnsupportedOperationError`, or a search raises `SearchTypeUnsupportedError`
- **WHEN** it propagates to `vfs.execute`
- **THEN** `ExecutionResult(success=False, error_type="unsupported")` is returned

#### Scenario: RefusalTranslated

- **GIVEN** a Monty script that writes into the trash prefix and does not catch the error
- **WHEN** the `PathRefusedError` propagates to `vfs.execute`
- **THEN** `ExecutionResult(success=False, error_type="path_refused")` is returned, and `error_message` is a fixed message that names no path

### Requirement: MontyProviderIntegration

> **Note:** All scenarios in this requirement depend on the `monty` optional extra
> (`pydantic-monty>=0.0.18,<0.1`). Tests are marked
> `pytest.mark.skipif(not HAS_MONTY, reason="pydantic-monty not installed")`.

The system SHALL provide `MontyExecutionProvider` as an optional execution provider behind the `monty` extra.
Its `execute` method SHALL run the sandboxed code with both surfaces available: the injected verbs as functions the code can call (kept additively: `grep`/`find`/`glob` and the file-I/O verbs), and the FS-port mounted as the sandbox's native filesystem (see `MontyNativeFilesystemMount`).
A call to an injected verb SHALL NOT block the host event loop.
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
- **WHEN** Monty sandbox code reads it via native `open`/`pathlib` and writes it back via native `open(path, "w").write(...)` (no injected verb)
- **THEN** the VFS content is returned and the native write persists a new version, demonstrating the mount is available alongside the injected verbs

#### Scenario: GrepBridgesAsyncSearch

- **GIVEN** a session with files indexed for native text search
- **WHEN** Monty sandbox code calls `grep(pattern, path)` as an injected verb
- **THEN** the search results are returned to the sandbox, and the host event loop keeps running during the call

#### Scenario: MontyInternalTimeoutProducesProviderError

- **GIVEN** Monty sandbox code that exceeds Monty's own inner duration limit
- **WHEN** `MontyExecutionProvider.execute` receives the timeout result from Monty
- **THEN** `ExecutionResult(success=False, error_type="provider_error")` is returned; `error_message` contains no host path

#### Scenario: EventLoopHeartbeatDuringExecution

- **GIVEN** a concurrent `asyncio.Task` that records ticks at a regular interval
- **WHEN** `vfs.execute` runs a compute-heavy sandbox script via `MontyExecutionProvider`
- **THEN** the heartbeat task continues ticking throughout execution (event loop is not starved)

### Requirement: MontyNativeFilesystemMount

The system SHALL mount the FS-port into the Monty sandbox so that the sandboxed code's native filesystem operations (`open`, `pathlib.Path`, `os` path calls) resolve to FS-port operations on the governed VFS.
The mount SHALL be an interpreter-level virtual filesystem — a proxy into the VFS — and SHALL NOT attach or expose any host operating-system filesystem to the sandbox.
Every native directory listing the sandbox interpreter exposes SHALL return the files and child directories the FS-port `list` returns, and SHALL fail when that `list` is refused for exceeding `max_result_items`.
The pinned interpreter exposes one listing call, `Path.iterdir`; it provides no `os.listdir`, `os.scandir`, `os.walk`, `Path.glob`, `Path.rglob`, or `glob` module.
Every rename verb the sandbox exposes SHALL have the `vfs.move` contract without `replace` (file-operations `MoveFile`), so a sandboxed rename never displaces an occupant.
The sandbox interpreter exposes one rename verb, `Path.rename`; it provides neither `Path.replace` nor `os.rename` / `os.replace`, so sandboxed code has no replacing form.
The replacing form is reachable through `FsPort.move(replace=True)` and the just-bash `mv -f` builtin (`JustBashProvider`).
A native filesystem call from the sandbox SHALL NOT block the host event loop, and SHALL keep the VFS's permission and audit enforcement.
A VFS error raised inside a bridged callback (e.g. `PermissionDeniedError`, `NotFoundError`, `DestinationExistsError`) SHALL retain its identity through Monty's exception downcast, so `vfs.execute`'s error-translation table maps it to its structured `error_type` rather than a generic provider/internal error.

#### Scenario: NativeOpenReadsVfsFile

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** sandboxed Monty code calls `open("/path").read()` (or `Path("/path").read_text()`)
- **THEN** the VFS file's current content is returned to the sandbox

#### Scenario: NativeWritePersistsVersion

- **GIVEN** the principal has write permission on a path
- **WHEN** sandboxed Monty code writes to that path via native filesystem calls — both `open(path, "w").write(...)` (the append-callback path) and `pathlib.Path.write_text`
- **THEN** a new VFS version is created with the written content

#### Scenario: MountEnforcesPermissions

- **GIVEN** the principal lacks read permission on a path
- **WHEN** sandboxed code attempts a native read of that path
- **THEN** the read fails (permission denied); the mount does not bypass access control

#### Scenario: NativeMountDenialTranslatesToPermissionDenied

- **GIVEN** a principal that lacks read permission on a path
- **WHEN** sandbox code performs a native read of it through the mount and the resulting failure reaches `vfs.execute`
- **THEN** the structured result has `error_type="permission_denied"` (the VFS error survived Monty's downcast), not `provider_error`/`internal_error`, and `error_message` carries no host path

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
- **THEN** the call fails and both files are unchanged — the replacing form is not silently accepted, and no occupant is displaced

#### Scenario: NativeIterdirShowsSubdirectories

- **GIVEN** files `/p/b.txt` and `/p/a/x.txt`
- **WHEN** sandboxed code calls `list(Path("/p").iterdir())`
- **THEN** the result names the child directory `a` and the file `b.txt`

#### Scenario: NativeIterdirOverCeilingFails

- **GIVEN** `ResourceLimits(max_result_items=3)` and a directory with four children
- **WHEN** sandboxed code calls `Path.iterdir` on that directory
- **THEN** the call fails, and the structured result reaching `vfs.execute` carries the resource-limit `error_type`

### Requirement: JustBashProvider

The system SHALL provide a just-bash execution provider that runs bash over the governed VFS by injecting an FS-port-backed filesystem, so that bash builtins (`cat`, `ls`, pipes, redirection) operate on VFS files with the principal's permissions enforced.
The provider SHALL replace the `grep`, `find`, and `glob` builtins so they resolve to the VFS search index — parity with the Monty search verbs — rather than brute-force file enumeration.
The provider SHALL replace the `ls` builtin so it lists files, dot-named files included, and child directories in name order, and `ls -l` adds sizes; each listing it makes SHALL be permission-checked and charged as a call to the injected `ls` verb is.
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

Any other option SHALL make the builtin write `<verb>: unsupported option <option>; supported: <list>` to stderr and exit 2 without running the operation.
An argument `--` SHALL end the options, so every later argument is an operand.
`grep`, `find`, and `ls` SHALL process each path operand in turn, and relative operands and the `glob` scope SHALL resolve against the shell's current directory, including after a `cd` in the script.
`grep PATTERN` with no path operand SHALL match the lines of its standard input (none when nothing was piped), printing each matching line and exiting 1 when none matches, as GNU `grep` does; with `-r` or `-R` and no path operand it SHALL search the current directory.
Unlike GNU `grep`, which refuses a directory operand without `-r`, `grep` SHALL search a directory operand recursively whether or not `-r` is given, because agents address directories directly; POSIX leaves directory operands undefined.
The provider SHALL return the run's stderr in `ExecutionResult.stderr` whether the run succeeded or failed.
When the FS-port refuses a listing for exceeding `max_result_items` during a run, the run SHALL fail with `error_type="budget_exceeded"` even if a command caught the error, so a command that swallows the refusal cannot turn it into a successful partial result.
`mv SRC DST` SHALL have the `vfs.move` contract without `replace`, and `mv -f SRC DST` the contract with `replace` (file-operations `MoveFile`).
A file operation on a path that does not exist, or that the principal may not access, or that has no VFS equivalent, or that the VFS refuses for that path (a write into the trash, a directory moved into itself), SHALL fail only the command that made it, as in bash: the command writes its error message to stderr (`No such file or directory`, `Permission denied`, `Operation not supported`, or the VFS's refusal message) and exits non-zero, and the script continues.
Every other VFS error SHALL end the run, and `vfs.execute` SHALL report it with its `VfsExecuteErrorTranslation` `error_type`.
Where the provider cannot contain a per-file failure to one command, the run SHALL end with that error's `error_type`, never `"internal_error"`, and its `stderr` SHALL carry the error and the truncation notices and MAY omit the rest of its standard error.
The error a command reports SHALL distinguish a denied path from a missing one.
Every builtin SHALL perform its POSIX behavior on VFS files, or fail only its command with `Operation not supported`, except where this requirement states a deviation.
`touch` SHALL create each missing file empty and leave an existing file unchanged; it SHALL refuse `-d`, `-t`, and `-r`, because the VFS derives a file's modification time from its versions.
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
- **THEN** results come from the VFS search index (the overridden builtin), not brute-force enumeration of every file

#### Scenario: BashRespectsPermissions

- **GIVEN** the principal lacks read permission on a path
- **WHEN** sandboxed bash runs `cat` on that path
- **THEN** `cat` writes `cat: <path>: Permission denied` to stderr and exits 1, the file's content is not produced, and the script continues; the bash provider does not bypass access control

#### Scenario: MissingFileFailsOnlyItsCommand

- **GIVEN** no file exists at `/p/missing.txt`
- **WHEN** sandboxed bash runs `stat /p/missing.txt || echo gone`
- **THEN** the run succeeds with `gone` on stdout and `stat: cannot stat '/p/missing.txt': No such file or directory` on stderr

#### Scenario: EveryBuiltinFailsOnlyItsCommand

- **GIVEN** a file the principal may not read, and a path with no file
- **WHEN** sandboxed bash runs any builtin that takes a file operand on either path, followed by `echo after`
- **THEN** the builtin fails or succeeds on its own, `after` is printed, the run succeeds, and no output names the principal, the namespace, or the file's content; for example `wc /secret/plan.txt` writes `wc: /secret/plan.txt: Permission denied` and exits 1

#### Scenario: DeniedInputRedirectEndsTheRun

- **GIVEN** a file the principal may not read
- **WHEN** sandboxed bash runs `cat < /secret/plan.txt; echo after`
- **THEN** the run fails with `error_type="permission_denied"` and `stderr` holding `bash: /secret/plan.txt: Permission denied`

#### Scenario: AppendNeverReplacesAnUnreadableFile

- **GIVEN** a file the principal may write but not read
- **WHEN** sandboxed bash runs `echo x >> <file>`, `echo x | tee -a <file>`, or `touch <file>`, followed by `echo after`
- **THEN** the command writes `Permission denied` and fails, `after` is printed, the run succeeds, and the file's content is unchanged

#### Scenario: UnsupportedOperationFailsOnlyItsCommand

- **GIVEN** a readable file `/p/a.txt`
- **WHEN** sandboxed bash runs `chmod 644 /p/a.txt; echo after`
- **THEN** `chmod` writes `chmod: changing permissions of '/p/a.txt': Operation not supported` and exits 1, and `after` is printed

#### Scenario: RefusedPathFailsOnlyItsCommand

- **GIVEN** a principal that may write `/`
- **WHEN** sandboxed bash runs `mkdir /.trash/d; echo exit=$?; echo after`
- **THEN** `mkdir` writes `mkdir: cannot create directory '/.trash/d':`, a space, and the VFS's refusal of a write into the trash, `exit=1` and `after` are printed, and the run succeeds

#### Scenario: TouchCreatesOnlyMissingFiles

- **GIVEN** an existing file `/p/a.txt` and no file at `/p/new.txt`
- **WHEN** sandboxed bash runs `touch /p/a.txt /p/new.txt`
- **THEN** `/p/new.txt` exists and is empty, `/p/a.txt` has no new version, and the command exits 0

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

### Requirement: ExecutionProviderRegistry

The system SHALL provide `resolve_execution_provider(name)` that maps a provider name string to an `ExecutionProvider` instance.
When a provider name is unknown, `resolve_execution_provider` SHALL raise with a clear actionable message (e.g. "Unknown provider 'X'").
When a provider requires an optional extra that is not installed, `resolve_execution_provider` SHALL raise with a clear "install ai-vfs[extra]" message naming that provider's extra, rather than an import-error traceback.
`MontyExecutionProvider` SHALL be registered behind the `monty` extra and the just-bash provider behind the `just-bash` extra; the `codemode` umbrella extra installs both.
The VFS layer SHALL import and operate with no execution provider installed; providers are resolved only on demand.
Each `vfs.execute` call SHALL run on the provider that its `provider_name` argument names; no `VFSConfig` setting selects, preloads, or restricts execution providers.

#### Scenario: UnknownProviderRejected

- **GIVEN** `resolve_execution_provider("nonexistent")` is called
- **WHEN** the factory looks up the name
- **THEN** an error is raised with a message identifying the unknown name, and no code runs

#### Scenario: MissingMontyExtraRaises

- **GIVEN** the `pydantic-monty` package is not installed
- **WHEN** `resolve_execution_provider("monty")` is called
- **THEN** an error is raised instructing the caller to run `pip install ai-vfs[monty]` (or equivalent); no `ImportError` traceback is exposed

#### Scenario: MissingJustBashExtraRaises

- **GIVEN** the `just-bash` package is not installed
- **WHEN** `resolve_execution_provider("just-bash")` is called
- **THEN** an error is raised instructing the caller to run `pip install ai-vfs[just-bash]` (or equivalent); no `ImportError` traceback is exposed

#### Scenario: VfsImportsWithoutAnyProvider

- **GIVEN** neither execution extra is installed
- **WHEN** the `vfs` package is imported and a non-execute VFS operation is performed
- **THEN** it succeeds; the absence of any execution provider does not break the VFS layer

#### Scenario: ProviderNamedPerCall

- **GIVEN** both execution extras are installed and `VFSConfig` is constructed with its defaults
- **WHEN** `vfs.execute` runs one call with `provider_name="monty"` and a second with `provider_name="just-bash"`
- **THEN** each call runs on the provider it names, and the execute audit event of each call names that provider
