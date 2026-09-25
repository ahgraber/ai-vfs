# Observability — Delta Spec

> Change: `2026-09-19-scale-hardening`
> Date: 2026-09-19

## MODIFIED Requirements

### Requirement: AuditLogStateChanges

> Previously: a move event recorded "the destination version it created and the source path it moved from"; a move now creates no version and may displace an occupant or rename a subtree.

<!-- modified-removes: MoveAudited -->

The system SHALL append an audit event to the metadata store for every state-changing operation: write, delete, rollback, permission change, GC run, copy, move, and execute.
A move SHALL produce exactly one audit event recording the operation as a single unit: for each file moved, its identity, source path, and destination path; and for each occupant displaced, its identity, its former path, and its trash path.
An execute SHALL produce exactly one audit event recording the invocation as a unit — the principal, the cwd, the provider, and the outcome (success or failure) — distinct from and in addition to the per-operation audit events of any state-changing file operations the executed code performs.

Serves: history-survives-reorganization, no-accidental-clobber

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
