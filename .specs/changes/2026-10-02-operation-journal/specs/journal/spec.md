# Delta for journal

## ADDED Requirements

### Requirement: JournalRecordsEveryStateChange

The system SHALL append one journal entry (`AuditEvent`) for every state-changing operation: write, delete, rollback, copy, move, undo, permission change, namespace creation, GC run, and execute.
The `operation` field SHALL take exactly one of these values: `write`, `delete`, `rollback`, `copy`, `move`, `undo`, `permission_change`, `create_namespace`, `gc_run`, `execute`.
Granting the first admin of a namespace (`bootstrap_admin`) is a permission change and SHALL be journaled as `permission_change` with the bootstrap marked in its detail.
Every entry SHALL record the namespace, the principal, the operation, the time, a payload format version, and the OTel trace id when a trace context is active.
An entry for a file operation SHALL carry one effect per file identity the operation changed.
Each effect SHALL record the identity's state before and after the operation: version id and version number, path, former path, and deleted flag; the before state is absent when the operation created the file.
A move SHALL produce exactly one entry whose effects cover every renamed file and every displaced occupant.
An execute SHALL produce exactly one outcome entry recording the principal, the cwd, the provider, the outcome, and on failure the structured error type, distinct from the entries of the operations the executed code performs; the outcome entry SHALL carry no exception text and no path other than the cwd.
Reads SHALL NOT produce entries.

Serves: undo-an-operation, undo-an-agents-work, account-for-what-happened

#### Scenario: WriteEffectRecordsPredecessor

- **GIVEN** a file at version 3
- **WHEN** a principal writes it
- **THEN** one entry with operation `write` exists whose single effect names the file identity, before version 3, after version 4, and the unchanged path

#### Scenario: FirstWriteEffectHasNoPriorState

- **GIVEN** a path no file owns
- **WHEN** a principal writes to it
- **THEN** the write entry's effect has no before state and an after state of version 1 at that path

#### Scenario: DeleteEffectRecordsTombstone

- **GIVEN** a live file at version 2
- **WHEN** a principal deletes it
- **THEN** the delete entry's effect records before version 2 not deleted and after version 3 deleted

#### Scenario: SubtreeMoveWithReplaceEffects

- **GIVEN** files F at `/notes/a.md` and H at `/notes/b.md`, and a live file G at `/archive/notes/a.md`
- **WHEN** a principal moves `/notes/` to `/archive/notes/` with `replace`
- **THEN** exactly one move entry exists with three effects: F before `/notes/a.md` after `/archive/notes/a.md`, H before `/notes/b.md` after `/archive/notes/b.md`, and G before `/archive/notes/a.md` with no former path after `/.trash/<G-id>/a.md` with former path `/archive/notes/a.md`

#### Scenario: ExecuteOutcomeDistinctFromInnerEntries

- **GIVEN** a principal with execute permission on `/`
- **WHEN** executed code writes one file and the invocation succeeds
- **THEN** a `write` entry with one effect and an `execute` entry with no effects and a success outcome both exist

#### Scenario: PermissionChangeHasNoEffects

- **GIVEN** an admin principal
- **WHEN** the admin grants a permission
- **THEN** an entry with the permission-change operation exists and carries no file effects

#### Scenario: ReadNotJournaled

- **GIVEN** a readable file
- **WHEN** a principal reads it
- **THEN** no entry is created

#### Scenario: TraceIdRecordedWhenActive

- **GIVEN** an active OTel trace context with trace id T
- **WHEN** a write completes
- **THEN** the write entry's trace id is T

#### Scenario: NoTraceContext

- **GIVEN** no active OTel trace context
- **WHEN** a write completes
- **THEN** the write entry's trace id is absent

### Requirement: JournalEntriesImmutable

The system SHALL NOT update or delete journal entries or their effects.
GC MAY archive old entries but SHALL NOT delete them.

> **Deferred:** No archival or rotation mechanism exists; under sustained agent write load the journal grows unbounded.
> An archival strategy is deferred.

Serves: account-for-what-happened

#### Scenario: EntryUnchangedByLaterOperations

- **GIVEN** a write entry for a file
- **WHEN** the file is later deleted and its versions reclaimed by GC
- **THEN** the write entry and its effect are unchanged

### Requirement: JournalOrder

Every entry SHALL carry an order key that is unique within its namespace, and the entries of a namespace SHALL be totally ordered by it.
On a store with multi-document transactions the order SHALL be the order in which the state changes became visible.
On a store without them the order is allocation order: an entry with a lower key MAY become visible after an entry with a higher key, and keys MAY have gaps.
Callers SHALL NOT infer completeness from contiguous keys.

> **Contract floor:** visibility order is a relational-family guarantee (SQLite, Postgres).
> The document family guarantees only a total order with gaps and late arrivals.

Serves: undo-an-agents-work, account-for-what-happened

#### Scenario: OrderKeysUniqueAndTotal

- **GIVEN** two files written concurrently in one namespace on any backend
- **WHEN** the entries are read
- **THEN** each has a distinct order key and the two entries sort deterministically by it

#### Scenario: OrderFollowsVisibilityOnTransactionalStore

- **GIVEN** a SQLite or Postgres store
- **WHEN** a file is written, then moved, then written again
- **THEN** the three entries' order keys increase in that order

### Requirement: JournalWrittenWithStateChange

On a store with multi-document transactions, an entry and its effects SHALL be persisted in the same atomic unit as the state change they record: neither exists without the other.
On a store without them, the state change SHALL be persisted before the entry; an entry SHALL NOT exist for a state change that did not happen; a state change MAY exist without an entry when the process fails between the two.
An entry SHALL be present only when its header is present; effects without a header SHALL be ignored by every reader.
No configuration SHALL disable the journal.
On a store with multi-document transactions, an operation whose entry cannot be stored SHALL fail and change no state.

> **Contract floor:** completeness (every state change has its entry) is a relational-family guarantee.
> The document family is best effort: a state change whose process failed before the append has no entry.

Serves: undo-an-operation, undo-an-agents-work, account-for-what-happened

#### Scenario: EntryAndVersionAtomic

- **GIVEN** a SQLite store whose journal append fails
- **WHEN** a principal writes a file
- **THEN** the write raises, and neither a new version nor an entry exists

#### Scenario: NoEntryWithoutStateChange

- **GIVEN** any backend and a write refused by `ConflictError`
- **WHEN** the journal is read
- **THEN** no entry for the refused write exists

#### Scenario: HeaderDefinesEntry

- **GIVEN** a MongoDB store holding effect documents whose header was never written
- **WHEN** `history` and `undo` read the journal
- **THEN** those effects are not returned and cannot be undone

### Requirement: JournalCoverage

Each namespace SHALL record a coverage marker: the order key from which its journal is complete on the backend's terms.
Entries that predate the marker SHALL remain readable and SHALL be marked not invertible.
`history` SHALL report the marker alongside each page.
A namespace created after this contract SHALL have coverage from its creation entry.

Serves: account-for-what-happened

#### Scenario: NewNamespaceCoveredFromCreation

- **GIVEN** a namespace created after upgrade
- **WHEN** its history is read
- **THEN** the coverage marker is the creation entry's order key

#### Scenario: LegacyEntriesReadableNotInvertible

- **GIVEN** a namespace whose audit events were recorded before upgrade
- **WHEN** its history is read
- **THEN** the legacy entries are returned, each marked not invertible, and the coverage marker is later than all of them

### Requirement: InvocationCorrelation

An execute invocation SHALL have an identity that exists before any code runs.
Every entry produced by an operation inside the invocation SHALL carry that identity, and the invocation's outcome entry SHALL carry it.
An invocation that ends without an outcome entry (cancellation, crash) SHALL leave its inner entries valid.

Serves: undo-an-agents-work

#### Scenario: InnerEntriesCarryInvocation

- **GIVEN** a principal with execute permission on `/`
- **WHEN** executed code writes two files
- **THEN** both write entries carry the same invocation identity, and the execute outcome entry carries it too

#### Scenario: CancelledInvocationLeavesInnerEntries

- **GIVEN** executed code that writes a file and then exceeds the timeout
- **WHEN** the invocation is cancelled
- **THEN** the write entry exists with the invocation identity, whether or not an outcome entry exists

#### Scenario: InvocationsDistinguishable

- **GIVEN** two invocations by the same principal, each writing `/a.md`
- **WHEN** history is filtered by either invocation
- **THEN** only that invocation's entries are returned

### Requirement: HistoryQuery

The system SHALL provide `history(namespace_id, *, after=None, until=None, principal=None, invocation=None, limit=None, cursor=None)` returning one page of entries newest first by order key, with their effects.
`after` and `until` SHALL be order keys bounding the range; `principal` and `invocation` SHALL filter entries.
Paging and cursor binding SHALL follow `ListDirectoryContents`: a page bound always applies, the cursor is opaque and bound to every argument other than `limit`, and every visible entry appears exactly once across the pages.
Visibility SHALL be decided per effect by the path that governs it: the file's path for an ordinary effect, and the former path for an effect whose path is in the trash prefix, as `InvisiblePruning` decides for trash entries.
An entry with file effects SHALL be visible only when every effect is visible to the principal.
An entry without file effects records activity or authority, not file state, and SHALL be visible by the authority it concerns: a permission change to a principal with `admin` on its `path_prefix`; an execute outcome to the principal that ran it or to a principal with `admin` on `/`; a namespace creation or GC run to a principal with `admin` on `/`.
An execute outcome's `cwd` SHALL NOT govern its visibility, because the run's file access is not confined to `cwd` (`VfsExecutePermission`).
`undo` SHALL resolve entries under the same visibility rule.

Serves: undo-an-agents-work, account-for-what-happened

#### Scenario: HistoryNewestFirstPaged

- **GIVEN** 250 entries in a namespace and a page size of 100
- **WHEN** a principal with read on `/` pages history
- **THEN** three pages of 100, 100, and 50 entries are returned newest first, each entry exactly once

#### Scenario: RangeByOrderKey

- **GIVEN** entries with order keys 1 through 10
- **WHEN** history is read with `after=3` and `until=7`
- **THEN** entries 7, 6, 5, and 4 are returned in that order

#### Scenario: FilterByPrincipal

- **GIVEN** entries by principals A and B
- **WHEN** history is read with `principal=A`
- **THEN** only A's entries are returned

#### Scenario: MoveHiddenByUnreadableSource

- **GIVEN** a move of `/secret/a.md` to `/public/a.md` and a principal with read on `/public/` only
- **WHEN** that principal reads history
- **THEN** the move entry is absent

#### Scenario: TrashEffectGovernedByFormerPath

- **GIVEN** a replace move that displaced G from `/public/b.md` to `/.trash/<G-id>/b.md`, and a principal with read on `/public/` and no grant on `/.trash/`
- **WHEN** that principal reads history
- **THEN** the move entry is present with G's effect

#### Scenario: PermissionChangeVisibleToPrefixAdmin

- **GIVEN** a permission change on `/team/`, principal Dana with `admin` on `/team/` only, and principal Eli with read on `/team/` but no `admin`
- **WHEN** each reads history
- **THEN** Dana sees the entry and Eli does not

#### Scenario: ExecuteOutcomeVisibleToInvokerNotCwdAdmin

- **GIVEN** an execute run by Bob from `/shared/`, principal Dana with `admin` on `/shared/` only, and principal Root with `admin` on `/`
- **WHEN** Bob, Dana, and Root each read history
- **THEN** Bob and Root see the outcome entry and Dana does not

#### Scenario: NamespaceAndGcEntriesRootAdminOnly

- **GIVEN** a namespace-creation entry and a GC-run entry, and a principal with `admin` on `/team/` but not on `/`
- **WHEN** that principal reads history
- **THEN** both entries are absent, and a principal with `admin` on `/` sees them

#### Scenario: CursorBoundToArguments

- **GIVEN** a history cursor obtained with `principal=A`
- **WHEN** it is passed with `principal=B`
- **THEN** the call is rejected as an invalid cursor
