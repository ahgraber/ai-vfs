# Observability — Spec

> **Why (trust thesis):** the append-only audit log is the _accountability_ facet of `NORTH-STAR.md` principle 2 (trust) — every agent state-change is attributable after the fact. The rationale lives in the north star; this spec is the contract.

## Purpose

An operator must be able to answer what an agent did, both while it runs and after the session ends.
This capability covers OpenTelemetry spans, metrics, and context propagation for every operation, correct operation when OpenTelemetry is disabled, and the append-only audit log of state changes with its trace correlation.

## Requirements

### Requirement: OTelSpansOnAllOperations

The system SHALL create an OTel span for every VFS operation (read, write, delete, stat, stat_many, lookup, require_permission, list, list_children, search, versions, rollback, copy, move, execute) and for every maintenance run (gc, reindex).
Operation spans SHALL carry the attributes vfs.namespace, vfs.path, and vfs.principal_id.
A stat_many span SHALL carry vfs.path as the common directory prefix of the requested paths.
A gc span SHALL carry vfs.namespace when the run is limited to one namespace; a reindex span SHALL carry vfs.namespace and vfs.path (the reindexed scope).
The `vfs.execute` span SHALL be the parent of the spans created by the file operations the executed code performs, so the invocation and its inner operations form one trace.
Each call an operation makes to the metadata store, the blob store, or the metadata store's `NativeTextSearch` capability while its span is open SHALL create a child span of that span, named `metadata.<method>`, `blob.<method>`, or `search.<method>`, so that every backend produces the same trace shape.
A maintenance run SHALL create no child spans, so that a run over many files stays one span.
A store or capability call made outside any operation or maintenance span SHALL create no span.

#### Scenario: WriteSpanAttributes

- **GIVEN** OTel is configured
- **WHEN** a write operation completes
- **THEN** a span named "vfs.write" exists with attributes vfs.path, vfs.namespace, vfs.principal_id, vfs.version_number, vfs.content_hash, vfs.blob_size_bytes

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
- **WHEN** a copy operation completes
- **THEN** a span named "vfs.copy" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: MoveSpan

- **GIVEN** OTel is configured
- **WHEN** a move operation completes
- **THEN** a span named "vfs.move" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: ListChildrenSpan

- **GIVEN** OTel is configured
- **WHEN** a list_children call returns a page
- **THEN** a span named "vfs.list_children" exists carrying vfs.namespace, vfs.path (the listed directory), and vfs.principal_id attributes

#### Scenario: WriteIsOneTrace

- **GIVEN** OTel is configured and no parent span is active
- **WHEN** a write operation completes
- **THEN** every span it created, the permission check's store calls included, belongs to one trace whose only root is "vfs.write"

#### Scenario: CallsOutsideOperationsUntraced

- **GIVEN** OTel is configured
- **WHEN** a namespace and a principal are created
- **THEN** no span is created

#### Scenario: GcRunSpan

- **GIVEN** OTel is configured
- **WHEN** a gc run limited to namespace N completes
- **THEN** a span named "vfs.gc" exists carrying vfs.namespace = N, and it has no child spans

#### Scenario: ReindexSpan

- **GIVEN** OTel is configured
- **WHEN** a reindex of scope /docs/ in namespace N completes
- **THEN** a span named "vfs.reindex" exists carrying vfs.namespace = N and vfs.path = "/docs/", and it has no child spans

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

### Requirement: OTelMetrics

The system SHOULD emit OTel metrics: operation count (by operation, namespace), operation duration histogram, and blob size histogram.

#### Scenario: OperationCountMetric

- **GIVEN** 5 read operations and 3 write operations occur
- **WHEN** metrics are collected
- **THEN** vfs.operation.count shows 5 for read and 3 for write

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

The system SHALL include the current OTel trace_id in audit events when
an active trace context exists, enabling correlation between audit records
and execution traces.

#### Scenario: TraceIDInAuditEvent

- **GIVEN** an active OTel trace context with trace_id "abc123..."
- **WHEN** a write operation creates an audit event
- **THEN** the audit event's trace_id field contains "abc123..."

#### Scenario: NoTraceContext

- **GIVEN** no active OTel trace context
- **WHEN** a write operation creates an audit event
- **THEN** the audit event's trace_id field is None
