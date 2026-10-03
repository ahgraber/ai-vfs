# Delta for file-operations

## ADDED Requirements

### Requirement: UndoOperation

The system SHALL provide `undo(namespace_id, entry_id, *, principal_id)` that reverses one journal entry by new state changes, never by mutating history.
For each effect of the entry, the inverse SHALL be chosen by the identity's recorded prior state: a prior content version is restored by a new version with that content; a prior tombstone, or no prior version, is restored by a new tombstone, so the identity and its history remain; a prior path is restored by a rename; a prior trash state is restored by returning the file to its trash path with its former path.
A subtree move SHALL be reversed over its recorded effects only; a file created under the destination after the move SHALL be left unchanged.
`undo` SHALL refuse with `ConflictError`, changing nothing, when for any effect the identity's current state is neither the entry's recorded after state nor a state reached from it only through later undo entries on that identity; content equality SHALL NOT count as compensation.
The error SHALL name each blocking entry the principal may see and SHALL say to undo them first.
`undo` SHALL refuse with `ValueError` an entry that is not invertible: an entry without file effects, a legacy entry (`JournalCoverage`), or an entry already reversed by an undo entry that has not itself been undone.
`undo` SHALL fail with `NotFoundError`, changing nothing, when a version an inverse needs has been reclaimed; the error SHALL name the version.
`undo` SHALL require the permissions of its inverse operations: write for a restored version or tombstone, read and delete on the current path and write on the restored path for a rename, and read on the former path for a trash restoration.
On a store with multi-document transactions an undo SHALL be atomic.
On a store without them an undo MAY be left partially applied, SHALL lose no version, and its entry SHALL record which effects completed.
An undo SHALL be journaled as an entry with operation `undo`, the reversed entry's id, and effects of its own, so that `undo` of an undo entry restores the original change.
The public docstrings of `undo` SHALL state that several entries are undone newest first, that undoing an undo entry restores the original change, and that an entry by another principal is that principal's work to be confirmed before undoing.

Serves: undo-an-operation, undo-an-agents-work

#### Scenario: UndoWriteRestoresPredecessor

- **GIVEN** a file with versions 1 (hash A) and 2 (hash B), written by entries E1 and E2
- **WHEN** the principal undoes E2
- **THEN** version 3 exists with hash A, and the undo entry's effect records before version 2 after version 3

#### Scenario: UndoFirstWriteTombstones

- **GIVEN** a file created at version 1 by entry E1
- **WHEN** the principal undoes E1
- **THEN** version 2 is a tombstone, the path is not found, and the identity keeps versions 1 and 2

#### Scenario: UndoDeleteRevives

- **GIVEN** a file deleted by entry E3 (tombstone at version 3 over content version 2)
- **WHEN** the principal undoes E3
- **THEN** version 4 holds version 2's content and the file is live

#### Scenario: UndoRevivingWriteTombstones

- **GIVEN** a tombstoned file revived by a write (entry E5, version 5 over tombstone 4)
- **WHEN** the principal undoes E5
- **THEN** version 6 is a tombstone and the path is not found

#### Scenario: UndoCopyOverExistingRestoresDestination

- **GIVEN** `/dst.md` at version 2 overwritten by a copy (entry E, version 3)
- **WHEN** the principal undoes E
- **THEN** `/dst.md` is at version 4 with version 2's content, and the source is unchanged

#### Scenario: UndoCopyToNewPathTombstones

- **GIVEN** a copy that created `/dst.md` (entry E)
- **WHEN** the principal undoes E
- **THEN** `/dst.md` is not found and the source is unchanged

#### Scenario: UndoSubtreeMoveWithReplace

- **GIVEN** the move in `SubtreeMoveWithReplaceEffects` (F and H moved under `/archive/notes/`, G displaced to the trash)
- **WHEN** the principal undoes the move entry
- **THEN** F is at `/notes/a.md`, H is at `/notes/b.md`, G is live at `/archive/notes/a.md` with no former path, and each keeps its identity and history

#### Scenario: UndoMoveLeavesLaterFilesAlone

- **GIVEN** `/notes/` moved to `/archive/notes/` (entry E), then a new file written at `/archive/notes/new.md`
- **WHEN** the principal undoes E
- **THEN** the moved files are back under `/notes/` and `/archive/notes/new.md` is unchanged

#### Scenario: UndoRefusedByLaterWrite

- **GIVEN** a file written by E1 and then by E2
- **WHEN** the principal undoes E1
- **THEN** `ConflictError` is raised naming E2, and the file is unchanged

#### Scenario: UndoAfterCompensationAllowed

- **GIVEN** a file written by E1, E2, and E3, and E3 then undone
- **WHEN** the principal undoes E2
- **THEN** the undo succeeds and the file holds E1's content

#### Scenario: ContentEqualityIsNotCompensation

- **GIVEN** a file written with content A (E1), then B (E2), then A again (E3)
- **WHEN** the principal undoes E1
- **THEN** `ConflictError` is raised naming E2 and E3

#### Scenario: UndoOfUndoRestoresChange

- **GIVEN** a write E2 undone by entry U
- **WHEN** the principal undoes U
- **THEN** the file holds E2's content again, and U cannot be undone a second time

#### Scenario: UndoRefusedByHiddenBlocker

- **GIVEN** a move of `/public/a.md` to `/secret/a.md` after a write E1 of `/public/a.md`, and a principal with read and write on `/public/` only
- **WHEN** that principal undoes E1
- **THEN** `ConflictError` is raised, and the error does not name `/secret/a.md`

#### Scenario: UndoReclaimedPredecessorFails

- **GIVEN** a write E2 whose predecessor version has been reclaimed by GC
- **WHEN** the principal undoes E2
- **THEN** `NotFoundError` is raised naming the reclaimed version, and the file is unchanged

#### Scenario: UndoRequiresInversePermissions

- **GIVEN** a move of `/a.md` to `/b.md` and a principal with read on both but no delete on `/b.md`
- **WHEN** that principal undoes the move
- **THEN** `PermissionDeniedError` is raised and nothing changes

#### Scenario: LegacyEntryNotInvertible

- **GIVEN** an entry recorded before upgrade
- **WHEN** a principal undoes it
- **THEN** `ValueError` is raised and nothing changes

#### Scenario: UndoIsAtomicOnTransactionalStore

- **GIVEN** a SQLite store and a subtree move of three files whose undo fails on the third rename
- **WHEN** the undo returns
- **THEN** no file has changed path and no undo entry exists

### Requirement: PathOperationsTargetPathAtPublish

An operation that names only a path (`write`, `copy` for its destination, `delete`) SHALL act on the file that owns that path at the moment its version is published, or create a new file when no file owns it.
A version SHALL NOT be published onto a file that no longer owns the named path; when a concurrent move has changed the owner between resolution and publish, the operation SHALL re-resolve the path and retry under `OptimisticConcurrency`.
An operation that names a version (`rollback`) is anchored to the file identity that holds that version, as `OptimisticConcurrency` states.
A journal effect SHALL therefore record the path the operation was addressed to as the identity's path after the operation.

Serves: undo-an-operation, account-for-what-happened

#### Scenario: WriteAfterConcurrentMoveLandsAtNamedPath

- **GIVEN** file F at `/a.md`, and a write to `/a.md` that resolved F before a concurrent move of F to `/b.md` published
- **WHEN** the write publishes
- **THEN** F at `/b.md` is unchanged, a new file owns `/a.md` at version 1 with the written content, and the write entry's effect names the new file at `/a.md`

#### Scenario: WriteDoesNotFollowFileIntoTrash

- **GIVEN** file G at `/b.md`, and a write to `/b.md` that resolved G before a concurrent `replace` move displaced G to the trash prefix
- **WHEN** the write publishes
- **THEN** G in the trash is unchanged, and the content lands on the file that now owns `/b.md`

#### Scenario: WriteAfterMoveOntoNewOwner

- **GIVEN** file F at `/a.md`, and a write to `/a.md` that resolved F before a concurrent move placed file H at `/a.md` (F moved away first)
- **WHEN** the write publishes
- **THEN** the content is a new version of H, and F is unchanged
