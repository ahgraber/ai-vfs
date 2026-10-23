# Delta for File Operations

## MODIFIED Requirements

### Requirement: MoveFile

> Previously: the atomicity rule named the stores "providing atomic multi-document transactions" by family, and a move could refuse or displace an occupant from a state that another writer changed during the move.

The system SHALL move (rename) a file within the same namespace by changing the file's path.
The file SHALL keep its identity, its version history, its version numbers, and its current version; no version record is created by a move.
A directory-style source (a path ending in `/`) SHALL move every live file under that prefix to the corresponding path under the destination prefix as one operation.
A move whose source and destination differ in whether they end in `/` SHALL be rejected with `ValueError` before any permission check or storage access, because one names a directory and the other a file.
A directory-style move whose destination is the source itself or lies under it SHALL be rejected with `ValueError` before any permission check or storage access.
Because grants are path prefixes, a move changes which grants govern each moved file, so a move SHALL be allowed only where the principal could copy and delete each file itself.
A single-file move requires read and delete on the source and write on the destination.
A directory-style move requires read and delete on every path under the source prefix and write on every path under the destination prefix; otherwise it SHALL be refused with `PermissionDeniedError` and SHALL change nothing, so a directory is never split by a move.
That decision SHALL depend only on the principal's grants, not on which files exist, and the error SHALL name no path below the two prefixes, so a refusal reveals nothing about files the principal cannot read.

A move whose destination is owned by a live file SHALL be refused with `DestinationExistsError` and SHALL change nothing, unless the caller sets `replace` or a path changed while the move ran (see below).
With `replace`, the live occupant SHALL be displaced to the trash prefix (`TrashPrefix`): it keeps its identity, history, and live state, its path becomes its trash path, its former path is recorded on the file, and the move's audit event names it.
A destination owned by a tombstoned file SHALL be taken without `replace`: the tombstoned occupant is displaced to the trash prefix the same way and stays tombstoned.
A file in the trash prefix SHALL be restorable by moving it to any path outside the trash prefix, subject to the same rules as any move, one file at a time: a directory-style source in the trash prefix SHALL be rejected with `ValueError` before any permission check or storage access, because each entry is governed by its former path, which a grants-only check cannot see.

A move SHALL act on the file that holds the source path, and on the file that holds the destination path, at the moment it changes them, not on a state another writer changed after the move read it; it SHALL raise `NotFoundError` when no movable file holds the source path then.
On a transactional metadata store, an occupant that another writer revived during the move SHALL make the move refuse as for a live occupant, and an occupant that left the destination path SHALL NOT be displaced.
A directory move SHALL displace, or be refused by, only an occupant of the destination path of a file it moves.
On every store, a displacement SHALL NOT apply to an occupant whose path or deleted-or-live state changed after the move read it, and a rename SHALL NOT apply to a source deleted after the move read it (storage `MetadataCASSemantics`); on a store that is not transactional, the move then raises `ConflictError`.
On any store, a move whose paths change while it runs MAY raise `ConflictError` instead of completing; `DestinationExistsError` always means that a live file holds a destination path.

On a transactional metadata store (storage `MetadataTransactions`; SQLite, PostgreSQL) a move — single file or subtree, with or without `replace` — SHALL be atomic: after a mid-operation failure no file has changed path and no occupant has been tombstoned.
On a metadata store that is not transactional (MongoDB) a subtree move or a `replace` move MAY be left partially applied — some files renamed, an occupant moved to the trash prefix but the source not yet renamed — but **no version SHALL be lost**: every file involved remains reachable at its source path, its destination path, or its trash path, with its history.
Callers SHALL treat such moves as non-atomic on stores that are not transactional and re-resolve on failure.

Serves: know-what-a-store-guarantees

#### Scenario: MoveToNewPath

- **GIVEN** file F at /src/a.py at version 5 with versions 1 through 5
- **WHEN** a principal moves /src/a.py to /dst/a.py
- **THEN** F is at /dst/a.py with identity unchanged, current version 5, `versions("/dst/a.py")` returns versions 1 through 5, and /src/a.py is not found

#### Scenario: MoveCreatesNoVersion

- **GIVEN** file F at version 5
- **WHEN** F is moved
- **THEN** F's version count is unchanged and the next write to F creates version 6

#### Scenario: MoveOntoLiveOccupantRefused

- **GIVEN** file F at /a.md and a live file G at /b.md
- **WHEN** a principal moves /a.md to /b.md without `replace`
- **THEN** DestinationExistsError is raised, F remains at /a.md, and G is unchanged

#### Scenario: MoveWithReplaceDisplacesLiveOccupant

- **GIVEN** file F at /a.md and a live file G at /b.md with versions 1 through 3
- **WHEN** a principal moves /a.md to /b.md with `replace`
- **THEN** F is at /b.md with its history, G is live at `/.trash/<G-id>/b.md` with versions 1 through 3 and its former path recorded as /b.md, and the audit event names G's identity and trash path

#### Scenario: MoveOntoTombstonedPathDisplaces

- **GIVEN** file F at /a.md and a tombstoned file G that owns /b.md
- **WHEN** a principal moves /a.md to /b.md without `replace`
- **THEN** F is at /b.md, G is at `/.trash/<G-id>/b.md` still tombstoned, and G's history is retained

#### Scenario: RestoreFromTrash

- **GIVEN** file G at `/.trash/<G-id>/b.md` with former path /b.md, and /b.md now owned by F
- **WHEN** a principal moves `/.trash/<G-id>/b.md` to /restored/b.md
- **THEN** G is live at /restored/b.md with its identity and history, and `/.trash/<G-id>/b.md` is absent

#### Scenario: SubtreeMove

- **GIVEN** files at /notes/a.md, /notes/b.md, and /notes/deep/c.md, each with several versions
- **WHEN** a principal moves /notes/ to /archive/notes/
- **THEN** each file is at its corresponding path under /archive/notes/ with identity and history unchanged, and no file remains under /notes/

#### Scenario: SubtreeMoveRefusedByNarrowerGrant

- **GIVEN** a principal with read, write, and delete on /notes/ and /out/, and only write on /notes/private/
- **WHEN** the principal moves /notes/ to /out/, whether or not any file exists under /notes/private/
- **THEN** `PermissionDeniedError` is raised, the error does not name /notes/private/, and no file has changed path

#### Scenario: SubtreeMoveRefusedByUnwritableDestination

- **GIVEN** a principal with read, write, and delete on /notes/ and /out/, and only read on /out/private/
- **WHEN** the principal moves /notes/ to /out/
- **THEN** `PermissionDeniedError` is raised and no file has changed path

#### Scenario: DirectoryFormTrashSourceRejected

- **GIVEN** a displaced file at `/.trash/<id>/b.md`
- **WHEN** a principal moves `/.trash/<id>/` or `/.trash/` to /restored/
- **THEN** `ValueError` is raised before any permission check or storage access, and the entry is unchanged

#### Scenario: MoveIntoOwnSubtreeRejected

- **GIVEN** files under /notes/ and a displaced file in `/.trash/`
- **WHEN** a principal moves /notes/ to /notes/archive/, or / to /x/
- **THEN** `ValueError` is raised before any permission check or storage access, and no file has changed path

#### Scenario: SubtreeMoveRefusedByOneOccupant

- **GIVEN** files at /notes/a.md and /notes/b.md, and a live file at /archive/notes/b.md, on a transactional store
- **WHEN** a principal moves /notes/ to /archive/notes/ without `replace`
- **THEN** DestinationExistsError is raised and no file has changed path

#### Scenario: MoveAtomicOnTransactionalStore

- **GIVEN** a move in progress on a transactional store (SQLite or PostgreSQL)
- **WHEN** any failure occurs mid-operation
- **THEN** no file has changed path and no occupant has been tombstoned

#### Scenario: SubtreeMovePartialOnBestEffortStore

- **GIVEN** a subtree move in progress on MongoDB (best-effort `transaction()`)
- **WHEN** a failure occurs after some files have been renamed
- **THEN** every file in the subtree is reachable at either its source or its destination path, with its history — no version is lost

#### Scenario: MoveSourceConcurrentlyRenamed

- **GIVEN** file F at /a.md, and another principal renames F to /c.md first
- **WHEN** a move of /a.md to /b.md is attempted
- **THEN** the move fails (NotFoundError for the source path) and F remains at /c.md

#### Scenario: MoveNonexistentSource

- **GIVEN** the source path does not exist
- **WHEN** a principal issues a move
- **THEN** a NotFoundError is raised and no destination record is created

#### Scenario: ConcurrentMovesOnOneSqliteFile

- **GIVEN** two VFS instances over one SQLite database, and file F at /a.md
- **WHEN** one instance moves /a.md to /b.md while the other moves /a.md to /c.md
- **THEN** one move succeeds and F is at its destination with its identity and history, and the other move raises `NotFoundError` for /a.md, as if it ran after the first

#### Scenario: OccupantRevivedDuringMoveRefused

- **GIVEN** file F at /notes/b.md and a tombstoned file G at /archive/notes/b.md, and a move of /notes/ to /archive/notes/ without `replace` that has read G as tombstoned
- **WHEN** another writer publishes a new version of G before the move changes any path
- **THEN** the move is refused, G stays live at /archive/notes/b.md with its new version, and F stays at /notes/b.md; the refusal is DestinationExistsError, except on MongoDB when the new version lands after the move last read G, where it is ConflictError

#### Scenario: OccupantThatLeftIsNotDisplaced

- **GIVEN** file F at /a.md and a file G at /b.md, and a move of /a.md to /b.md with `replace` that has read G at /b.md, on a transactional store
- **WHEN** another principal moves G to /c.md before the move changes any path
- **THEN** F is at /b.md, G stays at /c.md outside the trash prefix, and the move's audit event names no displaced file

#### Scenario: SourcePathTakenDuringMove

- **GIVEN** file F at /a.md and file H at /h.md, and a move of /a.md to /b.md that has read F, on a transactional store
- **WHEN** another principal moves F to /c.md and then H to /a.md before the move changes any path
- **THEN** H is at /b.md and F stays at /c.md, as if the move ran after the other principal's moves

#### Scenario: SourceDeletedDuringMove

- **GIVEN** file F at /a.md, and a move of /a.md to /b.md that has read F as live, on a transactional store
- **WHEN** another principal deletes F before the move changes any path
- **THEN** the move raises NotFoundError for /a.md, and F stays tombstoned at /a.md

#### Scenario: SourceDeletedDuringMoveOnMongo

- **GIVEN** file F at /a.md and a live file G at /b.md, and a move of /a.md to /b.md with `replace` that has read F as live, on MongoDB
- **WHEN** another principal deletes F before the move changes any path
- **THEN** F stays tombstoned at /a.md; when the move reads F as deleted it raises NotFoundError and G stays at /b.md, and when the deletion lands after the move last read F it raises ConflictError and G is live at its trash path with its history

#### Scenario: DirectoryMoveIgnoresOccupantOfDepartedSource

- **GIVEN** file A at /notes/a.md and a live file G at /archive/b.md, and a move of /notes/ to /archive/, with or without `replace`, in progress
- **WHEN** another principal creates file B at /notes/b.md and then moves B elsewhere or deletes it, all before the move changes any path
- **THEN** A is at /archive/a.md, the move raises no error, and G stays live at /archive/b.md

#### Scenario: SubtreeSourceEmptiedDuringMove

- **GIVEN** files under /notes/, and a move of /notes/ to /archive/ that has listed them, on a transactional store
- **WHEN** another principal moves every file under /notes/ elsewhere before the move changes any path
- **THEN** the move raises NotFoundError for /notes/, and no file has changed path because of it

## ADDED Requirements

### Requirement: PathOperationsTargetPathAtPublish

An operation that names only a path (`write`, `copy` for its destination, `delete`) SHALL act on the file that owns that path at the moment its version is published.
When no file owns the path, `write` and `copy` create a new file, and `delete` raises `NotFoundError` (`OptimisticConcurrency`).
A version SHALL NOT be published onto a file that no longer owns the named path; when a concurrent move has changed the owner between resolution and publish, the operation SHALL re-resolve the path and retry under `OptimisticConcurrency`.
An operation that names a version (`rollback`) is anchored to the file identity that holds that version, as `OptimisticConcurrency` states.

Serves: know-what-a-store-guarantees

#### Scenario: WriteAfterConcurrentMoveLandsAtNamedPath

- **GIVEN** file F at `/a.md`, and a write to `/a.md` that resolved F before a concurrent move of F to `/b.md` published
- **WHEN** the write publishes
- **THEN** F at `/b.md` is unchanged, and a new file owns `/a.md` at version 1 with the written content

#### Scenario: WriteDoesNotFollowFileIntoTrash

- **GIVEN** file G at `/b.md`, and a write to `/b.md` that resolved G before a concurrent `replace` move displaced G to the trash prefix
- **WHEN** the write publishes
- **THEN** G in the trash is unchanged, and the content lands on the file that now owns `/b.md`

#### Scenario: WriteAfterMoveOntoNewOwner

- **GIVEN** file F at `/a.md`, and a write to `/a.md` that resolved F before a concurrent move placed file H at `/a.md` (F moved away first)
- **WHEN** the write publishes
- **THEN** the content is a new version of H, and F is unchanged

#### Scenario: ExpectedVersionWriteAfterMoveConflicts

- **GIVEN** file F at `/a.md` at version 1, and a write or copy onto `/a.md` with `expected_version=1` that resolved F before a concurrent move of F to `/b.md` published
- **WHEN** the write or copy publishes
- **THEN** ConflictError is raised, no file holds `/a.md`, and F at `/b.md` stays at version 1
