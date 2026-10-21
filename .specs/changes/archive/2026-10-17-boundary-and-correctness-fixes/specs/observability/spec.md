# Delta for Observability

## MODIFIED Requirements

### Requirement: AuditLogStateChanges

> Previously: a rollback event did not say whether the rollback deleted the file.

The system SHALL append an audit event to the metadata store for every state-changing operation: write, delete, rollback, permission change, GC run, copy, move, execute, and namespace creation.
A rollback to a tombstone version (versioning `RollbackCreatesNewVersion`) SHALL produce one rollback event whose detail records the target version and marks the rollback as a deletion, so a reader of the log can find every deletion without replaying versions.
A move SHALL produce exactly one audit event recording the operation as a single unit: for each file moved, its identity, source path, and destination path; and for each occupant displaced, its identity, its former path, and its trash path.
An execute SHALL produce exactly one audit event recording the invocation as a unit — the principal, the cwd, the provider, and the outcome (success or failure) — distinct from and in addition to the per-operation audit events of any state-changing file operations the executed code performs.
A namespace creation SHALL produce exactly one audit event in the new namespace, attributed to the creating principal and carrying the namespace's display name.

Serves: history-survives-faults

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
