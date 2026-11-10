# Design: Operation telemetry

## Context

- ai-vfs depends only on `opentelemetry-api`.
  The host application owns the SDK: the tracer and meter providers, exporters, sampling, views, and processors.
  A process has one global provider of each kind, so a library that configured its own would fight the host for it.
- Today each traced `VFS` method opens its span with `with self._op(operation, attrs):` somewhere inside its body (`src/vfs/vfs.py`).
  Code before that line (argument checks, and `execute`'s permission check) runs outside the span.
  `_op` records `vfs.operation.count` and `vfs.operation.duration` (milliseconds) only when the block exits normally.
- Raised calls already get error status: the Python SDK's `start_as_current_span` defaults to `record_exception=True` and `set_status_on_exception=True`.
  No span carries `error.type`.
- Child spans for store calls come from instance instrumentation (`instrument_calls` in `src/vfs/observability/tracing.py`).
  A store call gets a span only while a `vfs_span` that allows child spans is open (a context variable).
  This design keeps that mechanism unchanged.
- The store-call probe in the test suite records storage calls made outside any operation.
  It caught sandbox reads that were not `VFS` methods at all, so no method-level check replaces it.
- `ExecutionResult` (`src/vfs/protocols/execution.py`) has no exit-code field.
  The just-bash provider (`src/vfs/execution/just_bash_provider.py`) has `result.exit_code` from the shell and folds it into `error_message` text only when stderr is empty.
- No deployment reads ai-vfs metrics yet, so unit, attribute, and instrument changes break no dashboard.
- The research behind the `error.type` and exit-code decisions checked the OpenTelemetry semantic conventions 1.44.0 (recording errors, the `error` attribute registry, CLI spans, CI/CD spans, and the GenAI command-execution span refinement).

## Decisions

### Decision: TracedDecorator

**Chosen:** a decorator, `traced(operation, attrs, *, child_spans=True, classify_result=None)`, wraps each traced `VFS` coroutine method.
The wrapper is itself an `async def` (with `functools.wraps`), so `inspect.iscoroutinefunction` stays true for a decorated method.
It opens `vfs_span` before the method body runs, times the call with `time.monotonic()`, and records one duration measurement in a `finally` block, so every call that opened a span is measured, cancelled calls included.
It replaces `_op`.
`attrs` is a `SpanAttrs`: a function from the call's bound arguments (`inspect.signature(...).bind`, then `apply_defaults()`, so a caller that omits `execute`'s `cwd` still yields `"/"`) to the span attributes, and the names of the parameters it reads, so each method states its own attributes next to its definition.
The wrapper computes `attrs` before it opens the span and passes them as the span's starting attributes, because a sampler sees only the attributes a span starts with.
The attribute helpers never raise, and they record a path as the caller passed it, canonical or not; the method's own check then raises inside the span, so the method still decides which error the caller sees.
An operator who investigates a refused call sees the path that was refused.
Leaving the path out would protect nothing: a span already records the caller's path before any check passes, and the canonical check limits neither length nor characters.
`stat_many` gives no `vfs.path` when its paths have no common directory (an absolute path mixed with a relative one).
Decided with the user on 2026-11-05.
If an `attrs` function raises anyway, the span starts with no attributes and the call runs unchanged: telemetry never changes a call's outcome.
A call whose arguments do not match its method is a caller's bug that Python rejects with `TypeError`; like every spec clause, the attribute rule assumes a valid call, so that span carries only `error.type`.
Because that fallback is silent, each `attrs` value names the parameters it reads (`SpanAttrs(parameters=..., compute=...)`), and `traced` raises `TypeError` when it decorates a method that lacks one; a renamed parameter fails at import instead of dropping a method's attributes.
Decided with the user on 2026-11-04, after the simplify pass found that the coverage test checks span names but not attributes.
Shared helpers cover the common shapes: one path parameter (`read`, `write`, `stat`, ...), the common prefix (`stat_many`), two paths (`copy`, `move`: `vfs.path` is the destination, as in the audit log, and `vfs.source_path` the source), and the admin calls.
A method that learns attributes during the call (`write` sets `vfs.version_number`, `vfs.content_hash`, `vfs.blob_size_bytes` after publish) sets them on `trace.get_current_span()`.

**Rationale:** wrapping the whole method puts argument checks and permission checks inside the span by construction, which the "span covers the whole call" clause requires.
One wrapper is the only caller of `record_op`, so the span and the measurement always carry the same operation name and the same `error.type`.
Explicit `attrs` functions keep each method's attributes visible and testable.

**Alternatives considered:**

- Derive attributes from parameter names (`namespace_id` → `vfs.namespace`, and so on): less code, but renaming a parameter would silently change the telemetry, and `grant` (granter, not target) and `stat_many` (common prefix) need overrides anyway.
- Keep `with self._op(...)` blocks and move each one to the top of its method: no new abstraction, but nothing stops the next method from opening its span late, and the metric would still be recorded in about 20 places.
- A class decorator that wraps every public coroutine automatically: hides the attribute function, and makes exemptions implicit.

### Decision: ErrorClassification

**Chosen:** the decorator classifies the outcome once and applies it to the span and to the measurement.

- A raised exception, `asyncio.CancelledError` included: `error.type = type(exc).__qualname__`.
  The decorator catches `BaseException` for classification, because the SDK's own handler catches only `Exception` and would leave a cancelled call unclassified.
  The decorator records the exception event, sets error status with no description, sets the attribute, and re-raises.
  It opens the span with `set_status_on_exception=False`, so the SDK does not also write the status description `"{ExcType}: {message}"`.
  That description duplicates `error.type`, which the recording-errors convention does not recommend, and a `PermissionDeniedError` message names the principal and the namespace.
- A returned value: if the method passed `classify_result`, the decorator calls it with the return value.
  `execute` passes a function that returns the result's `error_type` when `success` is false, plus `process.exit.code` when `exit_code` is not `None`.
  For a failure, the decorator sets error status with no description.
- Anything else: no `error.type`.

**Rationale:** the OpenTelemetry conventions say a span and its measurement for one operation SHOULD carry the same `error.type`, and SHOULD NOT carry it on success.
`__qualname__` is what the Python contrib instrumentations use for "canonical class name" (for example `opentelemetry-instrumentation-requests`).
The status description stays empty because the only text available for a failed run is `error_message`, which for `nonzero_exit` is the script's stderr: agent-controlled and unbounded.
The audit event and the returned result already carry it.

**Alternatives considered:**

- One snake_case vocabulary (map exceptions to codes): loses the difference between "the call was refused" (`PermissionDeniedError` on `vfs.execute`) and "the run hit a refusal" (`permission_denied`), and needs a mapping for every future exception.
- Exempt `nonzero_exit` from error status (the HTTP server 4xx pattern): the recording-errors convention counts an operation as failed when it "returns an error in another way, for example, via an error code", and the CLI span conventions likewise treat a non-zero exit code as an error (`vfs.execute` borrows their `process.exit.code` attribute, but is not a CLI span); ai-vfs cannot tell a `grep` with no match from a script that aborted, and an unmarked failure cannot be recovered downstream.
- A library setting to exempt `nonzero_exit`: configuration nobody asked for; host tooling already filters by value.
- `error.type` set to the exit code string (`"1"`): up to 256 values for one condition.

### Decision: MetricConformance

**Chosen:** one histogram, `vfs.operation.duration`, unit `"s"`, recorded for every traced call.
Attributes: `vfs.operation.name`, `vfs.namespace` when the span carries it, and `error.type` on failures.
`vfs.operation.count` is removed.
`vfs.blob.size` (unit `"By"`) is unchanged.
`process.exit.code` goes on the span only, not on the measurement.
The histogram is created with the bucket-boundary advisory the HTTP semantic conventions use for second-based durations: `[0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10]` (`explicit_bucket_boundaries_advisory`).

**Rationale:** the histogram's count gives throughput, and its `error.type` split gives the error rate, so a counter adds nothing.
Seconds is the semantic-convention unit for durations.
The SDK's default buckets (`0, 5, 10, 25, ... 10000`) were chosen for milliseconds; in seconds they put almost every ai-vfs call in the first bucket, so latency percentiles would be useless unless every host wrote its own view.
`<namespace>.operation.name` follows `db.operation.name`.
An exit code on the measurement would multiply the `nonzero_exit` series by every exit status, and a trace answers the per-run question.

**Alternatives considered:**

- Keep `vfs.operation.count` for one release with unit `"{operation}"`: no reader exists, so a deprecation period protects no one.

### Decision: ExitCodeField

**Chosen:** `ExecutionResult.exit_code: int | None = None`.
The just-bash provider sets it from the shell's exit status on both the success return (`0`) and the `nonzero_exit` return.
It stays `None` when a VFS error ends the run (the provider raises `fs_ops.diagnostics.failure`, and `vfs.execute` translates the exception), on a timeout, and for every Monty result.

A result that `vfs.execute` rewrites after the script exited (a refused listing turns a bash run into `budget_exceeded`) keeps its `exit_code`, because the script did exit.
The field is provider-supplied, so `vfs.execute` does not check it against the run.
`ExecutionResult` itself refuses a result whose fields contradict each other (`ContradictoryResultRefused`): a success with an `error_type`, a failure without one, or `nonzero_exit` without a non-zero `exit_code`.
A provider that builds one raises inside its `execute`, and `vfs.execute` reports the run as `internal_error`.
The `_OTHER` fallback for a failed result with no `error_type` is gone, because no such result can exist.
Decided with the user on 2026-11-04.
The alternative, checks in `vfs.execute` only, would leave a provider's own tests and any caller that builds results free to construct the contradiction.

**Rationale:** the span needs the exit status to carry the `process.exit.code` attribute that the CLI span conventions define, so an operator can split `nonzero_exit` runs by status.
A public field is the simplest way to carry it from the provider to `vfs.execute`, and callers can read it too.
`None` for a provider without exit statuses keeps the field substitutable across providers, in the same way `stderr` is empty for a provider without a standard-error stream.

**Alternatives considered:**

- An internal `RunDiagnostics` field visible only to telemetry: hides from callers a value they need to judge a run.
- Set Monty's `exit_code` to `0` or `1` from `success`: invents an exit status Python code does not have.

### Decision: SpanCoverageTest

**Chosen:** one test module lists every public callable attribute of `VFS` at runtime (names without a leading underscore, `callable(getattr(VFS, name))`), whatever its shape: coroutine function, async generator, or plain method.
Each name must appear in exactly one of two tables: an exemption list that equals the spec's (`initialize`, `close`, `iter_list`, `iter_children`, `iter_search`, `iter_versions`), or a table of call recipes, one per traced method, each a coroutine that makes a valid call on a prepared VFS.
The test fails when a name is in neither table, and for each recipe it asserts that the call created one span with the method's span name.
A recipe for a method with an argument check or a permission check also carries a refused call, and the test asserts that it creates one span with error status and `error.type`.
The methods that have no such check (`run_gc`, `repair_blob_registry`, `resolve_name`, `create_principal`, `create_namespace`) are listed in the test, so a recipe without a refused call is a recorded choice.

**Rationale:** the test checks behavior (a span exists), not the decorator's presence, so it survives a later change of mechanism.
A new public method fails the test until someone writes its recipe, which is the moment to decide whether it is traced or exempt.

Listing only coroutine functions (`inspect.iscoroutinefunction`) would miss a future public async generator or a plain method that returns an awaitable, and would pass vacuously if the wrapper were a plain function.

**Alternatives considered:**

- A static check that parses `vfs.py` and looks for the decorator: depends on the file's layout and checks the mechanism, not the contract.
- Assert a marker attribute set by the decorator: cheaper, but passes for a decorated method whose span is broken.

### Decision: TelemetryGuide

**Chosen:** one user-guide page, `user_guide/telemetry.qmd`. great-docs reads user-guide pages from a `user_guide/` directory relative to `great-docs.yml`, which sits at the repository root.
The page covers:

1. ai-vfs uses only the OpenTelemetry API; install and configure the SDK in the host, for example with `opentelemetry-instrument` and the standard `OTEL_*` variables (`OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_TRACES_EXPORTER`, `OTEL_METRICS_EXPORTER`).
   `AIFS_OTEL_ENABLED=false` turns ai-vfs telemetry off without touching the host's.
2. The span names, the attributes, and the child-span rule.
3. The metrics and their attributes.
4. The full list of `error.type` values, in two tables: the exception class names for calls that raise (`PathRefusedError` included), and the `ExecutionResult.error_type` codes for failed runs (`path_refused` included), with what each means.
5. "Non-zero exits count as errors": why, and how to exclude `nonzero_exit` from an alert.
   First an error-rate query clause (`error.type != "nonzero_exit"`), then a collector transform processor example.
   The SDK cannot do this: metric views filter attributes by key, not value, and a span processor cannot change a finished span's status.
6. Known limitation: bash redirection to a file that does not exist yet (`echo x >> new.txt`, and file-descriptor redirections) records one failed `vfs.read` with `error.type="NotFoundError"`. just-bash implements redirection itself: it reads the target and treats a missing file as empty, so the read reaches the VFS as an ordinary read that misses.
   Every other sandbox probe goes through `lookup` (protocol-surface-cleanup), so a `NotFoundError` on `vfs.read` or `vfs.stat` otherwise means a miss the agent asked for.

**Rationale:** the semantic conventions ask an instrumentation to document the errors it reports.
The README says ai-vfs emits OpenTelemetry traces but not how to receive them.

**Alternatives considered:**

- A README section: the README is the landing page on PyPI and GitHub; the value tables would crowd it.

### Decision: RemovedBaselineScenarios

**Chosen:** the MODIFIED blocks drop two baseline scenarios, each marked with a `modified-removes` comment.

- `CallsOutsideOperationsUntraced` (creating a namespace and a principal creates no span) contradicts the new rule, under which both calls are traced.
  `LifecycleCallsUntraced` (initialize and close create no span) keeps evidence for the clause it sampled: a store call outside any span creates no span.
- `OperationCountMetric` asserts the `vfs.operation.count` instrument, which this change removes.
  `OperationDurationCountsCalls` asserts the same counts through the histogram.

**Rationale:** the observability-coverage change put admin spans out of scope without a reason against them; this change reverses that deferral, not a decision.

### Decision: TestsChangedWithTheirBehavior

**Chosen:** tests that pin behavior this change removes are rewritten or deleted in the task that changes the behavior, and each one is named in `tasks.md`.

- `tests/unit/test_observability.py::test_failure_records_no_metric` asserts that a failed call records no metric.
  `OTelMetrics` now requires the opposite, so the test is replaced by `test_failed_call_measured`, which keeps its parametrized operation cases.
  Each case fails through a store whose every call raises, so no case names a store method.
- `test_calls_outside_an_operation_start_no_trace` asserts that `create_namespace` and `create_principal` create no span; `test_lifecycle_calls_untraced` replaces it, and also covers `close`, so it replaces `test_close_creates_no_span` too.
- `test_execute_cwd_check_inside_execute_trace` asserts a `vfs.require_permission` span beneath `vfs.execute`, which `PermissionChecksInsideTheCall` removes; `test_execute_checks_inside_its_own_span` asserts the opposite.
- The listing helper of `test_execute_listing_span_is_descendant` and `test_execute_long_listing_spans` exempts the run's own store calls; with the permission checks inside `execute`, those are the checks on `cwd` as well as the audit event.
  Approved by the user on 2026-11-04.
- `test_metric_recorded_before_the_cursor_is_encoded`, its guard `test_every_paged_operation_is_covered`, and their table of paged calls are deleted: a paged call that raises while it encodes its cursor is measured like any failed call, so the test no longer depends on where the cursor is encoded, and `test_failed_call_measured` covers the outcome.
  Approved by the user on 2026-11-04.
- `test_no_span_when_disabled` is deleted with the `otel_enabled` parameter of `vfs_span` and `record_op`: the decorator checks the setting before it calls either, so it is the one place the switch is read.
  `test_no_metric_when_disabled` and `test_execute_creates_no_span_when_otel_disabled` cover the disabled path end to end.
  Approved by the user on 2026-11-04.
- The span-coverage and metric-conformance task groups land in one commit: once the decorator measures every call, `test_failure_records_no_metric` fails until its replacement can assert `error.type` on the measurement.
  Approved by the user on 2026-11-04.
- The tests that count calls by patching `op_counter.add` (at lines 47, 696, 709, 724, 846, 859, and 970 when this design was written) count `op_histogram.record` calls instead, because the counter is removed.
- The `record_op` unit tests (lines 47-56 and 103) take seconds and the `error.type` argument.
- `test_exported_dataclasses_refuse_positional_fields` fills a required `bool` field with `True`, not `None`, because `ExecutionResult` refuses `success=None` (`ContradictoryResultRefused`).
  Its assertions are unchanged.
  Approved by the user on 2026-11-04.
- The three demo tests of the execution-result formatter that build `nonzero_exit` results give them `exit_code=1`, because `ExecutionResult` refuses `nonzero_exit` without a non-zero `exit_code`.
  The formatter does not read `exit_code`, and the assertions are unchanged.
  Approved by the user on 2026-11-04.
- The good-tests audit strengthened tests that could pass while their scenario failed.
  `PermissionRefusalTraced` gives the provider an act with a return value, so a refused run that executed would be seen.
  `ExecuteChecksInsideItsOwnSpan` counts exactly two permission-check store calls under `vfs.execute`.
  `RefusedCallsTraced` names the error class each recipe's refusal raises.
  Approved by the user on 2026-11-05.
- The duration-metric tests read measurements from an in-memory metric reader, not from a patched `op_histogram.record`, and run over the span-coverage recipes, so every traced method has a measurement test.
  The two `record_op` unit tests that only checked the patched histogram are deleted.
  Approved by the user on 2026-11-05.
- The tests of each path refusal other than a write into the trash assert `PathRefusedError`, not `ValueError`, so a refusal that raises a plain `ValueError` fails them (`PathRefusedErrorClass`).
  The refusals are a `cwd` in the trash, a grant in the trash, a search scope that names a file, a file argument with a trailing `/`, a move that mixes a file with a directory, a move into its own source, and a directory-form move out of the trash.
  Approved by the user on 2026-11-05.
- `ProviderWithoutExitStatus` adds a Monty run whose code does not parse, and expects `provider_error` with no exit code.
  The run returned `internal_error`, because the provider parsed the code before its error handling began; the provider now parses inside it, as `MontyExecutionProvider` requires for a syntax error.
  Approved by the user on 2026-11-05.
- `EveryPublicMethodTraced` and `RefusedCallsTraced` assert that no operation span runs under the call's span, so every method is held to the rule that its own permission checks create no other operation span.
  The error-translation test asserts that every translated failure, `internal_error` included, has no exit code.
  Approved by the user on 2026-11-05.
- `MalformedPathIsNotRefusal` runs a non-canonical path through a write, a move, and a search scope as well as a read.
  Approved by the user on 2026-11-05.

**Rationale:** the project's rule is that a failing test is not changed to make it pass.
These tests fail because the specified behavior changed, not because the code is wrong, so the change is recorded here with the requirement that caused it.

### Decision: PermissionChecksInsideTheCall

**Chosen:** `execute` checks both grants on `cwd` itself, through the private permission check that every other operation uses: `execute`, then, after the provider resolves, `read`.
It then binds its session to `cwd` through a package-private `Session` constructor that makes no check, and does not call `Session.cd`.
Both checks run inside the `vfs.execute` span, so their store calls are its child spans, and a run creates no `vfs.require_permission` span of its own.

**Rationale:** a span counts one call that a caller made.
`Session.cd` is a client of the public `VFS` surface, so it checks through the traced `require_permission`, and a run that binds its session with `cd` reports its own setup step as a second operation.
That inflates `require_permission` series by one call per run, and a run refused for lack of read on `cwd` counts as two failed operations.
`execute` was the only operation that called a public `VFS` method for its own work; every other operation's checks appear as store child spans.
The read check stays after provider resolution, so the order of caller-side errors does not change (execution `VfsExecutePermission`).
The two checks call the same function on the same path as `cd` did: a canonical `cwd` resolves to itself, and both forms add the trailing `/`.

**Alternatives considered:**

- Keep `cd` and document the extra measurement in the guide: keeps one code path for the read check, but every deployment then reads `require_permission` counts that mix caller checks with run setup.
- Call the public `require_permission(operation="execute")`, which checks both grants: one call, but it is traced, so it creates the same nested span.
- A public `cwd` parameter on `Session`: gives every caller a session in a directory it may not read.
  Each session call checks its own permissions, so this is no hole, but it is a public contract that no story asks for.

The binding without a check holds only while the `read` check on `cwd` gates entry and does not confine what a run may touch (execution `VfsExecutePermission`: sandbox access is not confined to `cwd`).

### Decision: RefusalIsAVfsError

**Chosen:** `PathRefusedError` subclasses both `VFSError` and `ValueError`, and the `vfs` package exports it.
`VfsExecuteErrorTranslation` gives it the row `"path_refused"`, with a fixed `error_message` like every other row.

**Rationale:** under `error.type`, the class name is a value operators see on spans and measurements, so it needs a stable public name.
As a `VFSError`, it falls under the rule that every VFS error class has its own `error_type`: an uncaught refusal in a Monty run reports `path_refused`, not the generic `provider_error`.
Callers that catch a refusal as `ValueError` keep working.
A Monty script still sees a `ValueError`, because Monty turns a custom exception into its nearest built-in type.
The just-bash adapter converts a refusal before its handler that ends the run on a VFS error, so a refusal still fails only its command.
The fixed message keeps every row free of the exception's own text, so no future refusal message can leak stored state through `vfs.execute`; a script that catches the refusal still reads its reason.

**Alternatives considered:**

- Export it as a `ValueError` only: a stable name, but a Monty refusal keeps reporting `provider_error`.
- Leave it unexported: the guide would list an `error.type` value that callers cannot import.

## Spec Changes

- `OTelSpansOnAllOperations`: add the sentence that a call's own permission checks create no other operation span, and scenarios `ExecuteChecksInsideItsOwnSpan` and `ReadRefusalOnCwdCountedOnce`.
  Source: `PermissionChecksInsideTheCall`, decided with the user on 2026-11-03.
- `OTelSpansOnAllOperations`: add scenario `RefusedCallsTraced`.
  Source: the refused-call variant of the coverage test, decided with the user on 2026-11-03.
- `VfsExecuteErrorTranslation` (execution): add the `PathRefusedError` row and scenario `RefusalTranslated`, whose `error_message` is fixed and names no path.
  Source: `RefusalIsAVfsError`, decided with the user on 2026-11-03.
- `PathRefusedErrorClass` (file-operations): new requirement.
  Source: `RefusalIsAVfsError`, decided with the user on 2026-11-03.
- `ExecutionProtocol` (execution): revise scenario `RefusedListingKeepsExitCode` from just-bash running `du` to a bash provider whose script catches the refused listing.
  The just-bash adapter ends the run on the FS-port's refusal before `du` can catch it, so a just-bash run never reaches the rewrite; the run ends on a VFS error and has no exit code (`RunEndedByVfsErrorHasNoExitCode`).
  The rewrite that keeps `exit_code` is reachable from any other provider whose language is bash.
  Source: agent choice, approved by the user on 2026-11-03.
- `ExecutionProtocol` (execution): add the clause that `ExecutionResult` refuses contradictory fields and that `vfs.execute` reports a provider that builds one as `internal_error`, with scenarios `ContradictoryResultRefused` and `ContradictoryProviderResultFailsRun`.
  Source: `ExitCodeField`, decided with the user on 2026-11-04.
- `VfsExecuteErrorTranslation` (execution): the timeout sentence adds "unless a VFS error ended the run's VFS work before the timeout; the result then reports that error's `error_type`".
  The sentence as copied from the baseline contradicted scenario `FailureBeforeTheTimeoutIsReported`, which the code follows.
  Source: the unified-paging design, which reports a failure recorded before the timeout; agent choice of wording, approved by the user on 2026-11-05.

Two scenario gaps that verification found get no scenario, decided with the user on 2026-11-05.
`PathRefusedErrorClass` names each kind of refusal in its requirement text, and a test asserts the class for each kind.
`OTelMetrics` states when a measurement carries `vfs.namespace`, and the span-coverage tests check measurements with and without it.
A scenario for each would repeat the requirement text.

## Baseline Errors

- `MoveFile` (file-operations) says: "On any store, a move whose paths change while it runs MAY raise `ConflictError` instead of completing; `DestinationExistsError` always means that a live file holds a destination path."
  The sqlite-transaction-isolation change landed that sentence, but the user approved "a move whose paths change on every attempt MAY raise `ConflictError`" on 2026-10-23.
  The landed text lets a move give up after a single change on any store, while the code retries a lost race on every store, and on a transactional store raises `ConflictError` only when every attempt loses.
  Sync replaces it with two sentences, decided with the user on 2026-11-05:

  - "A move whose paths change on each of its attempts MAY raise `ConflictError` instead of completing; on a store that is not transactional, one change after the move has renamed a file is enough."
  - "`DestinationExistsError` always means that a live file holds a destination path."

  The code needs no change.
  On PostgreSQL and MongoDB, `test_deleted_file_arriving_just_before_the_rename_is_displaced` shows a move that loses one race and completes, and `test_move_whose_destination_keeps_changing_raises_conflict_on_mongo` shows `ConflictError` once every attempt has lost.

## Architecture

```text
caller ──► VFS.<method>(...)            @traced(operation, attrs, classify_result?)
              │
              ├─ bind + apply_defaults ─► attrs(bound) ─► vfs_span("vfs.<op>", attrs, child_spans)
              │                                                │  (sets the child-span context variable)
              │                                                ▼
              │                      method body: argument checks, permission check,
              │                      store calls ──► instrumented store ──► metadata.* / blob.* /
              │                                                            search.* child spans
              │
              ├─ raised exc   ─► error status + error.type = qualname ─► re-raise
              ├─ returned     ─► classify_result(result)? ─► error status + error.type
              │                                             (+ process.exit.code for execute)
              ▼
         record_op(op, seconds, {vfs.operation.name, vfs.namespace?, error.type?})
```

## Risks

- **The execution delta copies `ExecutionProtocol` from protocol-surface-cleanup's current text**: that change may still edit the requirement.
  Mitigation: a gate before any implementation task, after protocol-surface-cleanup and spec-outcomes-not-call-paths have both synced: copy `ExecutionProtocol`, `OTelSpansOnAllOperations`, and `OTelMetrics` again from the baseline, re-apply this change's edits, and run `check_modified_completeness.py`. spec-outcomes-not-call-paths rewords inherited scenarios that name internal calls (`ChildSpans`, `ChildSpansSameOnEveryBackend`, `ExecuteLongListingSpans`, and `ExecutionProtocol`'s timeout parenthetical); this change keeps that wording untouched until then, so the text has one source.
- **Argument errors now create spans**: a caller that loops on invalid input produces many error spans.
  Mitigation: this is the intended visibility; the host's sampler controls volume.
- **Rewriting about 20 methods in `vfs.py`**: a merge conflict with any concurrent edit there.
  Mitigation: the change starts after protocol-surface-cleanup syncs, and the span-coverage and metric-conformance task groups land as one commit.
- **The decorator changes call stacks in tracebacks**: one extra frame per traced call.
  Mitigation: `functools.wraps` keeps names and signatures; no behavior depends on frame depth.

## Follow-ups

- Per-command child spans following the CLI span conventions (the GenAI conventions allow them for shell tools): no story asks for them.
- `2026-10-05-search-work-accounting`, when it starts, records `error.type` instead of an outcome attribute and uses this change's units.
