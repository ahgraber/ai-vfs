# Proposal: Concurrent publish retry for rollback and delete, and publish only on the observed current version

## Intent

`write` and `copy` retry when a racing writer takes the next version number (`VersionCollisionError`), so two concurrent publishers both succeed.
`rollback` and `delete` do not retry.
When an agent rolls back or deletes a file while another agent writes to it, the rollback or delete fails with `VersionCollisionError`, an error the store raises so that the VFS layer retries it (`storage/spec.md`, `NoCASVersionCollision`).
The failure is visible exactly when recovery matters most: an undo during concurrent activity.

A publish without `expected_version` also moves the file's current-version pointer without checking what it points at.
A writer that read version 2 and paused while other writers published 3 and 4, and GC then reclaimed 2 and 3, inserts its version 3 (the number is free again) and moves the pointer back from 4 to 3.
The file then gives a split view with no error: `read` still returns version 4, the highest number, while `stat`, listings, and search report version 3 as current.

## User Stories

### Story: recoverable-under-contention

As a builder or operator embedding several agents over shared files, I want rollback and delete to succeed while other agents write to the same file, so that undoing a bad write never fails just because another agent was active.

Ladders to `NORTH-STAR.md` principle 2, "Trust is a feature": every change is reversible.

### Story: no-silent-overwrite-of-newer-work

As a builder or operator embedding several agents over shared files, I want a delayed write never to replace a newer version as the current one, so that the current content of a file is always the last publish that saw it.

Ladders to `NORTH-STAR.md` defining bet 2, "Trust is a feature": changes are attributable and contained, and none is undone silently.

## Scope

In scope:

- **file-operations** — `OptimisticConcurrency`: the bounded collision retry applies to every operation that publishes a version without `expected_version` (`write`, `copy`, `rollback`, `delete`); a rollback whose path now holds a different file raises `ConflictError`; every publish without `expected_version` advances the current version only from the version it read, retrying when another version became current first; and the second of two writers creating the same new path retries onto the file the first created.

Out of scope:

- An `expected_version` parameter on `rollback` or `delete`.
- Changes to the store-level `NoCASVersionCollision` contract.

## Approach

Give `rollback` and `delete` the bounded read-compute-put loop that `write` and `copy` use.
Each retry re-reads the file and numbers the new version on top of the racing writer's version.
`rollback` checks that the path still holds the same file before it restores; `delete` acts on whatever file holds the path, as `rm` does.
Every publish passes the version number it read as the compare-and-swap value the store already supports for `expected_version`; when the caller did not ask for compare-and-swap, a mismatch makes the VFS re-read and retry within the same budget.
