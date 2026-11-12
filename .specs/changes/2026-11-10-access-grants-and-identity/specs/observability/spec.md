# Delta for observability

## MODIFIED Requirements

### Requirement: OTelSpansOnAllOperations

> Previously: every traced call was a method of the one `VFS` object and its span was named `vfs.<method>`, with `vfs.gc` for the method `run_gc`, `vfs.principal_id` could name the target of a call that no principal made (`bootstrap_admin`), and namespace creation named a creating principal.

The system SHALL create one OTel span for every call to a public method of the `VFS`, a `Namespace`, a `Session`, or an `AccessManager` that reads or writes the metadata store, the blob store, or a search index, except `initialize`, `close`, and the paged iterators (`iter_list`, `iter_children`, `iter_search`, `iter_versions`), whose pages come from traced methods.
The span SHALL be named `<object>.<method>`, where the object is `vfs`, `namespace`, `session`, or `access_manager`: for example `vfs.gc`, `vfs.namespace`, `namespace.session`, `session.write`, and `access_manager.grant`.
A span name SHALL carry no other prefix; the instrumentation scope of every span is `vfs`.
The span SHALL cover the whole call, so a call that fails argument validation or a permission check still creates its span.
The permission checks a call makes for itself SHALL NOT create another operation span, so each call the caller makes is counted once; their store calls are child spans of the call's own span.
A call fails when it raises, or when it is an `execute` call that returns a result with `success=False`.
A span whose call fails SHALL have error status and SHALL carry `error.type`: the class name of the raised exception without its module (its `__qualname__`, for example `PermissionDeniedError`), or the result's `error_type` for a failed `execute` run.
A span whose call does not fail SHALL NOT carry `error.type`.
A `session.execute` span SHALL carry `process.exit.code` set to the result's `exit_code` when that is not `None`, and SHALL NOT carry it otherwise.
A span SHALL carry each of `vfs.namespace` and `vfs.path` that its call names; a call on a `Namespace`, a `Session`, or an `AccessManager` names the namespace of its `Namespace`.
A span of a call on a `Session` or an `AccessManager` SHALL carry `vfs.principal_id`, set to the principal the object was opened for (for `grant`, the granter).
A `namespace.session` or `namespace.access_manager` span SHALL carry `vfs.principal_id`, set to the principal id the call names, whether or not that id names a principal.
A span of a call on the `VFS` SHALL NOT carry `vfs.principal_id`, and no span SHALL carry the label that an integrator supplies for an operator act (`AuditLogStateChanges`).
A stat_many span SHALL carry vfs.path as the common directory prefix of the requested paths.
A copy or move span SHALL carry vfs.path as the destination path and vfs.source_path as the source path.
A call cancelled by its caller fails: its span and measurement carry `error.type = "CancelledError"`.
A gc span SHALL carry vfs.namespace when the run is limited to one namespace; a reindex span SHALL carry vfs.namespace and vfs.path (the reindexed scope).
The `session.execute` span SHALL be the parent of the spans created by the file operations the executed code performs, so the invocation and its inner operations form one trace.
Each call an operation makes to the metadata store, the blob store, or the metadata store's `NativeTextSearch` capability while its span is open SHALL create a child span of that span, named `metadata.<method>`, `blob.<method>`, or `search.<method>`, so that every backend produces the same trace shape.
A maintenance run (gc, reindex, repair_blob_registry) SHALL create no child spans, so that a run over many files stays one span.
A store or capability call made outside any operation or maintenance span SHALL create no span.

Serves: identity-enters-at-one-point, operator-manages-rules, review-and-revoke-access

<!-- modified-removes: BootstrapAdminSpanNamesTarget -->

#### Scenario: EveryPublicMethodTraced

- **GIVEN** OTel is configured
- **WHEN** each public method of the `VFS`, a `Namespace`, a `Session`, and an `AccessManager` that is not `initialize`, `close`, or a paged iterator is called
- **THEN** each call creates one span, named `<object>.<method>`

#### Scenario: RefusedCallsTraced

- **GIVEN** OTel is configured
- **WHEN** each public method of the four objects that can refuse a call by an argument check or a permission check is called in a way that check refuses
- **THEN** each call creates one span, named as in EveryPublicMethodTraced, with error status and error.type

#### Scenario: WriteSpanAttributes

- **GIVEN** OTel is configured
- **WHEN** a write operation completes
- **THEN** a span named "session.write" exists with attributes vfs.path, vfs.namespace, vfs.principal_id, vfs.version_number, vfs.content_hash, vfs.blob_size_bytes, and without error.type

#### Scenario: ChildSpans

- **GIVEN** a write operation executes on a metadata store that exposes `NativeTextSearch`
- **WHEN** sub-operations occur (metadata store calls, blob.put, and the search indexing call search.index_text)
- **THEN** each sub-operation is a child span of the session.write span, or of the store call span that made it

#### Scenario: ChildSpansSameOnEveryBackend

- **GIVEN** OTel is configured and the metadata store is SQLite, PostgreSQL, or MongoDB
- **WHEN** a write operation completes
- **THEN** a child span whose name starts with "metadata." and a child span named "blob.put" exist under the "session.write" span, backends with the same optional capabilities produce the same "metadata.\*" child span names, and a backend without an optional capability produces no "metadata.\*" child span name that the others do not

#### Scenario: WriteWithoutCapabilityHasNoSearchSpan

- **GIVEN** OTel is configured and a metadata store without `NativeTextSearch`
- **WHEN** a write operation completes
- **THEN** no child span of the "session.write" span has a name that starts with "search."

#### Scenario: CopySpan

- **GIVEN** OTel is configured
- **WHEN** a copy from `/a.md` to `/b.md` completes
- **THEN** a span named "session.copy" exists carrying vfs.namespace, vfs.path = "/b.md", vfs.source_path = "/a.md", and vfs.principal_id attributes

#### Scenario: MoveSpan

- **GIVEN** OTel is configured
- **WHEN** a move from `/a.md` to `/b.md` completes
- **THEN** a span named "session.move" exists carrying vfs.namespace, vfs.path = "/b.md", vfs.source_path = "/a.md", and vfs.principal_id attributes

#### Scenario: ListChildrenSpan

- **GIVEN** OTel is configured
- **WHEN** a list_children call returns a page
- **THEN** a span named "session.list_children" exists carrying vfs.namespace, vfs.path (the listed directory), and vfs.principal_id attributes

#### Scenario: WriteIsOneTrace

- **GIVEN** OTel is configured and no parent span is active
- **WHEN** a write operation completes
- **THEN** every span it created, the permission check's store calls included, belongs to one trace whose only root is "session.write"

#### Scenario: LifecycleCallsUntraced

- **GIVEN** OTel is configured
- **WHEN** the `VFS` is initialized and then closed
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
- **THEN** a span named "session.execute" exists carrying vfs.namespace, vfs.path, and vfs.principal_id attributes

#### Scenario: ExecuteSpanParentsInnerOperations

- **GIVEN** OTel is configured and executed code performs a write
- **WHEN** the execution completes
- **THEN** the inner "session.write" span is a descendant of the "session.execute" span (same trace)

#### Scenario: ExecuteListingSpan

- **GIVEN** OTel is configured and executed bash code runs `ls /docs/`
- **WHEN** the execution completes
- **THEN** every "metadata.\*" span of the listing is made inside an operation span that descends from the "session.execute" span

#### Scenario: ExecuteLongListingSpans

- **GIVEN** OTel is configured and executed bash code runs `ls -l /docs/` over a directory with files
- **WHEN** the execution completes
- **THEN** each "metadata.\*" span of the listing is made inside an operation span that descends from the "session.execute" span

#### Scenario: StatManySpan

- **GIVEN** OTel is configured
- **WHEN** a stat_many call for `/docs/a.md` and `/docs/sub/b.md` completes
- **THEN** a span named "session.stat_many" exists carrying vfs.namespace, vfs.path = "/docs/", and vfs.principal_id attributes

#### Scenario: RequirePermissionSpan

- **GIVEN** OTel is configured
- **WHEN** a require_permission call for `/workspace/` completes
- **THEN** a span named "session.require_permission" exists carrying vfs.namespace, vfs.path = "/workspace/", and vfs.principal_id attributes, and the permission lookup is its child span

#### Scenario: GrantSpanCorrelatesWithAudit

- **GIVEN** OTel is configured, audit_log_enabled=True, and no parent span is active
- **WHEN** a principal grants a permission on `/docs/` in namespace N
- **THEN** a span named "access_manager.grant" exists carrying vfs.namespace = N, vfs.path = "/docs/", and vfs.principal_id = the granter, and the permission-change audit event's trace_id equals that span's trace_id

#### Scenario: CreateNamespaceSpan

- **GIVEN** OTel is configured
- **WHEN** the operator creates a namespace
- **THEN** a span named "vfs.create_namespace" exists without vfs.principal_id, and its metadata calls are its child spans

#### Scenario: OpenSessionSpan

- **GIVEN** OTel is configured, a `Namespace` opened for namespace N, a principal P, and an id U that names no principal
- **WHEN** the `Namespace` opens a `Session` for P, and is then asked for a `Session` for U
- **THEN** two spans named "namespace.session" exist carrying vfs.namespace = N: one with vfs.principal_id = P and without error.type, and one with vfs.principal_id = U, error status, and error.type = "NotFoundError"

#### Scenario: OperatorRuleSpanNamesNoPrincipal

- **GIVEN** OTel is configured, and the operator supplies the label "<alice@example.com>" for its act
- **WHEN** the operator sets a rule for principal P on `/docs/` in namespace N
- **THEN** a span named "vfs.set_rule" exists carrying vfs.namespace = N and vfs.path = "/docs/", without vfs.principal_id, and no attribute of the span holds the label

#### Scenario: SuccessfulRunHasNoErrorType

- **GIVEN** OTel is configured
- **WHEN** execute returns a result with `success=True`
- **THEN** the "session.execute" span has no error status and no error.type

#### Scenario: CreatePrincipalSpanNamesNothing

- **GIVEN** OTel is configured
- **WHEN** a principal is created
- **THEN** a span named "vfs.create_principal" exists without vfs.namespace, vfs.path, or vfs.principal_id

#### Scenario: CancelledCallTraced

- **GIVEN** OTel is configured
- **WHEN** a caller cancels a read while it waits on the metadata store
- **THEN** the "session.read" span has error status and error.type = "CancelledError", and the duration histogram has a measurement for vfs.operation.name = "read" with that error.type

#### Scenario: ArgumentErrorTraced

- **GIVEN** OTel is configured
- **WHEN** a read is called with a non-canonical path and raises `ValueError`
- **THEN** a span named "session.read" exists with error status and error.type = "ValueError", and it has no child spans

#### Scenario: PermissionRefusalTraced

- **GIVEN** OTel is configured and the principal lacks execute permission on cwd
- **WHEN** execute is called and raises `PermissionDeniedError`
- **THEN** a span named "session.execute" exists with error status and error.type = "PermissionDeniedError", every store call the permission check makes is a child span of it, and no code runs

#### Scenario: ExecuteChecksInsideItsOwnSpan

- **GIVEN** OTel is configured and the principal has execute and read on cwd
- **WHEN** execute runs code that makes no file call
- **THEN** no "session.require_permission" span descends from the "session.execute" span, and the store calls of both permission checks are child spans of the "session.execute" span

#### Scenario: ReadRefusalOnCwdCountedOnce

- **GIVEN** OTel is configured and the principal has execute but not read on cwd
- **WHEN** execute is called and raises `PermissionDeniedError`
- **THEN** the duration histogram has one measurement with error.type = "PermissionDeniedError", for vfs.operation.name = "execute"

#### Scenario: FailedRunTraced

- **GIVEN** OTel is configured and executed code exceeds its timeout
- **WHEN** execute returns a result with `success=False` and `error_type="timeout"`
- **THEN** the "session.execute" span has error status and error.type = "timeout", and no process.exit.code

#### Scenario: NonzeroExitRunTraced

- **GIVEN** OTel is configured and executed bash code reads `/docs/a.md` and then runs `exit 1`
- **WHEN** execute returns a result with `success=False` and `error_type="nonzero_exit"`
- **THEN** the "session.execute" span has error status, error.type = "nonzero_exit", and process.exit.code = 1, and no descendant operation span has error status or error.type

#### Scenario: RefusedInsideRunTraced

- **GIVEN** OTel is configured and executed Python code opens a path the principal may not read
- **WHEN** execute returns a result with `success=False` and `error_type="permission_denied"`
- **THEN** the "session.execute" span carries error.type = "permission_denied", and a descendant operation span carries error.type = "PermissionDeniedError"

#### Scenario: AdminRefusalTraced

- **GIVEN** OTel is configured and the granter is not a grant manager on the path
- **WHEN** the granter calls grant and it raises `PermissionDeniedError`
- **THEN** a span named "access_manager.grant" exists with error status and error.type = "PermissionDeniedError"

### Requirement: OTelMetrics

> Previously: `vfs.operation.name` was the span name without its `vfs.` prefix, when every span name began with `vfs.`.

The system SHALL record one measurement in the `vfs.operation.duration` histogram, in seconds (unit "s"), for every call that creates an operation or maintenance span, whether the call fails or not.
Each measurement SHALL carry `vfs.operation.name`, set to the span name (`OTelSpansOnAllOperations`), and SHALL carry `vfs.namespace` when the span carries it.
A measurement for a failed call SHALL carry `error.type` with the value its span carries; a measurement for a call that does not fail SHALL NOT carry `error.type`.
The system SHOULD emit a blob size histogram, `vfs.blob.size`, in bytes (unit "By").

Serves: identity-enters-at-one-point

#### Scenario: OperationDurationCountsCalls

- **GIVEN** 5 read operations and 3 write operations complete
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has unit "s", a count of 5 for vfs.operation.name = "session.read", and a count of 3 for vfs.operation.name = "session.write"

#### Scenario: FailedCallMeasured

- **GIVEN** 2 reads complete and 1 read of a missing path raises `NotFoundError`
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has a count of 2 for vfs.operation.name = "session.read" without error.type, and a count of 1 for vfs.operation.name = "session.read" with error.type = "NotFoundError"

#### Scenario: FailedRunMeasured

- **GIVEN** one execute run succeeds and one returns `success=False` with `error_type="nonzero_exit"`
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has a count of 1 for vfs.operation.name = "session.execute" without error.type, and a count of 1 for vfs.operation.name = "session.execute" with error.type = "nonzero_exit"

#### Scenario: EveryKindOfCallMeasured

- **GIVEN** a read, a grant, and a gc run complete
- **WHEN** metrics are collected
- **THEN** the vfs.operation.duration histogram has a count of 1 for each of vfs.operation.name = "session.read", "access_manager.grant", and "vfs.gc"

### Requirement: OTelContextPropagation

> Previously: the scenario named the span `vfs.read`.

The system SHALL support OTel context propagation so that agent framework traces can parent-link to the spans of this library.

Serves: identity-enters-at-one-point

#### Scenario: ParentSpanLinked

- **GIVEN** an agent framework creates a parent span
- **WHEN** the agent calls `session.read` within that span context
- **THEN** the "session.read" span is a child of the agent framework's span

### Requirement: AuditLogStateChanges

> Previously: every audit event named a principal, a namespace creation was attributed to a creating principal, and no event recorded a rule removal, an operator act, or the opening of a `Session`.

The system SHALL append an audit event to the metadata store for every state-changing operation: write, delete, rollback, permission change, GC run, copy, move, execute, and namespace creation.
A permission change is a rule that is stored or removed, by a grant manager (access-control `PermissionGranting`, `RuleRemoval`) or by the operator (access-control `OperatorManagesRules`); its event SHALL record the rule's principal and path prefix, whether the rule was stored or removed, and, for a stored rule, its operations and manager limit.
The system SHALL also append one audit event for every `Session` and every `AccessManager` that is opened, attributed to the principal it was opened for; a refused request to open one SHALL append no event.
A rollback to a tombstone version (versioning `RollbackCreatesNewVersion`) SHALL produce one rollback event whose detail records the target version and marks the rollback as a deletion, so a reader of the log can find every deletion without replaying versions.
A move SHALL produce exactly one audit event recording the operation as a single unit: for each file moved, its identity, source path, and destination path; and for each occupant displaced, its identity, its former path, and its trash path.
An execute SHALL produce exactly one audit event recording the invocation as a unit — the principal, the cwd, the provider, and the outcome (success or failure) — distinct from and in addition to the per-operation audit events of any state-changing file operations the executed code performs.
A namespace creation SHALL produce exactly one audit event in the new namespace, carrying the namespace's display name.

Every audit event SHALL be attributed to exactly one actor: a principal, or the operator.
The event of a call on a `Session` or an `AccessManager` SHALL be attributed to the principal of that object.
The event of a call on the `VFS` (a namespace creation, a rule the operator sets or removes, a GC run) SHALL be attributed to the operator, SHALL name no principal as its actor, and SHALL carry an actor name: the label that the integrator passed to the call, or the reserved name `__operator__` when it passed none.
A reader of the log SHALL be able to tell an operator event from a principal event without comparing the actor name with principal ids, so a label that equals a principal id does not attribute the act to that principal.

Serves: identity-enters-at-one-point, operator-manages-rules, review-and-revoke-access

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
- **WHEN** the operator creates a namespace with display name "team-a" and passes no label
- **THEN** exactly one AuditEvent is persisted with operation="create_namespace", namespace_id = the new namespace's id, the operator as its actor with the actor name `__operator__`, and detail containing display_name "team-a"

#### Scenario: RefusedNamespaceCreationNotAudited

- **GIVEN** audit_log_enabled=True and a namespace named "team-a" exists
- **WHEN** the operator tries to create another namespace named "team-a"
- **THEN** the call raises ConflictError and no audit event is persisted for it

#### Scenario: RollbackToTombstoneAuditedAsDeletion

- **GIVEN** audit_log_enabled=True and a live file whose version 2 is a tombstone
- **WHEN** a rollback to version 2 completes
- **THEN** exactly one AuditEvent is persisted with operation="rollback", the new tombstone's version_id, and detail recording version 2 as the target and marking the rollback as a deletion

#### Scenario: RollbackToContentNotMarkedAsDeletion

- **GIVEN** audit_log_enabled=True and a file whose version 1 has content
- **WHEN** a rollback to version 1 completes
- **THEN** the rollback AuditEvent's detail records version 1 as the target and does not mark the rollback as a deletion

#### Scenario: SessionOpeningAudited

- **GIVEN** audit_log_enabled=True, a `Namespace` opened for namespace N, a principal P, and an id U that names no principal
- **WHEN** the `Namespace` opens a `Session` and an `AccessManager` for P, and is then asked for a `Session` for U
- **THEN** two AuditEvents are persisted in N with P as their actor, one with operation="session" and one with operation="access_manager", and the refused request persists none

#### Scenario: OperatorRuleAuditedUnderLabel

- **GIVEN** audit_log_enabled=True, and a principal whose id is the string S
- **WHEN** the operator sets a rule for principal P on `/docs/` with the label "<alice@example.com>", then removes it with the label S, then runs GC with no label
- **THEN** three AuditEvents are persisted with the operator as their actor and the actor names "<alice@example.com>", S, and `__operator__`; the first records a stored rule for P on `/docs/` with its operations, the second records the removal, and none names a principal as its actor

#### Scenario: ManagerRuleRemovalAudited

- **GIVEN** audit_log_enabled=True, and manager Bob, who granted Carol `read` on `/team/docs/`
- **WHEN** Bob removes Carol's rule on `/team/docs/`
- **THEN** exactly one AuditEvent is persisted for the removal, with Bob as its actor, recording Carol and `/team/docs/` and that the rule was removed
