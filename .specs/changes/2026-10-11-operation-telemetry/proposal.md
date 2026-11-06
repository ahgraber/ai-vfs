# Proposal: Operation telemetry

## Intent

Two gaps make ai-vfs telemetry hard to use.

First, span coverage depends on a list kept by hand.
The observability spec names the traced operations, and nothing checks that list against the public `VFS` surface.
Eight public methods that use storage open no span: `grant`, `bootstrap_admin`, `create_namespace`, `create_principal`, `resolve_name`, `index_profile_migrate`, `index_profile_retire`, and `repair_blob_registry`.
Three of them write audit events.
An operator who looks up a permission change finds the audit row, but no `vfs.*` span links that row to a trace.

Second, the metrics do not follow the OpenTelemetry semantic conventions.
`vfs.operation.duration` is recorded in milliseconds, not seconds.
A failed call records no metric, so a dashboard cannot compute an error rate.
Spans carry no `error.type` attribute.
`vfs.operation.count` repeats the count that the duration histogram already holds.
Standard dashboards and alert rules for latency and error rate therefore need ai-vfs-specific translation.

No deployment reads these metrics yet.
This change fixes them before one does, while a change of unit or attribute breaks no dashboard.

## User Stories

### Story: operator-traces-admin-changes

As an operator, I want permission grants, admin bootstrapping, and namespace creation (the administrative calls that write audit events) to appear as `vfs.*` spans linked to those events, so that I can answer "who changed what" from one trace.

Ladders to `NORTH-STAR.md`: the operator who must answer "what did the agent do" (who it's for), and trust is built in (principle 2: attributable).

### Story: operator-reads-standard-telemetry

As an operator, I want ai-vfs spans and metrics to follow the OpenTelemetry semantic conventions, with failed calls recorded and classified by `error.type`, so that my existing latency and error-rate dashboards and alerts work on ai-vfs without translation.

Ladders to `NORTH-STAR.md`: portable and embeddable with no lock-in (principle 4), and the operator who must answer "what did the agent do".

### Story: span-coverage-cannot-drift

As a maintainer, I want a public `VFS` method that uses storage and opens no span to fail a test, so that the traced set stays equal to the public surface and operators never meet an untraced call again.

Ladders to `NORTH-STAR.md` through `operator-traces-admin-changes`: it keeps that story true as the API grows.

## Scope

**In scope:**

- **observability**, `OTelSpansOnAllOperations`: replace the list of traced operations with a rule that covers every public `VFS` method that uses storage, with named exceptions.
  The span covers the whole call, so a call refused by argument validation or a permission check still produces a span.
  A failed call's span carries `error.type`.
  Span attributes become "each of `vfs.namespace`, `vfs.path`, and `vfs.principal_id` that the call names".
  `repair_blob_registry` follows the maintenance-run rule (no child spans).
- **observability**, `OTelMetrics`: `vfs.operation.duration` is recorded in seconds for every traced call, failed calls included, with `error.type` on failures only.
  `vfs.operation.count` is removed.
- **observability**, execute runs: an `execute` call that returns `ExecutionResult(success=False)` is a failed call in telemetry.
  Its span has error status, and its span and duration measurement carry `error.type`, set from the result's `error_type`.
  The span also carries `process.exit.code` when the result has an exit code.
- **execution**, `ExecutionProtocol`: `ExecutionResult` gains `exit_code: int | None`.
  It holds the script's exit status whenever a run ends because the script exited, `0` included, and is `None` otherwise or for a provider whose scripts have no exit status (Monty).
  It is built before the observability items that read it.
- **execution**, `VfsExecuteErrorTranslation`, and **file-operations**, a new `PathRefusedErrorClass`: the path-refusal error becomes a public `VFSError` that is also a `ValueError`, with its own `error_type`, `"path_refused"`.
- **observability**, `OTelSpansOnAllOperations`: `execute` makes its permission checks inside its own span, so a run creates no nested `vfs.require_permission` span.
- **documentation**: a short guide that tells a host how to receive ai-vfs telemetry.
  The host installs and configures the OpenTelemetry SDK, for example with the standard `OTEL_*` environment variables.
  The guide lists the span names, the metrics, and their attributes.

**Out of scope:**

- Per-page search work metrics.
  The parked change `2026-10-05-search-work-accounting` owns them and follows this change's conventions when it starts.
- Configuring an SDK, a `MeterProvider`, or an exporter, and adding ai-vfs settings for them; that stays the host application's choice.
- Auditing principal creation (an API and schema decision that observability-coverage deferred).
- Changing what `execute` audits, or any `ExecutionResult` field other than the new `exit_code`.

## Approach

A decorator on each traced `VFS` method opens the span, times the call, and records the duration, whatever the call's outcome.
It is the only place that calls `record_op`, so the span and the metric always agree on the operation name and on `error.type`.
Each method supplies its span attributes through the decorator, because the attributes differ by method (`stat_many` uses the common prefix; `copy` and `move` use both paths; `gc` names its namespace only when the run is limited to one).

The coverage test lists `VFS`'s public coroutines at runtime and calls each one that is not on the exemption list, checking for a span.
A new public method then fails the test until it is traced or exempted.
The test checks behavior, so it does not depend on the layout of `vfs.py`.

The store-call probe, which records storage calls made outside any operation, stays.
The decorator proves that a method is wrapped, not that every storage call happens inside a span.

Two task groups, in order: span coverage (adds spans; breaks nothing), then metric conformance (changes units and recording).
The second group can be held back without touching the first.

This change starts after `2026-10-03-protocol-surface-cleanup` and then `2026-10-11-spec-outcomes-not-call-paths` are synced.
The first edits `OTelSpansOnAllOperations` and adds `lookup`, which takes sandbox probes off `vfs.stat`; the second rewords inherited scenarios this change copies; and this change rewrites about 20 methods in `vfs.py`.

## Resolved Questions

- 2026-10-11 Routine non-zero exits (`grep` with no match): a run that ends with `nonzero_exit` stays an error, with no exception in the library.
  The OpenTelemetry CLI span conventions require `error.type` exactly when the exit code is not 0, and an operator can exclude the one stable value `nonzero_exit` in a query or a collector transform; the guide shows how.
  Decided with the user.

- 2026-10-11 `error.type` keeps two forms: the exception's class name for a call that raises, and the result's `error_type` code for a failed run.
  The two forms tell "the call was refused" from "the run failed", and the guide documents the full list of values.
  Decided with the user.

- 2026-10-11 `ExecutionResult` gains an `exit_code` field, and the `vfs.execute` span carries it as `process.exit.code`, so an operator can split `nonzero_exit` runs by exit status, for example a `grep` with no match (exit 1) from a usage error (exit 2).
  Decided with the user.

- 2026-10-11 Where the OpenTelemetry conformance fixes go: in this change, with the decorator, because the decorator becomes the only code that records the operation metric.
  Decided with the user.

- 2026-10-11 Whether `2026-10-05-search-work-accounting` joins this change: no. It stays parked until a deployment collects metrics, and follows this change's units and `error.type` when it starts.
  Decided with the user.

- 2026-10-11 `vfs.operation.count`: removed, with no deprecation period, because no deployment reads it before this change lands.
  Decided with the user.

- 2026-10-11 Traced set: every public `VFS` method that uses storage, except `initialize`, `close`, and the paged iterators (`iter_list`, `iter_children`, `iter_search`, `iter_versions`), whose pages come from traced methods.
  No other exceptions.
  Decided with the user.

- 2026-10-11 Span extent: the span covers the whole call, so argument errors and `execute`'s permission check happen inside it.
  Decided with the user.

- 2026-10-11 `repair_blob_registry` follows the maintenance-run rule: one span, no child spans.
  Decided with the user.

- 2026-10-11 Standard OpenTelemetry environment variables: ai-vfs adds no settings for them.
  The host's SDK reads them, and a short guide tells hosts how to receive ai-vfs telemetry.
  `AIFS_OTEL_ENABLED` stays the library's only telemetry setting.
  Decided with the user.

- 2026-10-11 An `execute` call that returns `ExecutionResult(success=False)` is a failed call in telemetry: error status, and `error.type` from the result's `error_type`.
  Decided with the user.

- 2026-10-11 The metric attribute that names the operation is `vfs.operation.name`, following the semantic-convention pattern `<namespace>.operation.name` (as in `db.operation.name`).
  Decided with the user.

- 2026-10-11 A call cancelled by its caller (`asyncio.CancelledError`) is a failed call: error status, and `error.type = "CancelledError"` on span and measurement.
  Operators see calls that a caller's timeout cut off, for example agents timing out on a slow backend.
  Decided with the user.

- 2026-10-11 A `copy` or `move` span carries the destination as `vfs.path`, as the audit log records it, and the source as `vfs.source_path`.
  Decided with the user.

- 2026-11-03 One permission operation per `execute`: `execute` checks `execute` and `read` on `cwd` inside its own span, through the same private check as every other operation, and binds its session without `cd`.
  A run then creates no nested `vfs.require_permission` span, and a run refused for lack of read on `cwd` counts as one failed call.
  The user approved it on the condition that no other operation calls a public `VFS` method for its own work; a search of the library confirmed that `execute` was the only one.
  Decided with the user.

- 2026-11-03 The path-refusal error: `PathRefusedError` becomes a subclass of both `VFSError` and `ValueError`, the `vfs` package exports it, and `VfsExecuteErrorTranslation` gives it `error_type="path_refused"`, in this change.
  Decided with the user.

- 2026-11-03 An uncaught refusal in a run reports a fixed `error_message`, like every other `VfsExecuteErrorTranslation` row, not the refusal's own message.
  Decided with the user.

- 2026-11-03 The coverage test gives each recipe for a method with an argument or permission check a refused call, and asserts one span with `error.type` for it.
  Decided with the user.

- 2026-11-05 `vfs.path` on a non-canonical argument: the span records the path as the caller passed it, so the span of a call refused for its path carries both `error.type="ValueError"` and the refused path (design `TracedDecorator`).
  Decided with the user.

- 2026-11-05 This change's sync restores the `MoveFile` sentence the user approved on 2026-10-23: a move MAY raise `ConflictError` when its paths change on each of its attempts, not after any single change (design Baseline Errors).
  Decided with the user.

- 2026-11-04 `ExecutionResult` refuses contradictory fields with `ValueError`: a success that names an `error_type`, a failure that names none, and `nonzero_exit` without a non-zero `exit_code`.
  A provider that builds one fails its run as `internal_error`, and `error.type` no longer needs the `_OTHER` fallback.
  Decided with the user.

- 2026-11-04 A traced method's span attributes name the parameters they read, and decorating a method that lacks one raises `TypeError` at import, so a renamed parameter cannot silently drop a span's attributes.
  Decided with the user.

## Open Questions

None.
