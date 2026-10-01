# Proposal: One guarded file path for sandboxed code

## Intent

Sandboxed code reaches files through two surfaces: the shell verbs on `FsOperations` and the generic whole-file operations on the FS-port.
Both count every call against the run's operation budget, and both refuse reads above `max_read_bytes`.
`FsOperations` also carries three fields, `read`, `stat`, and `delete`, from before the FS-port existed.
They skip the operation budget, and `read` skips the size limit.
No provider or test calls them; the FS-port serves every whole-file read, stat, and delete that Monty and just-bash perform.
Because `FsOperations` is exported, a provider written against the public API could pass these fields to agent code and bypass the sandbox limits.

## User Stories

### Story: limits-hold-for-every-provider

As a builder who writes or configures an execution provider, I want every file operation that the execution layer offers to count against the run's budget and size limits, so that a provider cannot give agent code an unlimited read or delete by passing along a field it found on a public type.

Ladders to `NORTH-STAR.md` defining bet 2, "Trust is a feature": changes are contained.

## Scope

In scope:

- **execution** — `FsOperationsFactory`: `FsOperations` exposes only the ten shell verbs and the run diagnostics; the `read`, `stat`, and `delete` fields are removed.

Out of scope:

- The FS-port, which keeps its guarded `read`, `stat`, and `delete`.
- New sandbox shell verbs such as `rm` or `stat`.

## Approach

Delete the three fields, their three unguarded implementations, and the factory wiring.
Pin the field set with a test so an unguarded field cannot return unnoticed.
