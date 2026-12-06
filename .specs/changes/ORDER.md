# Change Order

Last reviewed: 2026-12-06 (`2026-12-05-sql-server-metadata-store` proposed and placed after `2026-07-18-posix-filesystem-semantics`)

This file lists the active changes whose order matters, and why.
Refer to a change by its directory name, never by its position in a list.
Update this file when a change is proposed, archived, or reordered.
Delete this file when the remaining changes can apply and sync in any order.

## Sequence

| Change                                  | Starts after                                   |
| --------------------------------------- | ---------------------------------------------- |
| `2026-11-10-access-grants-and-identity` | (none)                                         |
| `2026-10-02-operation-journal`          | `2026-11-10-access-grants-and-identity` synced |
| `2026-07-18-posix-filesystem-semantics` | `2026-10-02-operation-journal` synced          |
| `2026-10-01-monty-v1-migration`         | `2026-07-18-posix-filesystem-semantics` synced |
| `2026-12-05-sql-server-metadata-store`  | `2026-07-18-posix-filesystem-semantics` synced |
| `2026-10-01-demo-ag-ui-chat`            | `2026-10-01-monty-v1-migration` synced         |

## Reasons

### `2026-11-10-access-grants-and-identity`

- No active change must come before it: `2026-10-12-operation-access-plans`, whose evaluator it uses, is synced and archived.
- The change has every artifact; it starts when the user approves them and the proposal commit exists.

### `2026-10-02-operation-journal`

- **After `2026-11-10-access-grants-and-identity` (rework):** that change splits `VFS` into `VFS` (the root), `Namespace` (one namespace), `Session`, and `AccessManager`, leaves a principal's operations on `Session` only, names each span `<object>.<method>`, adds an operator actor and rule removal to the audit record, and changes what `admin` means.
  The journal adds `history` and `undo`, fixes the list of operation names, and decides who sees a permission change by `admin` on its path prefix.
  In this order the journal is written once against the final model; in the other order, access-grants-and-identity moves the journal's new methods and amends its public contract after it ships.
  The journal's proposal, design, and delta specs need edits for the new model before it starts (decided with the user on 2026-11-10).

### `2026-07-18-posix-filesystem-semantics`

- **After `2026-10-02-operation-journal` (capability):** undoing `rmdir` depends on the operation journal.

### `2026-10-01-monty-v1-migration`

- **After `2026-07-18-posix-filesystem-semantics` (rework):** both changes edit `MoveFile` and `MontyVfsOS`.
  In this order, monty-v1-migration ports the new `mkdir` and `rmdir` to pydantic-monty 1.0 once; in the other order, posix-filesystem-semantics rewrites code that monty-v1-migration has just moved to a new API.

### `2026-12-05-sql-server-metadata-store`

- **After `2026-07-18-posix-filesystem-semantics` (rework):** `2026-11-10-access-grants-and-identity`, `2026-10-02-operation-journal`, and `2026-07-18-posix-filesystem-semantics` each add migration revisions and tables.
  In this order, this change gives every table a SQL Server column type once; in an earlier position, each of those changes would add SQL Server types and run its contract tests on SQL Server.
- **After `2026-11-10-access-grants-and-identity` (rework):** that change moves the principal operations from `VFS` to `Namespace`, `Session`, and `AccessManager`; this change adds identifier and path-limit checks at the public methods, so it writes them once on the final objects.
- **Shared requirement with `2026-10-02-operation-journal`:** storage `MetadataStoreProtocol`.
  This change syncs later, so it copies the requirement again from the baseline before it starts.
- Its migration revision is numbered after the last revision of the changes before it.
- Placed last by the user on 2026-12-06.
- It has no order relation with `2026-10-01-monty-v1-migration` or `2026-10-01-demo-ag-ui-chat`.

### `2026-10-01-demo-ag-ui-chat`

- **After `2026-10-01-monty-v1-migration` (capability):** the chat depends on the pydantic-ai and `pydantic-ai-harness` versions that monty-v1-migration moves the demo to.

## Not scheduled

| Change                              | Starts when                                                                                    |
| ----------------------------------- | ---------------------------------------------------------------------------------------------- |
| `2026-10-05-search-work-accounting` | A deployment collects ai-vfs metrics, and an operator has a question that this metric answers. |
| `2026-06-30-anchored-editing`       | The user settles its open questions.                                                           |
