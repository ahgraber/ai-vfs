# Execution — Delta Spec

> Change: `2026-09-19-scale-hardening`
> Date: 2026-09-19

## MODIFIED Requirements

### Requirement: FsPortContract

> Previously: the FS-port had no `move`; a sandbox rename raised an unsupported-operation error.

The system SHALL define an **FS-port**: an async, path-based filesystem interface, backed by a `Session`, exposing whole-file `read`, `write`, `list`, `stat`, `exists`, `delete`, and `move`, plus `mkdir` as a no-op over implicit directories.
`move(src, dst, replace=False)` SHALL have the `vfs.move` contract (file-operations `MoveFile`): identity and history follow the file, an occupied destination is refused unless `replace` is set, and a directory-style source moves the subtree.
Every FS-port operation SHALL route through the bound `Session`, so the principal's permissions are enforced and state-changing operations are audited exactly as for direct VFS calls.
The FS-port SHALL NOT expose the host operating system's filesystem.
A filesystem operation that has no VFS equivalent — symbolic links, permission-mode changes, modification-time changes — SHALL raise an unsupported-operation error rather than silently succeed.
When constructed with a `ResourceLimits` and a shared operation counter (as `vfs.execute` does for a sandboxed run), the FS-port SHALL charge each operation against the counter and SHALL refuse a read whose target exceeds `max_read_bytes` (checked via `stat` before the blob is fetched) or a write whose payload exceeds `max_write_bytes`, raising `ResourceLimitExceededError` — so a sandbox using the native mount is governed identically to the injected verbs.

Serves: rename-from-the-sandbox

#### Scenario: FsPortReadWriteRouteThroughSession

- **GIVEN** an FS-port bound to a `(namespace, principal)` with read+write permission
- **WHEN** `write` then `read` are called for a path
- **THEN** the write creates a new VFS version and the read returns its content — both subject
  to the principal's permission checks

#### Scenario: FsPortRejectsUnauthorizedPath

- **GIVEN** an FS-port whose principal lacks read permission on a path
- **WHEN** `read` is called for that path
- **THEN** `PermissionDeniedError` is raised

#### Scenario: FsPortMkdirIsNoOp

- **GIVEN** an FS-port over the VFS (directories are implicit prefixes)
- **WHEN** `mkdir` is called for a path
- **THEN** the call succeeds without creating a directory entity, and writing a file under that
  prefix later still works

#### Scenario: FsPortUnsupportedOperationRaises

- **GIVEN** an FS-port
- **WHEN** a symlink, mode-change, or mtime-change operation is requested
- **THEN** an unsupported-operation error is raised (the operation is not silently accepted)

#### Scenario: FsPortEnforcesResourceLimits

- **GIVEN** an FS-port constructed with `ResourceLimits(max_read_bytes=N)` and a shared counter
- **WHEN** a read targets a file larger than `N` bytes
- **THEN** `ResourceLimitExceededError` is raised before the blob is fetched, and the operation is charged against the shared budget

#### Scenario: FsPortMoveKeepsHistory

- **GIVEN** an FS-port whose principal has read, delete, and write permission, and a file at `/a.md` with three versions
- **WHEN** `move("/a.md", "/b.md")` is called
- **THEN** `/b.md` has the same identity and three versions, `/a.md` is absent, the operation is charged against the shared budget, and one move audit event is recorded

#### Scenario: FsPortMoveRefusesOccupiedDestination

- **GIVEN** an FS-port and live files at `/a.md` and `/b.md`
- **WHEN** `move("/a.md", "/b.md")` is called without `replace`
- **THEN** `DestinationExistsError` is raised and both files are unchanged

### Requirement: MontyNativeFilesystemMount

> Previously: `os.rename` / `Path.rename` raised an unsupported-operation error inside the sandbox.

The system SHALL mount the FS-port into the Monty sandbox so that the sandboxed code's native filesystem operations (`open`, `pathlib.Path`, `os` path calls) resolve to FS-port operations on the governed VFS.
The mount SHALL be an interpreter-level virtual filesystem — a proxy into the VFS — and SHALL NOT attach or expose any host operating-system filesystem to the sandbox.
Every rename verb the sandbox exposes SHALL resolve to `FsPort.move` without `replace`, so a sandboxed rename never displaces an occupant.
The sandbox interpreter exposes one rename verb, `Path.rename`; it provides neither `Path.replace` nor `os.rename` / `os.replace`, so sandboxed code has no replacing form.
The replacing form is reachable through `FsPort.move(replace=True)` and the just-bash `mv -f` builtin (`JustBashProvider`).
Because Monty dispatches these filesystem callbacks off the host event-loop thread, the mount SHALL bridge each synchronous callback to the asynchronous FS-port without blocking the host event loop and without losing the VFS's permission and audit enforcement.
A VFS error raised inside a bridged callback (e.g. `PermissionDeniedError`, `NotFoundError`, `DestinationExistsError`) SHALL retain its identity through Monty's exception downcast, so `vfs.execute`'s error-translation table maps it to its structured `error_type` rather than a generic provider/internal error.

Serves: rename-from-the-sandbox

#### Scenario: NativeOpenReadsVfsFile

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** sandboxed Monty code calls `open("/path").read()` (or `Path("/path").read_text()`)
- **THEN** the VFS file's current content is returned to the sandbox

#### Scenario: NativeWritePersistsVersion

- **GIVEN** the principal has write permission on a path
- **WHEN** sandboxed Monty code writes to that path via native filesystem calls — both
  `open(path, "w").write(...)` (the append-callback path) and `pathlib.Path.write_text`
- **THEN** a new VFS version is created with the written content

#### Scenario: MountEnforcesPermissions

- **GIVEN** the principal lacks read permission on a path
- **WHEN** sandboxed code attempts a native read of that path
- **THEN** the read fails (permission denied); the mount does not bypass access control

#### Scenario: NativeMountDenialTranslatesToPermissionDenied

- **GIVEN** a principal that lacks read permission on a path
- **WHEN** sandbox code performs a native read of it through the mount and the resulting failure
  reaches `vfs.execute`
- **THEN** the structured result has `error_type="permission_denied"` (the VFS error survived
  Monty's downcast), not `provider_error`/`internal_error`, and `error_message` carries no host path

#### Scenario: MountDoesNotExposeHostFilesystem

- **GIVEN** a mounted sandbox
- **WHEN** sandboxed code attempts to read a host path that is not a VFS path
- **THEN** the host filesystem is not reachable through the mount

#### Scenario: HostEventLoopNotBlockedDuringNativeFsCalls

- **GIVEN** a concurrent `asyncio.Task` recording heartbeat ticks
- **WHEN** sandboxed code performs native filesystem operations through the mount
- **THEN** the heartbeat task keeps ticking (the host event loop is not blocked by the bridge)

#### Scenario: NativeRenameRefusesOccupiedDestination

- **GIVEN** live VFS files at `/a.md` and `/b.md` and a principal with the needed permissions
- **WHEN** sandboxed code calls `Path("/a.md").rename("/b.md")`
- **THEN** the call fails, both files are unchanged, and the structured result reaching `vfs.execute` carries a destination-exists `error_type`, not `internal_error`

#### Scenario: NativeReplaceIsNotAvailableInSandbox

- **GIVEN** live VFS files at `/a.md` and `/b.md`
- **WHEN** sandboxed code calls `Path("/a.md").replace("/b.md")`
- **THEN** the call fails and both files are unchanged — the replacing form is not silently
  accepted, and no occupant is displaced

### Requirement: JustBashProvider

> Previously: `mv` had no VFS equivalent and raised unsupported.

The system SHALL provide a just-bash execution provider that runs bash over the governed VFS by injecting an FS-port-backed filesystem, so that bash builtins (`cat`, `ls`, pipes, redirection) operate on VFS files with the principal's permissions enforced.
The provider SHALL replace the `grep`, `find`, and `glob` builtins so they resolve to the VFS search index — parity with the Monty search verbs — rather than brute-force file enumeration.
`mv SRC DST` SHALL resolve to `FsPort.move` without `replace`; `mv -f SRC DST` SHALL resolve to `FsPort.move` with `replace`.
Filesystem operations with no VFS equivalent SHALL raise unsupported, consistent with the FS-port.
When a script runs to completion but exits non-zero, the provider SHALL return `ExecutionResult(success=False, error_type="nonzero_exit")` carrying the script's stderr in `error_message` (and stdout in `output`), so a failing command is not reported as a success.

Serves: rename-from-the-sandbox

#### Scenario: BashCatReadsVfsFile

- **GIVEN** a file exists in the VFS and the principal has read permission
- **WHEN** sandboxed bash runs `cat /path`
- **THEN** the VFS file's current content is produced on stdout

#### Scenario: BashWritePersistsVersion

- **GIVEN** the principal has write permission
- **WHEN** sandboxed bash writes a file (e.g. redirection `> /path`)
- **THEN** a new VFS version is created with the written content

#### Scenario: GrepRoutesToSearchIndex

- **GIVEN** a metadata store exposing the native search index and matching indexed files
- **WHEN** sandboxed bash runs `grep PATTERN /scope`
- **THEN** results come from the VFS search index (the overridden builtin), not brute-force
  enumeration of every file

#### Scenario: BashRespectsPermissions

- **GIVEN** the principal lacks read permission on a path
- **WHEN** sandboxed bash runs `cat` on that path
- **THEN** the read is denied; the bash provider does not bypass access control

#### Scenario: BashNonZeroExitReportsFailure

- **GIVEN** the principal has execute permission
- **WHEN** sandboxed bash runs a script that writes to stderr and exits non-zero
- **THEN** `ExecutionResult(success=False, error_type="nonzero_exit")` is returned with the stderr in `error_message`

#### Scenario: BashMvRefusesOccupiedDestination

- **GIVEN** live VFS files at `/a.md` and `/b.md`
- **WHEN** sandboxed bash runs `mv /a.md /b.md`
- **THEN** the command exits non-zero with a destination-exists message on stderr and both files are unchanged

#### Scenario: BashMvForceReplaces

- **GIVEN** live VFS files at `/a.md` (three versions) and `/b.md`
- **WHEN** sandboxed bash runs `mv -f /a.md /b.md`
- **THEN** `/b.md` is the file formerly at `/a.md` with its three versions, and the former `/b.md` is live at its trash path `/.trash/<id>/b.md`
