# Observability — Spec

> **Why (trust thesis):** the append-only audit log is the _accountability_ facet of `NORTH-STAR.md` principle 2 (trust) — every agent state-change is attributable after the fact. The rationale lives in the north star; this spec is the contract.

## Purpose

An operator must be able to answer what an agent did, both while it runs and after the session ends.
This capability covers OpenTelemetry spans, metrics, and context propagation for every operation, correct operation when OpenTelemetry is disabled, and the append-only audit log of state changes with its trace correlation.

## Requirements

### Requirement: OTelSpansOnAllOperations

The system SHALL create one OTel span for every call to a public VFS method that reads or writes the metadata store, the blob store, or a search index, except `initialize`, `close`, and the paged iterators (`iter_list`, `iter_children`, `iter_search`, `iter_versions`), whose pages come from traced methods.
The span SHALL be named `vfs.<method>`, except that a `run_gc` span is named `vfs.gc`.
The span SHALL cover the whole call, so a call that fails argument validation or a permission check still creates its span.
The permission checks a call makes for itself SHALL NOT create another operation span, so each call the caller makes is counted once; their store calls are child spans of the call's own span.
A call fails when it raises, or when it is an `execute` call that returns a result with `success=False`.
A span whose call fails SHALL have error status and SHALL carry `error.type`: the class name of the raised exception without its module (its `__qualname__`, for example `PermissionDeniedError`), or the result's `error_type` for a failed `execute` run.
A span whose call does not fail SHALL NOT carry `error.type`.
A `vfs.execute` span SHALL carry `process.exit.code` set to the result's `exit_code` when that is not `None`, and SHALL NOT carry it otherwise.
A span SHALL carry each of `vfs.namespace`, `vfs.path`, and `vfs.principal_id` that its call names.
`vfs.principal_id` SHALL be the principal the call acts as when the call names one (for `grant`, the granter), and otherwise the principal the call names.
A stat_many span SHALL carry vfs.path as the common directory prefix of the requested paths.
A copy or move span SHALL carry vfs.path as the destination path and vfs.source_path as the source path.
A call cancelled by its caller fails: its span and measurement carry `error.type = "CancelledError"`.
A gc span SHALL carry vfs.namespace when the run is limited to one namespace; a reindex span SHALL carry vfs.namespace and vfs.path (the reindexed scope).
The `vfs.execute` span SHALL be the parent of the spans created by the file operations the executed code performs, so the invocation and its inner operations form one trace.
Each call an operation makes to the metadata store, the blob store, or the metadata store's `NativeTextSearch` capability while its span is open SHALL create a child span of that span, named `metadata.<method>`, `blob.<method>`, or `search.<method>`, so that every backend produces the same trace shape.
A maintenance run (gc, reindex, repair_blob_registry) SHALL create no child spans, so that a run over many files stays one span.
A store or capability call made outside any operation or maintenance span SHALL create no span.

#### Scenario: EveryPublicMethodTraced

- **GIVEN** OTel is configured
- **WHEN** each public VFS method that is not `initialize`, `close`, or a paged iterator is called
- **THEN** each call creates one span, named `vfs.<method>` (`vfs.gc` for `run_gc`)

#### Scenario: RefusedCallsTraced

- **GIVEN** OTel is configured
- **WHEN** each public VFS method that can refuse a call by an argument check or a permission check is called in a way that check refuses
- **THEN** each call creates one span, named as in EveryPublicMethodTraced, with error status and error.type

#### Scenario: WriteSpanAttributes

- **GIVEN** OTel is configured
- **WHEN** a write operation completes
- **THEN** a span named "vfs.write" exists with attributes vfs.path, vfs.namespace, vfs.principal_id, vfs.version_number, vfs.content_hash, vfs.blob_size_bytes, and without error.type

#### Scenario: ChildSpans

- **GIVEN** a write operation executes on a metadata store that exposes `NativeTextSearch`
- **WHEN** sub-operations occur (metadata store calls, blob.put, and the search indexing call search.index_text)
- **THEN** each sub-operation is a child span of the vfs.write span, or of the store call span that made it

#### Scenario: ChildSpansSameOnEveryBackend

- **GIVEN** OTel is configured and the metadata store is SQLite, PostgreSQL, or MongoDB
- **WHEN** a write operation completes
- **THEN** a child span whose name starts with "metadata." and a child span named "blob.put" exist under the "vfs.write" span, backends with the same optional capabilities produce the same "metadata.\*" child span names, and a backend without an optional capability produces no "metadata.\*" child span name that the others do not

#### Scenario: WriteWithoutCapabilityHasNoSearchSpan

- **GIVEN** OTel is configured and a metadata store without `NativeTextSearch`
- **WHEN** a write operation completes
- **THEN** no child span of the "vfs.write" span has a name that starts with "search."

#### Scenario: CopySpan

- **GIVEN** OTel is configured
- **WHEN** a copy from `/a.md` to `/b.md` completes
- **THEN** a span named "vfs.copy" exists carrying vfs.namespace, vfs.path = "/b.md", vfs.source_path = "/a.md", and vfs.principal_id attributes

#### Scenario: MoveSpan

- **GIVEN** OTel is configured
- **WHEN** a move from `/a.md` to `/b.md` completes
- **THEN** a span named "vfs.move" exists carrying vfs.namespace, vfs.path = "/b.md", vfs.source_path = "/a.md", and vfs.principal_id attributes

#### Scenario: ListChildrenSpan

- **GIVEN** OTel is configured
- **WHEN** a list_children call returns a page
- **THEN** a span named "vfs.list_children" exists carrying vfs.namespace, vfs.path (the listed directory), and vfs.principal_id attributes

#### Scenario: WriteIsOneTrace

- **GIVEN** OTel is configured and no parent span is active
- **WHEN** a write operation completes
- **THEN** every span it created, the permission check's store calls included, belongs to one trace whose only root is "vfs.write"

#### Scenario: LifecycleCallsUntraced

- **GIVEN** OTel is configured
- **WHEN** the VFS is initialized and then closed
- **THEN** no span is created

#### Scenario: GcRunSpan

- **GIVEN** OTel is configured
- **WHEN** a gc run limited to namespace N completes
- **THEN** a span named "vfs.gc" exists carrying vfs.namespace = N, and it has no child spans

#### Scenario: ReindexSpan

- **GIVEN** OTel is configured
- **WHEN** a reindex of scope /docs/ in namespace N completes
- **THEN** a span named "vfs.reindex" exists carrying vfs.namespace = N and vfs.path = "/docs/", and it has no child spans

#### Scenario: RepairBlobRegistrySpan

- **GIVEN** OTel is configured
- **WHEN** a repair_blob_registry run completes
- **THEN** a span named "vfs.repair_blob_registry" exists, and it has no child spans

#### Scenario: ExecuteSpan

- **GIVEN** OTel is configured and the principal has execute permission on cwd
- **WHEN** an execute operation dispatches to a provider
- **THEN** a span named "vfs.execute" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: ExecuteSpanParentsInnerOperations

- **GIVEN** OTel is configured and executed code performs a write
- **WHEN** the execution completes
- **THEN** the inner "vfs.write" span is a descendant of the "vfs.execute" span (same trace)

#### Scenario: ExecuteListingSpan

- **GIVEN** OTel is configured and executed bash code runs `ls /docs/`
- **WHEN** the execution completes
- **THEN** every "metadata.\*" span of the listing is made inside a VFS operation span that descends from the "vfs.execute" span

#### Scenario: ExecuteLongListingSpans

- **GIVEN** OTel is configured and executed bash code runs `ls -l /docs/` over a directory with files
- **WHEN** the execution completes
- **THEN** each "metadata.\*" span of the listing is made inside a VFS operation span that descends from the "vfs.execute" span

#### Scenario: StatManySpan

- **GIVEN** OTel is configured
- **WHEN** a stat_many call for `/docs/a.md` and `/docs/sub/b.md` completes
- **THEN** a span named "vfs.stat_many" exists carrying vfs.namespace, vfs.path = "/docs/", and vfs.principal_id attributes

#### Scenario: RequirePermissionSpan

- **GIVEN** OTel is configured
- **WHEN** a require_permission call for `/workspace/` completes
- **THEN** a span named "vfs.require_permission" exists carrying vfs.namespace, vfs.path = "/workspace/", and vfs.principal_id attributes, and the permission lookup is its child span

#### Scenario: GrantSpanCorrelatesWithAudit

- **GIVEN** OTel is configured, audit_log_enabled=True, and no parent span is active
- **WHEN** a principal grants a permission on `/docs/` in namespace N
- **THEN** a span named "vfs.grant" exists carrying vfs.namespace = N, vfs.path = "/docs/", and vfs.principal_id = the granter, and the permission-change audit event's trace_id equals that span's trace_id

#### Scenario: CreateNamespaceSpan

- **GIVEN** OTel is configured
- **WHEN** principal P creates a namespace
- **THEN** a span named "vfs.create_namespace" exists carrying vfs.principal_id = P, and its metadata calls are its child spans

#### Scenario: BootstrapAdminSpanNamesTarget

- **GIVEN** OTel is configured
- **WHEN** principal P is bootstrapped as the admin of namespace N
- **THEN** a span named "vfs.bootstrap_admin" exists carrying vfs.namespace = N and vfs.principal_id = P

#### Scenario: SuccessfulRunHasNoErrorType

- **GIVEN** OTel is configured
- **WHEN** execute returns a result with `success=True`
- **THEN** the "vfs.execute" span has no error status and no error.type

#### Scenario: CreatePrincipalSpanNamesNothing

- **GIVEN** OTel is configured
- **WHEN** a principal is created
- **THEN** a span named "vfs.create_principal" exists without vfs.namespace, vfs.path, or vfs.principal_id

#### Scenario: CancelledCallTraced

- **GIVEN** OTel is configured
- **WHEN** a caller cancels a read while it waits on the metadata store
- **THEN** the "vfs.read" span has error status and error.type = "CancelledError", and the duration histogram has a measurement for vfs.operation.name = "read" with that error.type

#### Scenario: ArgumentErrorTraced

- **GIVEN** OTel is configured
- **WHEN** a read is called with a non-canonical path and raises `ValueError`
- **THEN** a span named "vfs.read" exists with error status and error.type = "ValueError", and it has no child spans

#### Scenario: PermissionRefusalTraced

- **GIVEN** OTel is configured and the principal lacks execute permission on cwd
- **WHEN** execute is called and raises `PermissionDeniedError`
- **THEN** a span named "vfs.execute" exists with error status and error.type = "PermissionDeniedError", every store call the permission check makes is a child span of it, and no code runs

#### Scenario: ExecuteChecksInsideItsOwnSpan

- **GIVEN** OTel is configured and the principal has execute and read on cwd
- **WHEN** execute runs code that makes no file call
- **THEN** no "vfs.require_permission" span descends from the "vfs.execute" span, and the store calls of both permission checks are child spans of the "vfs.execute" span

#### Scenario: ReadRefusalOnCwdCountedOnce

- **GIVEN** OTel is configured and the principal has execute but not read on cwd
- **WHEN** execute is called and raises `PermissionDeniedError`
- **THEN** the duration histogram has one measurement with error.type = "PermissionDeniedError", for vfs.operation.name = "execute"

#### Scenario: FailedRunTraced

- **GIVEN** OTel is configured and executed code exceeds its timeout
- **WHEN** execute returns a result with `success=False` and `error_type="timeout"`
- **THEN** the "vfs.execute" span has error status and error.type = "timeout", and no process.exit.code

#### Scenario: NonzeroExitRunTraced

- **GIVEN** OTel is configured and executed bash code reads `/docs/a.md` and then runs `exit 1`
- **WHEN** execute returns a result with `success=False` and `error_type="nonzero_exit"`
- **THEN** the "vfs.execute" span has error status, error.type = "nonzero_exit", and process.exit.code = 1, and no descendant VFS operation span has error status or error.type

#### Scenario: RefusedInsideRunTraced

- **GIVEN** OTel is configured and executed Python code opens a path the principal may not read
- **WHEN** execute returns a result with `success=False` and `error_type="permission_denied"`
- **THEN** the "vfs.execute" span carries error.type = "permission_denied", and a descendant VFS operation span carries error.type = "PermissionDeniedError"

#### Scenario: AdminRefusalTraced

- **GIVEN** OTel is configured and the granter lacks admin permission on the path
- **WHEN** the granter calls grant and it raises `PermissionDeniedError`
- **THEN** a span named "vfs.grant" exists with error status and error.type = "PermissionDeniedError"

### Requirement: OTelMetrics

The system SHALL record one measurement in the `vfs.operation.duration` histogram, in seconds (unit "s"), for every call that creates an operation or maintenance span, whether the call fails or not.
Each measurement SHALL carry `vfs.operation.name`, set to the span name without its `vfs.` prefix, and SHALL carry `vfs.namespace` when the span carries it.
A measurement for a failed call SHALL carry `error.type` with the value its span carries; a measurement for a call that does not fail SHALL NOT carry `error.type`.
The system SHOULD emit a blob size histogram, `vfs.blob.size`, in bytes (unit "By").

#### Scenario: OperationDurationCountsCalls

- **GIVEN** 5 read operations and 3 write operations complete
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has unit "s", a count of 5 for vfs.operation.name = "read", and a count of 3 for vfs.operation.name = "write"

#### Scenario: FailedCallMeasured

- **GIVEN** 2 reads complete and 1 read of a missing path raises `NotFoundError`
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has a count of 2 for vfs.operation.name = "read" without error.type, and a count of 1 for vfs.operation.name = "read" with error.type = "NotFoundError"

#### Scenario: FailedRunMeasured

- **GIVEN** one execute run succeeds and one returns `success=False` with `error_type="nonzero_exit"`
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has a count of 1 for vfs.operation.name = "execute" without error.type, and a count of 1 for vfs.operation.name = "execute" with error.type = "nonzero_exit"

#### Scenario: EveryKindOfCallMeasured

- **GIVEN** a read, a grant, and a gc run complete
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has a count of 1 for each of vfs.operation.name = "read", "grant", and "gc"

### Requirement: OTelContextPropagation

The system SHALL support OTel context propagation so that agent framework traces can parent-link to VFS spans.

#### Scenario: ParentSpanLinked

- **GIVEN** an agent framework creates a parent span
- **WHEN** the agent calls vfs.read within that span context
- **THEN** the vfs.read span is a child of the agent framework's span

### Requirement: NoOpWhenDisabled

The system SHALL operate correctly when OTel is not configured or is disabled.
Spans SHALL be no-ops; no errors SHALL occur.

#### Scenario: OTelDisabled

- **GIVEN** otel_enabled=False in config
- **WHEN** any VFS operation executes
- **THEN** no spans are created and no errors occur

### Requirement: AuditLogStateChanges

The system SHALL append an audit event to the metadata store for every state-changing operation: write, delete, rollback, permission change, GC run, copy, move, execute, and namespace creation.
A rollback to a tombstone version (versioning `RollbackCreatesNewVersion`) SHALL produce one rollback event whose detail records the target version and marks the rollback as a deletion, so a reader of the log can find every deletion without replaying versions.
A move SHALL produce exactly one audit event recording the operation as a single unit: for each file moved, its identity, source path, and destination path; and for each occupant displaced, its identity, its former path, and its trash path.
An execute SHALL produce exactly one audit event recording the invocation as a unit — the principal, the cwd, the provider, and the outcome (success or failure) — distinct from and in addition to the per-operation audit events of any state-changing file operations the executed code performs.
A namespace creation SHALL produce exactly one audit event in the new namespace, attributed to the creating principal and carrying the namespace's display name.

#### Scenario: WriteAudited

- **GIVEN** audit_log_enabled=True
- **WHEN** a write operation completes
- **THEN** an AuditEvent is persisted with operation="write", path, version_id, and detail containing content_hash and size

#### Scenario: ReadNotAudited

- **GIVEN** audit_log_enabled=True
- **WHEN** a read operation completes
- **THEN** no audit event is created (reads are OTel-only)

#### Scenario: CopyAudited

- **GIVEN** audit_log_enabled=True
- **WHEN** a copy from src to dst completes
- **THEN** an AuditEvent is persisted with operation="copy", path=dst, version_id of the new destination version, and detail containing src_path

#### Scenario: SingleFileMoveAudited

- **GIVEN** audit_log_enabled=True
- **WHEN** a move of file F from src to dst completes
- **THEN** exactly one AuditEvent is persisted with operation="move", path=dst, no version_id, and detail containing F's identity, src_path, and dst_path

#### Scenario: ReplaceMoveAuditsDisplacedOccupant

- **GIVEN** audit_log_enabled=True and a live file G at dst
- **WHEN** a move of F to dst with `replace` completes
- **THEN** the single move AuditEvent's detail names G's identity as displaced, with former path dst and G's trash path

#### Scenario: SubtreeMoveAudited

- **GIVEN** audit_log_enabled=True and three files under /notes/
- **WHEN** a move of /notes/ to /archive/notes/ completes
- **THEN** exactly one AuditEvent is persisted with operation="move" whose detail lists all three files' identities with their source and destination paths

#### Scenario: ExecuteAudited

- **GIVEN** audit_log_enabled=True and the principal has execute permission on cwd
- **WHEN** an execute invocation runs code that succeeds
- **THEN** an AuditEvent is persisted with operation="execute", path=cwd, and detail containing the provider name and a success outcome

#### Scenario: ExecuteFailureAudited

- **GIVEN** audit_log_enabled=True and the principal has execute permission on cwd
- **WHEN** an execute invocation dispatches to a provider and returns a structured failure
- **THEN** an AuditEvent is persisted with operation="execute", path=cwd, and detail recording the failure outcome and its error_type

#### Scenario: ExecuteInnerWritesIndependentlyAudited

- **GIVEN** audit_log_enabled=True and executed code performs a write
- **WHEN** the execution completes
- **THEN** both the per-operation write AuditEvent (operation="write") and the invocation-level AuditEvent (operation="execute") are persisted, each as its own event

#### Scenario: NamespaceCreationAudited

- **GIVEN** audit_log_enabled=True
- **WHEN** principal P creates a namespace with display name "team-a"
- **THEN** exactly one AuditEvent is persisted with operation="create_namespace", namespace_id = the new namespace's id, principal_id = P, and detail containing display_name "team-a"

#### Scenario: RefusedNamespaceCreationNotAudited

- **GIVEN** audit_log_enabled=True and a namespace named "team-a" exists
- **WHEN** a principal tries to create another namespace named "team-a"
- **THEN** the call raises ConflictError and no audit event is persisted for it

#### Scenario: RollbackToTombstoneAuditedAsDeletion

- **GIVEN** audit_log_enabled=True and a live file whose version 2 is a tombstone
- **WHEN** a rollback to version 2 completes
- **THEN** exactly one AuditEvent is persisted with operation="rollback", the new tombstone's version_id, and detail recording version 2 as the target and marking the rollback as a deletion

#### Scenario: RollbackToContentNotMarkedAsDeletion

- **GIVEN** audit_log_enabled=True and a file whose version 1 has content
- **WHEN** a rollback to version 1 completes
- **THEN** the rollback AuditEvent's detail records version 1 as the target and does not mark the rollback as a deletion

### Requirement: AuditLogAppendOnly

The system SHALL NOT update or delete audit events.
GC MAY archive old audit entries but SHALL NOT delete them.

> **Deferred:** No archival or rotation mechanism exists; under sustained agent write load
> the audit table grows unbounded. An archival strategy is deferred.

#### Scenario: AuditImmutable

- **GIVEN** an audit event was created for a write
- **WHEN** the file is later deleted
- **THEN** the original write audit event remains unchanged

### Requirement: AuditOTelCorrelation

The system SHALL include the current OTel trace_id in audit events when an active trace context exists, enabling correlation between audit records and execution traces.

#### Scenario: TraceIDInAuditEvent

- **GIVEN** an active OTel trace context with trace_id "abc123..."
- **WHEN** a write operation creates an audit event
- **THEN** the audit event's trace_id field contains "abc123..."

#### Scenario: NoTraceContext

- **GIVEN** no active OTel trace context
- **WHEN** a write operation creates an audit event
- **THEN** the audit event's trace_id field is None
