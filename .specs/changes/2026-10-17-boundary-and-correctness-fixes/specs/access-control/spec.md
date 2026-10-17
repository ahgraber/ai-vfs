# Delta for Access Control

## MODIFIED Requirements

### Requirement: PermissionGranting

> Previously: a grant naming an operation outside the defined set was stored and granted nothing.

The system SHALL allow principals with admin permission on a path prefix to grant or modify permissions on that subtree.
The system SHALL deny permission-granting attempts by principals that lack admin on the target subtree.
The system SHALL refuse a grant that names an operation outside the operation types (`OperationGranularity`) with `ValueError`, before the admin check and before any storage access; the message SHALL name each unknown operation.
The system SHALL refuse a grant whose path prefix lies in the trash prefix (file-operations `TrashPrefix`) with `ValueError`, before the admin check and before any storage access, because a trash entry keeps the access of the path it held before displacement (`InvisiblePruning`).
The message SHALL tell the caller to restore the file by moving it out of the trash and to grant access on the path it was restored to; for a prefix that names a trash entry it SHALL name the entry's file name, and it SHALL name no other path.
A path prefix that only resembles the trash prefix (`/.trashy/`, `/x/.trash/`) SHALL be granted as usual.
The system SHALL provide a one-time bootstrap mechanism to create the initial admin in an empty namespace, since admin-gated granting is otherwise unreachable from a permissionless starting state.

Serves: vfs-errors-at-the-boundary

#### Scenario: GrantPermission

- **GIVEN** a principal with admin on /
- **WHEN** that principal grants read+write on /workspace/ to another principal
- **THEN** the other principal can read and write under /workspace/

#### Scenario: NonAdminCannotGrant

- **GIVEN** a principal with read+write but no admin on /workspace/
- **WHEN** that principal attempts to grant any operation on /workspace/ to another principal
- **THEN** a PermissionDeniedError is raised and the permissions table is unchanged

#### Scenario: TrashGrantRefused

- **GIVEN** any principal, with or without admin anywhere
- **WHEN** it grants any operation on `/.trash`, `/.trash/`, `/.trash/<id>/`, or `/.trash/<id>/plan.md`
- **THEN** `ValueError` is raised before any storage access, no permission is stored, and for `/.trash/<id>/plan.md` the message reads "plan.md is in the trash.
  Restore it by moving it out of the trash, then grant access on the path you restored it to."

#### Scenario: GrantBesideTrashAccepted

- **GIVEN** a principal with admin on /
- **WHEN** it grants read on `/.trashy/` to another principal
- **THEN** the grant is stored

#### Scenario: BootstrapInitialAdmin

- **GIVEN** a namespace with no admin principals
- **WHEN** a caller invokes the bootstrap mechanism to grant admin on / to a principal
- **THEN** that principal holds admin on / and can subsequently grant further permissions via the normal admin-gated path
- **AND** subsequent bootstrap invocations on the same namespace are rejected (single-use guard)

#### Scenario: UnknownOperationRefused

- **GIVEN** a principal with admin on /
- **WHEN** it grants operations `read` and `erase` on `/workspace/` to another principal
- **THEN** `ValueError` naming `erase` is raised, and no permission is stored
