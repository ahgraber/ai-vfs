# Change Order

Last reviewed: 2026-10-20 (rewritten to the change-order format after the review of `2026-10-17-boundary-and-correctness-fixes`)

This file lists the active changes whose order matters, and why.
Refer to a change by its directory name, never by its position in a list.
Update this file when a change is proposed, archived, or reordered.
Delete this file when the remaining changes can apply and sync in any order.

## Sequence

| Change                                      | Starts after                                                                                                                                                                              |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `2026-10-17-boundary-and-correctness-fixes` | (none)                                                                                                                                                                                    |
| `2026-10-14-sqlite-transaction-isolation`   | `2026-10-17-boundary-and-correctness-fixes` synced                                                                                                                                        |
| `2026-10-11-operation-telemetry`            | `2026-10-14-sqlite-transaction-isolation` synced                                                                                                                                          |
| `2026-10-12-operation-access-plans`         | `2026-10-11-operation-telemetry` synced                                                                                                                                                   |
| `2026-10-02-operation-journal`              | `2026-10-17-boundary-and-correctness-fixes` synced, `2026-10-14-sqlite-transaction-isolation` synced, `2026-10-11-operation-telemetry` synced, `2026-10-12-operation-access-plans` synced |
| `2026-07-18-posix-filesystem-semantics`     | `2026-10-02-operation-journal` synced                                                                                                                                                     |
| `2026-10-01-monty-v1-migration`             | `2026-10-11-operation-telemetry` synced, `2026-10-14-sqlite-transaction-isolation` synced, `2026-07-18-posix-filesystem-semantics` synced                                                 |
| `2026-10-01-demo-ag-ui-chat`                | `2026-10-01-monty-v1-migration` synced                                                                                                                                                    |

## Reasons

### `2026-10-14-sqlite-transaction-isolation`

- **After `2026-10-17-boundary-and-correctness-fixes` (rework):** both change the SQL store's write paths, where boundary-and-correctness-fixes translates integrity errors and makes the artifact update one statement.
  In the other order, boundary-and-correctness-fixes would rework those writes inside the new transactions; the user chose to apply it first.

### `2026-10-11-operation-telemetry`

- **After `2026-10-14-sqlite-transaction-isolation` (rework):** both edit the VFS operation methods in `src/vfs/vfs.py`, and the worktree has one writer at a time.

### `2026-10-12-operation-access-plans`

- **After `2026-10-11-operation-telemetry` (capability):** operation-telemetry's `@traced` decorator owns each operation's span and metric; this change supplies only the permission checks inside the call.

### `2026-10-02-operation-journal`

- **After `2026-10-17-boundary-and-correctness-fixes` (spec text):** `storage`: `MetadataStoreProtocol`; `observability`: `AuditLogStateChanges`.
- **After `2026-10-17-boundary-and-correctness-fixes` (capability):** a rollback to a deleted version deletes the file and needs delete permission, and a delete of a deleted file raises `NotFoundError`.
  The `UndoOperation` permission clause, which needs only write to restore a deleted version, and the design's claim that a deleted version cannot be rolled back to, must match that behavior.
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
- `observability`: `AuditLogStateChanges`: `2026-10-02-operation-journal`, `2026-10-17-boundary-and-correctness-fixes`.
- `storage`: `MetadataStoreProtocol`: `2026-10-02-operation-journal`, `2026-10-17-boundary-and-correctness-fixes`.

## Not scheduled

| Change                              | Starts when                                                                                    |
| ----------------------------------- | ---------------------------------------------------------------------------------------------- |
| `2026-10-05-search-work-accounting` | A deployment collects ai-vfs metrics, and an operator has a question that this metric answers. |
| `2026-06-30-anchored-editing`       | The user settles its open questions.                                                           |
