# Tasks: Operation telemetry

Prerequisites:

- `2026-10-03-protocol-surface-cleanup` is synced, which adds `lookup` and takes sandbox probes off `vfs.stat`.
- `2026-10-11-spec-outcomes-not-call-paths` is synced, which rewords inherited scenarios this change copies.

Group order follows build dependency: the spec gate, then execution (the `exit_code` field the `vfs.execute` span reads), then span coverage (the decorator), then metric conformance (which the decorator records), then documentation, then verification.
Span coverage lands before metric conformance so the metric group can be held back without touching the spans (proposal Approach).
Each test task names the test as `file::name` and the requirement or scenario it evidences.
Write each test before the implementation task it covers; a test marked "passes on arrival" pins behavior that already exists.

## 1. Spec gate

- [x] 1.1 Copy `ExecutionProtocol` (execution), `OTelSpansOnAllOperations`, and `OTelMetrics` (observability) again from the synced baseline.
  Re-apply this change's edits: the `exit_code` field, sentence, and scenarios; the span rule; the attribute, failure, and cancellation clauses; the scenarios; and the `modified-removes` markers (design Risks).
  Result (2026-11-03): the baseline text replaced four inherited scenarios (`ChildSpans`, `ChildSpansSameOnEveryBackend`, `ExecuteListingSpan`, `ExecuteLongListingSpans`), the keyword-only `execute` signature, the timeout parenthetical, and two reworded `ExecutionProtocol` sentences, and added `ProviderReceivesArgumentsByName`.
  `OTelMetrics` had not drifted.
  A diff against the baseline now shows only this change's edits.
- [x] 1.2 Run `uv run --quiet ~/.claude/skills/sdd-sync/scripts/check_modified_completeness.py` on a copy of `.specs` holding only this change, and `check_spec_format.py` on the delta specs.
  Record both results here.
  Result (2026-11-03): `check_modified_completeness.py` PASS (1 change checked; the two `modified-removes` scenarios are allowed).
  `check_spec_format.py` PASS on both deltas (observability: 2 requirements, 35 scenarios; execution: 1 requirement, 13 scenarios).

## 2. Execution: exit code and refusal error

- [x] 2.1 Test: `tests/unit/test_execution_protocol.py::TestExecutionResult::test_success_fields` (extended): `ExecutionResult(success=True, output=42)` has `exit_code is None`.
  Evidences `ExecutionProtocol` / `ExecutionResultFields`.
- [x] 2.2 Add `exit_code: int | None = None` as the last field of `ExecutionResult` in `src/vfs/protocols/execution.py`.
  The docstring says the field is provider-supplied, and is `None` when the run ended other than by the script exiting, or when the provider has no exit status (design `ExitCodeField`).
- [x] 2.3 Test: `tests/unit/test_just_bash_provider.py::test_exited_script_reports_its_exit_code_zero_included` covers two runs.
  A `grep needle /p/a.txt` with no match gives `success=False`, `error_type="nonzero_exit"`, `exit_code=1`; an `echo ok` gives `success=True`, `exit_code=0`.
  Evidences `ExecutionProtocol` / `ShellRunReportsExitCode` (write-sites: the success return and the `nonzero_exit` return).
- [x] 2.4 Set `exit_code=result.exit_code` on both `ExecutionResult` returns in `src/vfs/execution/just_bash_provider.py` (the zero-exit return and the `nonzero_exit` return).
- [x] 2.5 Test: `tests/unit/test_execute.py::test_budget_error_run_has_no_exit_code`: a bash run that exceeds `max_operations` returns `error_type="budget_exceeded"` and `exit_code=None`.
  Evidences `RunEndedByVfsErrorHasNoExitCode` (write-site: the translated-exception path in `vfs.execute`).
- [x] 2.6 Test: `tests/unit/test_execute.py::test_refused_listing_keeps_exit_code`: a fake bash provider whose script lists a directory with more children than `max_result_items`, catches the refusal, and exits 0 returns `success=False`, `error_type="budget_exceeded"`, `exit_code=0`.
  Evidences `RefusedListingKeepsExitCode` (write-site: `_apply_run_diagnostics`, which rewrites the result with `replace` and must keep the field).
- [x] 2.7 Test: `tests/unit/test_execute.py::test_timeout_has_no_exit_code` (the sleeping fake provider pattern): a timed-out run has `exit_code=None`.
  Evidences the `exit_code` sentence (write-site: the timeout path in `vfs.execute`).
- [x] 2.8 Test: `tests/unit/test_monty_provider.py::test_python_run_has_no_exit_code_whether_it_completes_or_raises`: a completed run and a run raising an uncaught exception both have `exit_code=None`.
  Evidences `ProviderWithoutExitStatus`.
- [x] 2.9 Tests in `tests/unit/test_trash.py`:
  - `test_refusal_is_vfs_error_and_value_error` (`RefusalIsVfsErrorAndValueError`; imports `PathRefusedError` from `vfs`);
  - `test_malformed_path_is_not_refusal` (`MalformedPathIsNotRefusal`).
- [x] 2.10 Make `PathRefusedError` in `src/vfs/errors.py` subclass `VFSError` and `ValueError`, export it from `src/vfs/__init__.py`, and rewrite its docstring for the new hierarchy (design `RefusalIsAVfsError`).
- [x] 2.11 Test: `tests/unit/test_execute.py::test_refusal_translated`: a Monty script that writes into the trash and does not catch the error returns `error_type="path_refused"` and a fixed message that names no path.
  Evidences `RefusalTranslated`.
- [x] 2.12 Test: `tests/unit/test_monty_provider.py::test_script_catches_refusal_as_value_error`: a Monty script that catches the refusal as `ValueError` and continues returns `success=True`.
  Evidences `PathRefusedErrorClass` inside a run (write-site: the Monty error capture, which now records refusals as VFS errors).
- [x] 2.13 Add the `PathRefusedError` row (`"path_refused"`, fixed message) to the translation table in `vfs.execute`, and its row to the translation tests.
- [x] 2.14 Run the just-bash refusal tests, which pass on arrival: `tests/unit/test_just_bash_builtins.py::test_creating_in_the_trash_fails_only_its_command`, `tests/unit/test_just_bash_builtins.py::test_store_value_error_ends_the_run`, and `tests/unit/test_just_bash_provider.py::test_mv_failure_is_a_nonzero_exit_with_message`.
  They confirm that a refusal still fails only its command, and that a store's plain `ValueError` still ends the run.
- [x] 2.15 Make the Monty error capture keep every VFS error and check the most recent against the run's terminating exception, so a refusal the script caught does not hide the error that ended the run.
  Test: `tests/unit/test_monty_provider.py::test_caught_refusal_does_not_hide_the_error_that_ends_the_run`, through the mounted file system and through a shell verb: a caught trash write and then an uncaught missing-file read returns `error_type="not_found"`.
  Evidences the baseline rule that `error_type` names the error that ended the run (write-site: both Monty error sinks).

## 3. Observability: span coverage

- [x] 3.1 Add `traced(operation, attrs, *, child_spans=True, classify_result=None)` to `src/vfs/observability/tracing.py` (design `TracedDecorator`, `ErrorClassification`).
  - The wrapper is an `async def` with `functools.wraps`.
  - It binds the arguments with `apply_defaults()`, computes `attrs`, and opens `vfs_span` with them as starting attributes and `set_status_on_exception=False`; an `attrs` failure gives no attributes and does not change the call.
  - It classifies a `BaseException` by `__qualname__`, records the exception event, sets error status with no description, and re-raises.
  - It applies `classify_result` to a returned value.
  - It records the duration in `finally`.
- [x] 3.2 Add attribute helpers next to `_op_attrs` in `src/vfs/vfs.py`: one path, common prefix (`stat_many`), two paths (`vfs.path` = destination, `vfs.source_path` = source), and admin calls.
  Each helper records a path as the caller passed it, canonical or not, and never raises, so the method's own check raises inside the span (design `TracedDecorator`).
- [x] 3.3 Tests in `tests/unit/test_span_coverage.py`: `test_every_public_method_has_a_recipe`, `test_methods_without_a_refused_call_are_recorded`, `test_every_public_method_traced`, and `test_refused_calls_traced`.
  - It lists every public callable of `VFS`, and fails for a name that is in neither the exemption table nor the recipe table.
  - It asserts that the exemption table equals the spec's list: `initialize`, `close`, and the four `iter_*` wrappers.
  - It runs each recipe and asserts that it creates one span named `vfs.<method>`, or `vfs.gc` for `run_gc`.
  - Each recipe for a method with an argument or permission check also makes a refused call, and the test asserts one span with error status and `error.type` for it.
  - It asserts that the methods without a refused call are exactly `run_gc`, `repair_blob_registry`, `resolve_name`, `create_principal`, and `create_namespace`.
  - Evidences `EveryPublicMethodTraced` and `RefusedCallsTraced` (design `SpanCoverageTest`).
- [x] 3.4 Move each traced file operation from `with self._op(...)` to `@traced(...)`: `require_permission`, `stat`, `stat_many`, `lookup`, `list`, `list_children`, `write`, `read`, `delete`, `copy`, `move`, `versions`, `rollback`, `search`, and `execute`.
  `write` sets its publish-time attributes on `trace.get_current_span()`.
  Delete `_op` once no method uses it.
- [x] 3.5 Move `run_gc` and `reindex` to `@traced(..., child_spans=False)`, and add `@traced("repair_blob_registry", ..., child_spans=False)`.
- [x] 3.6 Add `@traced` to `grant`, `bootstrap_admin`, `create_namespace`, `create_principal`, `resolve_name`, `index_profile_migrate`, and `index_profile_retire`, with the admin attribute helper.
- [x] 3.7 Give `execute` a `classify_result` that returns the result's `error_type` and error status when `success` is false, and `process.exit.code` when `exit_code` is not `None`.
- [x] 3.8 Test: `tests/unit/test_observability.py::test_execute_checks_inside_its_own_span`: a run whose code makes no file call has no `vfs.require_permission` span beneath `vfs.execute`, and the store calls of both permission checks are children of `vfs.execute`.
  Evidences `ExecuteChecksInsideItsOwnSpan`.
- [x] 3.9 In `execute`, check `read` on `cwd` through the private permission check after the provider resolves, and bind the session to `cwd` through a package-private `Session` constructor instead of `cd` (design `PermissionChecksInsideTheCall`).
  `tests/unit/test_execute.py::test_cwd_read_denial_raises_before_the_provider_runs` and `tests/unit/test_permission_check.py::test_execute_check_requires_read_on_cwd` must pass unchanged.
- [x] 3.10 Tests in `tests/unit/test_observability.py` for the admin spans:
  - `test_grant_span_correlates_with_audit` (`GrantSpanCorrelatesWithAudit`);
  - `test_bootstrap_admin_span` (`BootstrapAdminSpanNamesTarget`);
  - `test_create_namespace_span` (`CreateNamespaceSpan`);
  - `test_create_principal_span_names_nothing` (`CreatePrincipalSpanNamesNothing`);
  - `test_repair_blob_registry_span` (`RepairBlobRegistrySpan`).
- [x] 3.11 Test: `tests/unit/test_observability.py::test_lifecycle_calls_untraced` (passes on arrival; replaces `CallsOutsideOperationsUntraced` and `test_close_creates_no_span`).
  `initialize` and `close` create no span.
  Evidences `LifecycleCallsUntraced`.
- [x] 3.12 Test for copy and move attributes: `test_copy_and_move_spans`, parametrized over both, asserts `vfs.path` is the destination and `vfs.source_path` is the source.
  Evidences `CopySpan` and `MoveSpan`.
- [x] 3.13 Tests for failed calls, one per write-site of `error.type`:
  - `test_argument_error_traced` (raised before storage; `ArgumentErrorTraced`);
  - `test_permission_refusal_traced` (`execute` refused inside the span; `PermissionRefusalTraced`);
  - `test_admin_refusal_traced` (`AdminRefusalTraced`);
  - `test_cancelled_call_traced` (`BaseException` path; `CancelledCallTraced`, span part);
  - `test_noncanonical_stat_many_path_traced`: `stat_many` with a relative path among absolute ones raises the method's `ValueError` inside a `vfs.stat_many` span with `error.type="ValueError"` and no `vfs.path`, because the paths have no common directory.
- [x] 3.14 Tests for `execute` runs (the `classify_result` write-site):
  - `test_failed_run_traced` (timeout; `FailedRunTraced`);
  - `test_nonzero_exit_run_traced` (`process.exit.code=1`, and no descendant operation span has error status; `NonzeroExitRunTraced`);
  - `test_refused_inside_run_traced` (Monty; `RefusedInsideRunTraced`);
  - `test_successful_run_has_no_error_type` (`SuccessfulRunHasNoErrorType`).
- [x] 3.15 Test: `tests/unit/test_observability.py::test_successful_span_has_no_error_type`: a successful write's span has no `error.type`.
  Evidences `WriteSpanAttributes` (the "does not fail" arm).
- [x] 3.16 Run `uv run pytest tests/unit/test_observability.py tests/unit/test_span_coverage.py tests/unit/test_execute.py`, and the store-call probe test (`record_store_calls_outside_operations`), to confirm that no storage call happens outside an operation.

## 4. Observability: metric conformance

- [x] 4.1 Rewrite the `record_op` unit tests (`tests/unit/test_observability.py` lines 47-56 and 103 when this was written) to pass seconds and `error_type`, and to assert one `op_histogram.record` call with `vfs.operation.name`, plus `error.type` only on failure (design `TestsChangedWithTheirBehavior`).
- [x] 4.2 In `src/vfs/observability/tracing.py`: create `vfs.operation.duration` with unit `"s"` and `explicit_bucket_boundaries_advisory=[0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10]`; delete `op_counter`; and change `record_op` to record seconds with `vfs.operation.name`, `vfs.namespace` when present, and `error.type` when given (design `MetricConformance`).
- [x] 4.3 Make the decorator pass its classified `error.type` to `record_op` on every outcome (lands in one commit with the span-coverage group; design `TestsChangedWithTheirBehavior`).
- [x] 4.4 Change the tests that count calls through `op_counter.add` (lines 696, 709, 724, 846, 859, and 970 when this was written) to count `op_histogram.record` calls (design `TestsChangedWithTheirBehavior`).
- [x] 4.5 Replace `test_failure_records_no_metric` with `test_failed_call_measured`, keeping its parametrized operation cases: each failed call records one measurement with `error.type` (design `TestsChangedWithTheirBehavior`).
  Today each case makes its operation fail by patching one store method the operation calls (`_OPERATION_CASES`), so the case breaks when the operation stops calling that method; make each call fail without naming a store method, for example through a refused argument or a store whose every method fails (assigned here by the user on 2026-10-14, from spec-outcomes-not-call-paths).
  Evidences `OTelMetrics` (failed-call arm).
- [x] 4.6 Tests, collected with an in-memory metric reader:
  - `test_operation_duration_counts_calls` (unit `"s"`, counts per `vfs.operation.name`; `OperationDurationCountsCalls`);
  - `test_failed_read_measured` (`FailedCallMeasured`);
  - `test_failed_run_measured` (`FailedRunMeasured`);
  - `test_every_kind_of_call_measured` (`EveryKindOfCallMeasured`);
  - `test_cancelled_call_measured` (`CancelledCallTraced`, measurement part; the `finally` write-site).
- [x] 4.7 Test: `tests/unit/test_observability.py::test_read_refusal_on_cwd_counted_once`: an `execute` refused for lack of read on `cwd` records one failed measurement, for `execute`.
  Evidences `ReadRefusalOnCwdCountedOnce`.
- [x] 4.8 Test: `tests/unit/test_observability.py::test_duration_bucket_advisory`: the histogram's advisory boundaries are the list in 4.2 (design `MetricConformance`).
- [x] 4.9 Test (passes on arrival): `tests/unit/test_observability.py::test_no_metric_when_disabled`: with `otel_enabled=False`, a read records nothing and creates no span.
  Evidences `NoOpWhenDisabled` for the new code path.

## 5. Documentation and release notes

- [x] 5.1 Write `user_guide/telemetry.qmd` with the six sections in design `TelemetryGuide`: host SDK setup and the `OTEL_*` variables; spans; metrics; the `error.type` value tables; non-zero exits and the host filter recipes; and the bash redirection limitation.
- [x] 5.2 Build the docs (`uv run --group docs great-docs build`) and confirm the page appears in the user guide.
  great-docs picks up `user_guide/` at the repository root with no setting; the page renders at `user-guide/telemetry.html` and appears in the site navigation.
  Add `PathRefusedError` to the Errors section of the `great-docs.yml` reference, which lists every export.
- [x] 5.3 Link the guide from the README: the README has no sentence on OpenTelemetry, so add one after the pointer to the API reference.
- [x] 5.4 Update `CHANGELOG.md` Unreleased:
  - Added: spans for the administrative calls and `repair_blob_registry`; `error.type` on failed spans and measurements; `process.exit.code` on `vfs.execute`; `ExecutionResult.exit_code`; `vfs.source_path` on `copy` and `move`; `PathRefusedError` exported from `vfs`; the `path_refused` `error_type`.
  - Changed: `vfs.operation.duration` is in seconds and records failed calls; the operation attribute is `vfs.operation.name`; `copy` and `move` `vfs.path` is the destination; `PathRefusedError` is a `VFSError` as well as a `ValueError`, so `except VFSError` also catches a path refusal; an `execute` run creates no nested `vfs.require_permission` span.
  - Removed: `vfs.operation.count`.

## 6. Verification

- [x] 6.1 Run `uv run pytest -n auto` and `uv run pytest -m isolate`; record the results.
  Result 2026-11-04: 2188 passed, 316 skipped (backend and extras tests, skipped before this change too).
  No test carries the `isolate` marker, so `-m isolate` selects none.
- [x] 6.2 Start the compose stack with `podman compose -f tests/integration/docker-compose.yaml up -d` and run `uv run pytest tests/integration`; record the results.
  Result 2026-11-04: 412 passed.
- [x] 6.3 Run `prek run --files` on the files this change touched, and `uv run ruff check --no-fix`.
  Result 2026-11-04: every hook passes on the 29 files; ruff passes on `src`, `tests`, and `demo`.
  `--all-files` is not used: it reflows 23 Markdown files outside this change to the current `rumdl` rule.
- [x] 6.4 Run the `/simplify` and `/refactor` audits on the change's diff; fix duplication this change introduced in the same pass.
  Result 2026-11-04: the refactor audit proposes no structural move; the test-catalog and metric-capture merges go to the good-tests audit.
- [x] 6.5 Make `ExecutionResult` refuse contradictory fields with `ValueError` (`ContradictoryResultRefused`): a success with an `error_type`, a failure without one, or `nonzero_exit` without a non-zero `exit_code`.
  Test that a provider that builds one fails its run as `internal_error` (`ContradictoryProviderResultFailsRun`).
  Remove the `_OTHER` fallback from the run classifier, the observability reference page, and the guide.
- [x] 6.6 Make each `SpanAttrs` name the parameters it reads, and make `traced` raise `TypeError` when it decorates a method that lacks one.
  Test with a method whose parameter was renamed.
  Result 2026-11-04 for both: 2194 passed, 316 skipped (integration tests; no services in the sandbox).
- [x] 6.7 Run a good-tests audit (`writing-tests` skill) on every test this change adds or changes.
  Result 2026-11-05: 2207 passed, 316 skipped (integration tests; no services in the sandbox).
  The strengthened permission-check and measurement tests fail when their check or measurement is removed.
- [x] 6.8 Run `sdd-verify` for this change.
