# Design: Concurrent publish retry for rollback and delete

## Context

The store translates a duplicate `(file_id, version_number)` into `VersionCollisionError` so the VFS layer can retry (`storage/spec.md`, `NoCASVersionCollision`).
`write` and `copy` re-read the file and recompute the version number on each attempt.
`rollback` computed the version number once before its loop, and `delete` had no loop.

## Decisions

### RetryEveryUnguardedPublish

Every operation that publishes a version without `expected_version` retries a version-number collision with the same bound (`_MAX_WRITE_RETRIES`, 5 attempts), re-reading the file on each attempt.

- **Rationale:** a racing writer is the normal case for agents that share files; the caller of an unguarded publish has asked for last-writer-wins, and failing on a collision leaks a store-internal retry signal to the caller.
- **Alternative rejected:** raise `VersionCollisionError` and let the caller retry.
  Every caller would need the same loop, and the demo `undo` tool would surface it as an unhandled tool error.

### RollbackChecksFileIdentity

A rollback retry raises `ConflictError` when the path holds a different file than the first attempt read; a delete retry acts on whatever file holds the path.

- **Rationale:** the rollback target is a version of one file identity.
  Restoring it into a file that replaced the original at the same path would write one file's history into another.
  A delete addresses a path, like POSIX `unlink`, so the file at the path at publish time is the one it removes.
- **Alternative rejected:** retry rollback by path alone.
  It restores content into a file the caller never targeted.
