# Proposal: Operation journal

## Intent

`NORTH-STAR.md` principle 2 (trust) requires that every agent change be reversible and attributable.
Today that holds per file: the version chain is an append-only history of content, and `rollback` restores any retained version.
It does not hold per operation or per namespace.
A move creates no version and the file's path is a mutable attribute, so a subtree move, a `replace` move that displaced an occupant, or everything one agent did in an afternoon can only be reversed by hand, file by file, from knowledge the library does not expose.
The audit log already records most of what such a reversal needs, but it is a side channel: it is appended after the state change commits, it is optional, it is ordered only by host timestamps, and the `MetadataStore` protocol cannot read it back.

This change promotes the audit log to an operation journal: an ordered, readable record of every state change in a namespace, written with the state change wherever the backend can do so, carrying what an inverse operation needs.
Versions remain the authority on content.
The journal becomes the authority on operations and on path history, which versions do not hold.
Neither can be rebuilt from the other; both are durable data.
On that foundation the change adds one primitive, `undo` of a journal entry, from which operation-level and run-level reversal compose.

## User Stories

### Story: undo-an-operation

As a builder embedding agents over shared files, I want to reverse one recorded operation (a write, delete, rollback, copy, or move, including a subtree move that displaced occupants) as a unit, so that an agent's mistake is undone the way it was made, not reconstructed file by file.

Ladders to `NORTH-STAR.md` principle 2 (trust): every change is reversible.

### Story: undo-an-agents-work

As an operator, I want to reverse a bounded run of work in a namespace (the entries of one `execute` invocation, or the entries of one principal between two points in the journal), so that a bad run is recoverable without hand reconstruction.

Ladders to `NORTH-STAR.md` principle 2 (trust): reversible and contained.

### Story: account-for-what-happened

As an operator or builder, I want to read the ordered record of state changes in a namespace through the library, pruned to what my principal may see, so that I can answer "what did the agent do?"
without querying the database directly.

Ladders to `NORTH-STAR.md` principle 2 (trust): attributable.

### Story: see-refused-attempts

As an operator, I want a record of the operations a principal attempted and was refused, so that I can see an agent reaching past its grants, not only the changes it made.

Ladders to `NORTH-STAR.md` principle 2 (trust): attributable.
Added with decision 10 on 2026-10-14.

## Scope

Capabilities are listed in build order.

**In scope:**

- **journal** (new capability): the contract for the journal.
  An entry is a header (order key, namespace, principal, operation, timestamp, invocation, trace) plus typed effect records, one per file identity the operation changed, each holding the identity's state before and after (version, path, former path, deleted flag).
  Namespace order at the contract floor; co-write with the state change on transactional stores and best effort on the document floor; a coverage marker per namespace; correlation of entries produced inside an `execute` invocation; a paged, permission-pruned read operation with filters by order key, principal, and invocation.
  The audit requirements now in `observability` move here.
- **storage**: `MetadataStore` additions: append an entry and its effects inside the caller's transaction, allocate the namespace order key, read entries and effects by namespace with the three filters; a Postgres migration and required-revision bump; a SQLite schema-adoption path; MongoDB counters and indexes that exclude legacy events; a payload format version on every entry.
  Prerequisite, delivered by `2026-10-01-concurrent-publish-retry`: the no-CAS publish path publishes only on the head it observed (the lost update described under Approach).
  This change builds on that fix; it does not carry it.
- **file-operations**: `undo(entry)`: invert one entry's recorded effects, dispatching each inverse on the identity's recorded prior state; refuse with `ConflictError` when an identity's current state is neither the entry's recorded after-state nor a state reached only through later undo entries; atomic on transactional stores and non-destructive on the document floor; journal the undo as an entry with its own effects.
  Path-addressed operations (`write`, `copy` destination, `delete`) publish only onto the file that still owns the named path, re-resolving after a concurrent move.
  Session proxies for `history` and `undo`.
- **session**: `history` and `undo` proxied with the session's namespace and principal.
- **observability**: REMOVED audit requirements (relocated to `journal`); OTel requirements unchanged; `AuditOTelCorrelation` moves with the audit requirements.
- **config**: `audit_log_enabled` removed; a set `AIFS_AUDIT_LOG_ENABLED` fails startup with a message naming the removal, so the old switch is never silently ignored.
- Public API: `vfs.history`, `vfs.undo`, `Session.history`, `Session.undo`; `AuditEvent` gains the order key, invocation, format version, and effects.

**Out of scope:**

- Reconstructing a namespace listing at a point in time.
  The journal's path history makes it possible for paths; content at that time is available only while retention keeps the version.
  The query and its index are a later change.
- Journal archival or rotation (still deferred, as in `AuditLogAppendOnly`).
- Pinning versions or blobs that a journal entry references.
  Retention is unchanged; an inverse whose input was reclaimed fails and says so.
- Undo of permission changes, namespace creation, or GC runs.
  They are journaled but not invertible through `undo`.
- A distinct `redo` operation (redo is `undo` of an undo entry), a `force` option on `undo`, and automatic reversal of another principal's work.
- A session identity.
  Runs are selected by invocation or by principal between two order keys.
- Changing the per-file version model: `MoveCreatesNoVersion`, `RollbackCreatesNewVersion`, and the meaning of `parent_version_id` are unchanged.
- Tailing the journal from an external consumer, gap repair for such a consumer, and event-sourced projections.
- Requiring MongoDB replica-set transactions, or holding a database transaction across an `execute` invocation.

## Approach

The design turns on one question: what must the journal guarantee that the audit log does not, and what does each guarantee cost on each backend family?
This section records the reasoning; `design.md` will carry the decisions.

### Order

Each entry carries a namespace-wide order key.
The contract floor is a total order per namespace in allocation order, with gaps permitted and late arrivals possible: an entry with a lower key may become visible after a reader passed it.
Transactional stores (SQLite, Postgres) additionally guarantee that key order is the order in which state changes became visible, because the key is allocated inside the publishing transaction and held until commit.
The document floor cannot promise that, because a MongoDB operation has no single visibility point: two writers can publish state in one order and allocate keys in the other without any crash.

Cost on Postgres: allocation from a per-namespace counter row serializes every publisher in the namespace from allocation to commit.
Allocating last, after all file work, keeps that window to the commit itself, so the namespace's sustainable publish rate is bounded by commit latency: about ten per second at 100 ms commits, about one hundred at 10 ms. More concurrent publishers consume pool connections without raising that bound.
GC and undo traffic count against that bound.
The counter is chosen knowing this: it is the simplest exact order, and today's deployments publish far below the bound.
`design.md` records the bound and the signals that would call for a different key (per-namespace publish rate approaching the commit-latency ceiling, pool exhaustion under bursts), and the counter's docstring in the store carries the same note, so whoever hits the limit finds the reasoning where the lock is.

The alternative, `(timestamp, event_id)` order, costs nothing at write time but lets two processes with skewed clocks misorder two entries that interact through a path or a file.
Reconstruction and the undo conflict rule both depend on getting that case right, so the counter is recommended.

### Completeness

On transactional stores the entry and its effects are written inside the same transaction as the version or move; there is no state change without its entry, and no entry without its state change.
On the document floor the state change is written first and the entry second, so a crash between them leaves state without an entry, never an entry without state.
State-first is chosen because a missing entry makes one operation invisible to `undo` while `rollback` still works on content, whereas a phantom entry would make `undo` act on a change that never happened, and the collision retry loop would mint one phantom per attempt.
The document floor is therefore best effort: a replace move that dies before its entry has no version to roll back and no entry to invert, and a caller that retries an append that failed after the state committed produces a second state change.
The spec states that floor; it does not claim completeness there.

The journal is mandatory.
With `audit_log_enabled=False` an operator can switch off the only record `undo` and `history` depend on, and a namespace whose log was off has an undetectable gap.
Making it mandatory has costs the proposal states: every namespace retains principals and paths indefinitely under `AuditLogAppendOnly`; on transactional stores an entry that cannot be stored fails the write (fail closed); on the document floor it reports failure after the state committed.

Namespaces that exist before this change have entries without order keys, predecessors, or effects.
Those entries stay as history and are marked not invertible.
Each namespace records a coverage marker (the order key from which entries are complete on that backend's terms); `history` reports it.
Completeness is never inferred from the earliest visible key or from contiguity, because pruning and gaps both produce holes a caller cannot distinguish.

### Invertibility

Each effect records the identity's prior state, so the inverse is chosen by that state, not by operation type.
A prior content version is restored by a rollback to it.
A prior tombstone, or no prior version (the entry created the file), is restored by a new tombstone; the identity keeps its history, which `undo` documents as restoring logical file state, not absence.
A prior path is restored by a rename; a prior trash state (path under the trash prefix with its former path) is restored by an internal primitive, because public `move` refuses trash destinations and the former path decides who may read the trashed file.
A subtree move is inverted over its recorded identities only, never by re-enumerating the destination prefix, so a file another writer created under the new prefix is left alone.
An undo entry carries effects of its own plus the entry it inverted, so its postcondition is checkable and redo is `undo` of it.

Predecessors come from the publish itself.
Every publish advances the pointer only while the head is the one the writer observed, retrying internally for no-CAS callers (`2026-10-01-concurrent-publish-retry`); the observed head is therefore the recorded predecessor by construction.
Without that condition, a writer that observed head 2 and paused while another writer published 3 and 4, and GC then reclaimed 2 and 3, would insert "3" and hide 4.

Inverse inputs are resolved and fenced before any mutation, through the same blob registration and fence that `rollback` uses, so GC running during an undo cannot leave an unreadable version.
A reclaimed input fails the undo with an error distinct from `ConflictError`, naming the version; a composed reversal stops there and reports what it completed.

### Undo conflicts

`undo(E)` refuses with `ConflictError` when, for any identity E changed, the current state is neither E's recorded after-state nor a state reached from it only through later undo entries on that identity.
The second clause is what lets a run be reversed newest-first: undoing E3 appends a version, and that version must not count as a later change when E2 is undone next.
The check and the inverse run under the same row locks or conditional updates, so a writer cannot slip between preflight and inverse.
Content equality never establishes that a change was compensated; only the journal does.

The refusal names the blocking entries and says to undo them first; that sentence is what lets an agent recover.
A usability check with a small model (four scenarios, with and without guidance in the tool description) showed the error text alone teaches "newest first", but not that another principal's later entry is their work: without that sentence in the description the agent planned to undo a reviewer's write without asking.
The `undo` docstring, in the library and in any agent tool built on it, therefore states three things: undo newest first, undoing an undo redoes, and ask before undoing another principal's entry.
Permission for an undo is the permission for its inverse operations: write for a restored version, read and delete on the source and write on the destination for a rename back, and the former path's grants for a trash restoration.
Entries are resolved by namespace and id; a caller-supplied `AuditEvent` is never trusted as the source of effects.

### Correlation

`execute` allocates its invocation identity before dispatch.
Every entry produced inside the invocation carries it, and the outcome entry is written under it after dispatch resolves.
An invocation that is cancelled or crashes leaves inner entries without an outcome entry; the spec permits that, so no foreign key can require the parent.
`history` filters by invocation, which is how story 2 selects a run; `trace_id` stays informational.

### Reading and visibility

`history(namespace, after=None, until=None, principal=None, invocation=None, limit, cursor)` pages entries newest first with the opaque cursor binding used by `list` and `versions`.
`after` and `until` are order keys, not times, so a selection is a fixed, repeatable range; wall-clock selection is the caller's approximation.
Visibility is decided per effect by the path that governs it: the file's path for ordinary effects, the former path for a trash effect, as `InvisiblePruning` already decides for the trash prefix.
An entry is visible only when every effect is visible, so a move out of a directory the principal cannot read is not disclosed by its destination.
Entries without file effects record activity or authority rather than file state, so read on a path gives no standing over them.
They are visible by the authority they concern: a permission change to an `admin` of its `path_prefix` (the same authority that could have made it); an execute outcome to the principal that ran it or to an `admin` on `/`, never to an `admin` of its `cwd`, because the run's file access is not confined to `cwd` and its outcome can disclose access elsewhere; namespace creation and GC runs to an `admin` on `/`.
The outcome entry carries only cwd, provider, outcome, and a structured error type, so the visibility gate is the only thing standing between a reader and another principal's activity.
These rules came out of a recorded two-round debate with a second model (`._scratch/history-visibility-debate.md`); the position it moved me off was "admin on `cwd` sees runs started there".
`undo` resolves entries under the same rule, so a refused or failed undo never names a version or identity the principal could not have seen.

### Entry size

A subtree move names every file it moved, and a single document holding all of them has no bound.
Effects are stored as rows (documents) keyed by entry, one per identity, so the payload is bounded per row, indexable by identity, and authorized per effect.
The header is small on every backend.

### Upgrade

Each backend gets a stopped-writer upgrade: a Postgres migration with a required-revision bump; a SQLite schema-adoption step, because `create_all` does not alter existing tables; MongoDB counter documents and an order-key index that excludes legacy events.
A format version on every entry lets readers skip or reject shapes they do not understand.
The `MetadataStore` protocol gains methods, which third-party adapters must implement; the changelog records that.

### What this is not

It is not event sourcing: no projection is rebuilt from the journal, and reads of files never consult it.
It is an operation log alongside the state, authoritative for what versions cannot say (operations as units, path history, invocation grouping).
The rejected alternative, making state self-describing (a path-history table plus a copy-source field on versions), needs no separate log but cannot group a subtree move or an `execute` invocation as one unit, which stories 1 and 2 require.

### Prior art

`docs/research/rollback-and-undo-prior-art.md` surveys how versioned stores restore, delete, and undo.
It supports this design's choices: restore by appending a version (Git revert, S3 copy-restore, Azure Blob, MediaWiki), a linear history with undo as a compensating entry and redo as an undo of an undo (Emacs, CRDT undo in Stewen and Kleppmann 2024), a refusal when a file changed after the entry (Prakash and Knister 1994; the compensating-transaction pattern warns that restoring an original state overwrites concurrent changes), an explicit error when retention removed the content an entry needs, and asking before undoing another principal's work.
It adds two points to carry into design:

- Returning a file to a deleted state is, in every surveyed system, a new delete authorized as a delete.
  The boundary-and-correctness-fixes change makes a rollback to a tombstone version publish a new tombstone and require `delete` as well as `write`, so the inverse that restores a prior tombstone needs `delete` on the path, not only "write for a restored version".
- A multi-file compensation should be atomic, or resumable and idempotent, so an interrupted undo never leaves a run half reversed.

## Decisions

Resolved with the product owner on 2026-10-02.

01. **Order key: namespace counter.**
    The floor is allocation order; visibility order is promised only on transactional stores.
    `design.md` and the counter's docstring state the publish-rate bound and the signals that would call for a different key.
02. **The journal is mandatory.**
    `audit_log_enabled` is removed; a set `AIFS_AUDIT_LOG_ENABLED` fails startup with a message naming the removal.
03. **New `journal` capability.**
    The audit requirements move out of `observability` with REMOVED/ADDED provenance.
04. **The no-CAS lost update is fixed first, in its own change.**
    `2026-10-01-concurrent-publish-retry` fixes it: every publish passes the observed version as the store compare-and-swap value, so the observed head is the predecessor by construction.
    This change builds on it.
05. **A path-addressed operation targets the path, not the file identity.**
    `write`, `copy` (destination), and `delete` act on whichever file owns the named path when the version is published; a publish onto a file that a concurrent move has relocated is refused and retried after re-resolving the path.
    `rollback` names a version and stays anchored to the identity.
    Handed over from the concurrent-publish-retry session to be settled here because it fixes what a journal effect records as the operation's path (`PathOperationsTargetPathAtPublish`, `PublishConditionedOnPathOwnership`).
06. **Namespace-at-T reconstruction is deferred.**
07. **Undo under later changes refuses with `ConflictError`.**
    Later undo entries on the same identity count as compensation; content equality never does.
    The refusal names the blocking entries.
08. **Effects are stored as rows**, one per file identity, keyed by entry.
    On the document floor the header is written last, so an entry exists only when its header does.
09. **Entries without file effects are visible by the authority they concern.**
    Permission change: `admin` on its `path_prefix`.
    Execute outcome: the invoking principal or `admin` on `/`; never governed by `cwd`.
    Namespace creation and GC run: `admin` on `/`.
10. **Refused operations are recorded** (decided with the user on 2026-10-14).
    The audit record is a security trail of attempted actions as well as a record of state changes: every operation a principal attempts and is refused is recorded, for every operation type, including an `execute` refused before dispatch.
    A record of a refusal never shows a reader a path that the reader may not see.
    How refusals are stored is open (see Open Questions).

## Open Questions

- **Publishing on path ownership moved to sqlite-transaction-isolation** (decided with the user on 2026-10-21).
  That change adopts `PublishConditionedOnPathOwnership` and `PathOperationsTargetPathAtPublish` without their journal clauses.
  When this change rebases, drop both requirements and their tasks, and keep the journal clause (a journal effect records the path the operation was addressed to as the identity's path after the operation) in a journal requirement.
- **Restoring a deleted version conflicts with the synced baseline** (from boundary-and-correctness-fixes, archived 2026-10-20).
  The baseline now says a rollback to a deleted version publishes a new deletion, needs `delete` as well as `write`, raises `NotFoundError` when the file is already deleted, and is audited as a rollback marked as a deletion (versioning `RollbackCreatesNewVersion`, observability `AuditLogStateChanges`); a delete of a deleted file raises `NotFoundError` (file-operations `DeleteCreatesTombstone`).
  This change's `UndoOperation` permission clause restores a prior deleted version with only "write for a restored version", and design.md says a deleted version "cannot be rolled back to".
  Reconcile both before this change rebases: decide whether an inverse that restores a deleted state is a rollback to that version or a `delete`, require `delete` on the path either way, and state what `undo` does when the file is already deleted.
  Copy `MetadataStoreProtocol` and `AuditLogStateChanges` again from the synced baseline in the same rebase.
- **Finding deleted files.**
  The baseline search spec says FIND supports a live/tombstone type, and `FindPredicates(type="tombstone")` is accepted, but search enumerates only live files, so the filter always returns nothing.
  Options: (a) make it work, by enumerating deleted files in search or by answering from the journal, or (b) remove `"tombstone"` from `FindPredicates` and the search spec, a breaking change to a public type.
  Today the `FindByType` scenario is evidenced only by a test of the private find function; under (a), its evidence goes through `VFS.search`.
- **Undo of a delete in the trash.**
  file-operations `TrashPrefix` says a trash entry's content never changes, yet `delete` on a trash entry succeeds and publishes a tombstone version (access-control `TrashCheckMatchesRefusal`).
  Undoing that delete must publish a version at a trash path, which the write refusal for the trash prefix refuses, and which `UndoRequiresInversePermissions` ("write for a restored version") would also refuse.
  Options: refuse `delete` in the trash like `write` and `rollback`, or authorize the undo by the entry's governing (former) path and publish through an internal step, as returning a displaced file to the trash already does.
- **How refused operations are recorded** (decision 10).
  Today the audit log records state changes only (observability `AuditLogStateChanges`), and operation-telemetry records a refusal as a failed span with `error.type`, which an operator sees only where traces are collected.
  A refusal changes no state, so it has no effects and nothing for `undo` to invert.
  Options: (a) journal entries of a refused kind, with no effects, which `undo` and the undo-range selectors skip; or (b) a separate refusal log beside the journal, read through its own call.
  Decide also: which refusals count (permission denials only, or also path-policy refusals such as a write into the trash, and argument errors); the entry's governing path and visibility under `HistoryQuery`; and the volume a looping agent can produce, since `AuditLogAppendOnly` keeps every entry.
  An `execute` refused before dispatch (a bad `cwd`, a denied permission) starts no invocation, so its record carries no invocation ID (`InvocationCorrelation`).
- **`undo`'s permission per path.**
  State `undo`'s permission in access-control `PermissionCheck` terms: the check decides, for each path the inverse operations name, as each inverse operation would.
  The planned `2026-10-12-operation-access-plans` change builds each operation's checks as data; `undo`'s checks are then the composition of its inverse operations' checks, and the check-versus-action test covers `undo`.
- **Entry visibility is a second kind of authorization.**
  `HistoryQuery` decides an entry's visibility from every effect's governing path, and an effect-less entry from its authority (admin on `path_prefix`, the invoker or admin on `/`).
  This needs storage and must run before `undo` evaluates any file-level check, so design it as a gate ahead of the file checks.
- **Asking a store whether it is transactional** (from sqlite-transaction-isolation, 2026-10-14).
  sqlite-transaction-isolation defines a transactional store (storage `MetadataTransactions`) but adds no protocol member to ask, because nothing called one; the journal's co-write is the first caller, so this change adds the member, and its wording "a store with multi-document transactions" becomes that definition.
- **Entry order when a create races a subtree move** (from sqlite-transaction-isolation, 2026-10-14).
  On PostgreSQL, a file created under `/src/` while `/src/` moves to `/dst/` stays at its path, an outcome equal to the create running after the move, but the create can commit, and take its order key, before the move does.
  Check that `undo` of either entry still gives the right result when the order of the entries differs from the order the outcome implies.
- **A sandbox rename is two journal entries.**
  `2026-10-01-monty-v1-migration` maps a sandbox rename onto an existing file to a `copy` and a `delete` (`RenameOverwritesInPlace`), so it is journaled as two entries, and undoing it is two undos.
  State this where the journal describes what one entry covers.
