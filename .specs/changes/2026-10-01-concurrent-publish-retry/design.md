# Design: Concurrent publish retry for rollback and delete

## Context

The store translates a duplicate `(file_id, version_number)` into `VersionCollisionError` so the VFS layer can retry (`storage/spec.md`, `NoCASVersionCollision`).
`write` and `copy` re-read the file and recompute the version number on each attempt.
`rollback` computed the version number once before its loop, and `delete` had no loop.
Both stores already support compare-and-swap on the current version number (`put_version(..., expected_version=N)`): SQL updates the pointer only where it still equals N, before inserting the version; MongoDB inserts the version, updates the pointer only where it equals N, and deletes the inserted version when nothing matched.
Without `expected_version`, both stores move the pointer unconditionally, and the `(file_id, version_number)` uniqueness check stops a stale writer only while the number it reuses still exists; GC retention can reclaim it.

## Decisions

### RetryEveryUnguardedPublish

Every operation that publishes a version without `expected_version` retries a version-number collision with the same bound (`_MAX_PUBLISH_ATTEMPTS`, 5 attempts), re-reading the file on each attempt.

- **Rationale:** a racing writer is the normal case for agents that share files; the caller of an unguarded publish has asked for last-writer-wins, and failing on a collision leaks a store-internal retry signal to the caller.
- **Alternative rejected:** raise `VersionCollisionError` and let the caller retry.
  Every caller would need the same loop, and the demo `undo` tool would surface it as an unhandled tool error.

### PublishOnObservedHead

Every publish passes the current version number its attempt read (0 for a file the attempt creates) as `expected_version` to the store.
When the caller passed no `expected_version`, a `ConflictError` from that check means another version became current first: the VFS re-reads and retries, counting the attempt against the same budget, and raises `VersionCollisionError` when the budget is spent.
When the caller passed `expected_version`, the check uses the caller's value and a mismatch raises `ConflictError`, as before.

- **Rationale:** the stores already implement the conditional pointer update; using it for every publish closes the lost update by a writer whose current version went stale with no store or schema change, and the version a publish read becomes its predecessor by construction, which the operation-journal change records.
- **Alternative rejected:** never reuse a reclaimed version number (a per-file high-water mark).
  It stops the duplicate insert but still lets a slow publish move the pointer past a version that became current after the read.

### CreateRaceRetries

When a `write` or `copy` without `expected_version` finds its path free and another writer creates the file first, the store's `DestinationExistsError` from creating the file record becomes `VersionCollisionError`, so the retry loop re-reads the path and publishes the next version of the other writer's file.
With `expected_version`, `DestinationExistsError` reaches the caller as before.

- **Rationale:** creating a file is the version-0 case of the same race the requirement covers; last-writer-wins callers expect both writes to succeed.

### ConflictErrorNamesNoVersions

The `ConcurrentWriteConflict` scenario asserts that a `ConflictError` is raised and that no version is created.
The baseline scenario also said the error carries `expected=1, actual=2`; `ConflictError` has no such fields, and no backend's message names both numbers.

- **Rationale:** decided with the user on 2026-10-06, after verification.
  Nothing reads the two numbers, and adding fields to every raise site is not this change's scope.
  The baseline wording is a baseline error, listed separately at sync.
- **Alternative considered:** add `expected` and `actual` attributes to `ConflictError`: rejected; no caller needs them.

### RollbackChecksFileIdentity

A rollback retry raises `ConflictError` when the path holds a different file than the first attempt read; a delete retry acts on whatever file holds the path.

- **Rationale:** the rollback target is a version of one file identity.
  Restoring it into a file that replaced the original at the same path would write one file's history into another.
  A delete addresses a path, like POSIX `unlink`, so the file at the path at publish time is the one it removes.
- **Alternative rejected:** retry rollback by path alone.
  It restores content into a file the caller never targeted.
