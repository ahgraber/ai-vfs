# Proposal: Concurrent publish retry for rollback and delete

## Intent

`write` and `copy` retry when a racing writer takes the next version number (`VersionCollisionError`), so two concurrent publishers both succeed.
`rollback` and `delete` do not retry.
When an agent rolls back or deletes a file while another agent writes to it, the rollback or delete fails with `VersionCollisionError`, an error the store raises so that the VFS layer retries it (`storage/spec.md`, `NoCASVersionCollision`).
The failure is visible exactly when recovery matters most: an undo during concurrent activity.

## User Stories

### Story: recoverable-under-contention

As a builder or operator embedding several agents over shared files, I want rollback and delete to succeed while other agents write to the same file, so that undoing a bad write never fails just because another agent was active.

Ladders to `NORTH-STAR.md` defining bet 2, "Trust is a feature": every change is reversible.

## Scope

In scope:

- **file-operations** — `OptimisticConcurrency`: the bounded collision retry applies to every operation that publishes a version without `expected_version` (`write`, `copy`, `rollback`, `delete`); a rollback whose path now holds a different file raises `ConflictError`.

Out of scope:

- An `expected_version` parameter on `rollback` or `delete`.
- Changes to the store-level `NoCASVersionCollision` contract.

## Approach

Give `rollback` and `delete` the bounded read-compute-put loop that `write` and `copy` use.
Each retry re-reads the file and numbers the new version on top of the racing writer's version.
`rollback` checks that the path still holds the same file before it restores; `delete` acts on whatever file holds the path, as `rm` does.
