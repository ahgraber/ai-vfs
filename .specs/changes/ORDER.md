# Change Order

Last reviewed: 2026-10-21 (`2026-10-14-sqlite-transaction-isolation` adopted the publish-on-path-ownership requirements from `2026-10-02-operation-journal`)

This file lists the active changes whose order matters, and why.
Refer to a change by its directory name, never by its position in a list.
Update this file when a change is proposed, archived, or reordered.
Delete this file when the remaining changes can apply and sync in any order.

## Sequence

| Change                                    | Starts after                                                                                                                              |
| ----------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `2026-10-14-sqlite-transaction-isolation` | (none)                                                                                                                                    |
| `2026-10-11-operation-telemetry`          | `2026-10-14-sqlite-transaction-isolation` synced                                                                                          |
| `2026-10-12-operation-access-plans`       | `2026-10-11-operation-telemetry` synced                                                                                                   |
| `2026-10-02-operation-journal`            | `2026-10-14-sqlite-transaction-isolation` synced, `2026-10-11-operation-telemetry` synced, `2026-10-12-operation-access-plans` synced     |
| `2026-07-18-posix-filesystem-semantics`   | `2026-10-02-operation-journal` synced                                                                                                     |
| `2026-10-01-monty-v1-migration`           | `2026-10-11-operation-telemetry` synced, `2026-10-14-sqlite-transaction-isolation` synced, `2026-07-18-posix-filesystem-semantics` synced |
| `2026-10-01-demo-ag-ui-chat`              | `2026-10-01-monty-v1-migration` synced                                                                                                    |

## Reasons

### `2026-10-11-operation-telemetry`

- **After `2026-10-14-sqlite-transaction-isolation` (rework):** both edit the VFS operation methods in `src/vfs/vfs.py`, and the worktree has one writer at a time.

### `2026-10-12-operation-access-plans`

- **After `2026-10-11-operation-telemetry` (capability):** operation-telemetry's `@traced` decorator owns each operation's span and metric; this change supplies only the permission checks inside the call.

### `2026-10-02-operation-journal`

- **After `2026-10-14-sqlite-transaction-isolation` (capability):** the journal writes its entries in the same transaction as the state change on a transactional store, which sqlite-transaction-isolation defines; `undo` reads before it writes.
- **After `2026-10-11-operation-telemetry` (rework):** in the other order, operation-telemetry must trace operation-journal's new methods afterward, and journal entries for administrative calls carry no trace ID until it lands.
- **After `2026-10-12-operation-access-plans` (capability):** `undo` composes its permission checks from the per-operation descriptions.

### `2026-07-18-posix-filesystem-semantics`

- **After `2026-10-02-operation-journal` (capability):** undoing `rmdir` depends on the operation journal.

### `2026-10-01-monty-v1-migration`

- **After `2026-10-11-operation-telemetry` (spec text):** `execution`: `ExecutionProtocol`.
- **After `2026-10-14-sqlite-transaction-isolation` (spec text):** `file-operations`: `MoveFile`.
- **After `2026-07-18-posix-filesystem-semantics` (rework):** both changes edit `MoveFile` and `MontyVfsOS`.
  In this order, monty-v1-migration ports the new `mkdir` and `rmdir` to pydantic-monty 1.0 once; in the other order, posix-filesystem-semantics rewrites code that monty-v1-migration has just moved to a new API.

### `2026-10-01-demo-ag-ui-chat`

- **After `2026-10-01-monty-v1-migration` (capability):** the chat depends on the pydantic-ai and `pydantic-ai-harness` versions that monty-v1-migration moves the demo to.

## Shared requirements

- `execution`: `ExecutionProtocol`: `2026-10-01-monty-v1-migration`, `2026-10-11-operation-telemetry`.
- `file-operations`: `MoveFile`: `2026-10-01-monty-v1-migration`, `2026-10-14-sqlite-transaction-isolation`.
- `file-operations`: `PathOperationsTargetPathAtPublish`: `2026-10-02-operation-journal`, `2026-10-14-sqlite-transaction-isolation`.
- `storage`: `PublishConditionedOnPathOwnership`: `2026-10-02-operation-journal`, `2026-10-14-sqlite-transaction-isolation`.

## Not scheduled

| Change                              | Starts when                                                                                    |
| ----------------------------------- | ---------------------------------------------------------------------------------------------- |
| `2026-10-05-search-work-accounting` | A deployment collects ai-vfs metrics, and an operator has a question that this metric answers. |
| `2026-06-30-anchored-editing`       | The user settles its open questions.                                                           |
