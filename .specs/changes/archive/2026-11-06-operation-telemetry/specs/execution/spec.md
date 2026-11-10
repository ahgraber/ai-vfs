# Delta for Execution

## MODIFIED Requirements

### Requirement: ExecutionProtocol

> Previously: `ExecutionResult` had no `exit_code` field; a non-zero exit status reached the caller only as text in `error_message`, and only when the script wrote nothing to stderr.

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

Serves: operator-reads-standard-telemetry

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

### Requirement: VfsExecuteErrorTranslation

> Previously: a path refusal was not a VFS error and had no row, so a Monty script that did not catch one ended with the provider's `error_type="provider_error"`.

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

Serves: operator-reads-standard-telemetry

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
