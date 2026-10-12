# Proposal: Keyword-only signatures

> DRAFT placeholder. Scope, stories, and decisions are pending scoping with the user. Do not write delta specs, design, or tasks from this draft.
>
> Starts after `2026-10-11-spec-outcomes-not-call-paths` is synced, and must sync before `2026-10-11-operation-telemetry` starts.

## Intent

Most public `VFS`, `Session`, and store protocol methods take two or more required arguments by position, such as `vfs.read(namespace_id, path, *, principal_id)` and `vfs.move(namespace_id, src, dst, *, principal_id)`.
A caller cannot tell from the call whether the values match the signature, and a swapped or misplaced value reaches the method as a wrong value: two values of the same type bind silently, and values of different types fail later, inside the method, unless the method checks types itself.
The protocol-surface-cleanup change states only that optional arguments are keyword-only (file-operations `KeywordOnlyArguments`, storage `MetadataStoreProtocol` and `BlobStoreProtocol`).
This change makes almost every parameter keyword-only, following the project rule in `AGENTS.md`.

## User Stories

To write when scoping.
Candidate: a library caller or store author whose call names every value, so a wrong value is refused at the call.

## Scope

**In scope (to confirm when scoping):**

- A positional parameter only where a method takes a single argument, or a single required argument with every other argument optional.
- A method that replicates an existing interface keeps that interface's positional signature, for example the sandbox's shell commands.
- Public surfaces: `VFS`, `Session`, the `MetadataStore` and `BlobStore` protocols and their stores, and the `NativeTextSearch` capability.
- Internal functions and methods across `src/` (decided with the user on 2026-10-12).
- Every call site in `src/`, `tests/`, `demo/`, `notebooks/`, the README, and the tour.
- A breaking-change entry in the CHANGELOG with the migration for callers and store authors.

**Decided with the user on 2026-10-12:**

- The spec states the general rule, replacing the optional-arguments rule in file-operations `KeywordOnlyArguments` and the storage protocol requirements.

**Open questions:**

- Whether a lint rule enforces the rule, so new code cannot drift from it.

## Placement

It follows spec-outcomes-not-call-paths, whose deltas copy requirements that state signatures (`SessionSearch`, `SessionProxiesVFS`, `VfsExecutePermission`), so this change edits the reworded text once.
It precedes operation-telemetry, so that tracing and its coverage tests are written against the final signatures, and operation-journal, so that the journal's new public methods are keyword-only from the start.
