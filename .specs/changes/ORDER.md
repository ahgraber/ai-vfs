# Recommended order of work

Last reviewed: 2026-10-14.

This file is temporary.
Delete it when the backlog below is complete, or when the remaining changes can be applied in any order.

This file lists the active changes in the order to apply them, and why.
The main constraint is shared spec text.
A change's MODIFIED requirement copies the current text of that requirement, so a change that edits a requirement must sync before the next change that copies it starts.
Otherwise the later sync silently reverts the earlier edit.
Name changes, never positions, when you refer to one; update this file when a change is archived, scoped, or reordered.

## Sequence

| Change                                    | State                                                                                                   | Starts after                           | Why it is here                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------- | -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `2026-10-11-spec-outcomes-not-call-paths` | Proposed                                                                                                | —                                      | Rewords 24 requirements as outcomes across six capabilities. operation-telemetry, operation-journal, and monty-v1-migration copy several of them (`ExecutionProtocol`, `OTelSpansOnAllOperations`, `SessionProxiesVFS`, `FsPortContract`, and the Monty requirements), so they start from the reworded text.                                                                                                                              |
| `2026-10-12-keyword-only-signatures`      | Proposed                                                                                                | spec-outcomes-not-call-paths synced    | Leaves at most one positional parameter per function and puts the path first on `VFS`, a breaking change for callers and store authors. spec-outcomes-not-call-paths rewords requirements that state signatures, so this change edits the reworded text once. Going before operation-telemetry and operation-journal means tracing is written against the final signatures and the journal's new methods are keyword-only from the start. |
| `2026-10-14-sqlite-transaction-isolation` | Proposed                                                                                                | keyword-only-signatures synced         | Makes each SQLite transaction include its reads and retries a stale read, so concurrent work on one SQLite file behaves as on PostgreSQL. It must sync before operation-journal, whose `undo` reads before it writes; after keyword-only-signatures, its new store code is keyword-only from the start. Its storage delta copies the `MetadataTransactions` text that spec-outcomes-not-call-paths rewords.                               |
| `2026-10-11-operation-telemetry`          | Proposed                                                                                                | sqlite-transaction-isolation synced    | Smaller than operation-journal (42 tasks against 49). Its coverage test then makes every new public method of operation-journal traced from the start, and its spans on `grant` and `create_namespace` give those journal entries a trace ID.                                                                                                                                                                                             |
| `2026-10-12-operation-access-plans`       | Draft placeholder: needs scoping                                                                        | operation-telemetry synced             | Makes each operation's permission checks one shared description, so `require_permission` answers as the action does by construction. After spec-outcomes-not-call-paths no requirement names the internal check methods, so it edits little spec text. operation-journal's `undo` composes its checks from these descriptions.                                                                                                            |
| `2026-10-02-operation-journal`            | Proposed; one open question on how refused operations are recorded (decided 2026-10-14 that they are)   | operation-access-plans synced          | Rebases onto the synced baseline. Its `SessionProxiesVFS` delta copies spec-outcomes-not-call-paths' text, and its `MetadataStoreProtocol` delta copies protocol-surface-cleanup's.                                                                                                                                                                                                                                                       |
| `2026-07-18-posix-filesystem-semantics`   | Parking lot: Decision 1 and Q1 to Q5 decided; symlinks and modes open; needs scoping into a full change | operation-journal synced               | Its directory records stop a path from being both a file and a directory, which keeps coming back. Undoing `rmdir` depends on the operation journal. It changes how `move` treats directories, which monty-v1-migration's `MoveFile` delta also edits.                                                                                                                                                                                    |
| `2026-10-01-monty-v1-migration`           | Proposed                                                                                                | posix-filesystem-semantics synced      | Modifies six execution requirements that protocol-surface-cleanup and spec-outcomes-not-call-paths edit, and `MoveFile`, which posix-filesystem-semantics changes. Copy `ExecutionProtocol` again first, because operation-telemetry adds `exit_code`, and `MoveFile`, because sqlite-transaction-isolation rewrites its atomicity rule. It ports posix-filesystem-semantics' `mkdir` and `rmdir` in `MontyVfsOS` to pydantic-monty 1.0.  |
| `2026-10-01-demo-ag-ui-chat`              | Draft placeholder: needs scoping                                                                        | monty-v1-migration synced and archived | Its proposal depends on the pydantic-ai and harness versions that monty-v1-migration moves the demo to.                                                                                                                                                                                                                                                                                                                                   |

## Parallel work

No two changes in the sequence can run at the same time.
Each one edits a requirement or a source file that the next one also edits.

## Not scheduled

Each of these changes waits for a condition, not for a slot in the sequence.

| Change                              | State                       | Start when                                                                                                                                                     |
| ----------------------------------- | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `2026-10-05-search-work-accounting` | Parked                      | A deployment collects ai-vfs metrics, and an operator has a question this metric answers. It follows the units and `error.type` that operation-telemetry sets. |
| `2026-06-30-anchored-editing`       | Exploration; open questions | The user settles its open questions.                                                                                                                           |

## Judgment calls in this order

- **keyword-only-signatures as its own change, before operation-telemetry.**
  operation-telemetry touches every public method too, but pairing a breaking change for every caller with an observability change makes both harder to review and to migrate.
- **operation-telemetry before operation-journal.**
  The reverse also works, but then operation-telemetry must decorate operation-journal's new methods afterward, and journal entries for administrative calls carry no trace ID until operation-telemetry lands.
- **operation-access-plans as its own change, between operation-telemetry and operation-journal.**
  Folding it into operation-journal is possible, in that change's journal-emission group, but it would rewrite every publishing method twice in one change.
  It must precede operation-journal because `undo` composes its checks from the per-operation descriptions.
- **monty-v1-migration after spec-outcomes-not-call-paths.**
  monty-v1-migration does not depend on spec-outcomes-not-call-paths for behavior, only for text: if it went first, spec-outcomes-not-call-paths would have to copy its execution requirements again.
- **posix-filesystem-semantics before monty-v1-migration.**
  Either order conflicts in `MoveFile` and in `MontyVfsOS`.
  Going first lets monty-v1-migration port the new directory operations once, instead of posix-filesystem-semantics rewriting code that monty-v1-migration has just moved to a new API.
