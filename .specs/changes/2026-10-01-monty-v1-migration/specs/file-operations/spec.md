# Delta for File Operations

## MODIFIED Requirements

### Requirement: MoveFile

> Previously: a directory-style move refused for an occupied destination named the occupied path, including a path the principal could not read.

The system SHALL move (rename) a file within the same namespace by changing the file's path.
The file SHALL keep its identity, its version history, its version numbers, and its current version; no version record is created by a move.
A directory-style source (a path ending in `/`) SHALL move every live file under that prefix to the corresponding path under the destination prefix as one operation.
A directory-style move whose destination is the source itself or lies under it SHALL be rejected with `ValueError` before any permission check or storage access.
Because grants are path prefixes, a move changes which grants govern each moved file, so a move SHALL be allowed only where the principal could copy and delete each file itself.
A single-file move requires read and delete on the source and write on the destination.
A directory-style move requires read and delete on every path under the source prefix and write on every path under the destination prefix; otherwise it SHALL be refused with `PermissionDeniedError` and SHALL change nothing, so a directory is never split by a move.
That decision SHALL depend only on the principal's grants, not on which files exist, and the error SHALL name no path below the two prefixes, so a refusal reveals nothing about files the principal cannot read.

A move whose destination is owned by a live file SHALL be refused with `DestinationExistsError` and SHALL change nothing, unless the caller sets `replace`.
A refused directory-style move SHALL name no path below the two prefixes, so the refusal reveals nothing about files the principal cannot read.
With `replace`, the live occupant SHALL be displaced to the trash prefix (`TrashPrefix`): it keeps its identity, history, and live state, its path becomes its trash path, its former path is recorded on the file, and the move's audit event names it.
A destination owned by a tombstoned file SHALL be taken without `replace`: the tombstoned occupant is displaced to the trash prefix the same way and stays tombstoned.
A file in the trash prefix SHALL be restorable by moving it to any path outside the trash prefix, subject to the same rules as any move, one file at a time: a directory-style source in the trash prefix SHALL be rejected with `ValueError` before any permission check or storage access, because each entry is governed by its former path, which a grants-only check cannot see.

On metadata stores providing atomic multi-document transactions (SQLite, Postgres) a move — single file or subtree, with or without `replace` — SHALL be atomic: after a mid-operation failure no file has changed path and no occupant has been tombstoned.
On stores without atomic multi-document transactions (MongoDB, whose `transaction()` is best-effort on every deployment) a subtree move or a `replace` move MAY be left partially applied — some files renamed, an occupant moved to the trash prefix but the source not yet renamed — but **no version SHALL be lost**: every file involved remains reachable at its source path, its destination path, or its trash path, with its history.
Callers SHALL treat such moves as non-atomic on best-effort stores and re-resolve on failure.

Serves: hidden-names-stay-hidden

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

#### Scenario: SubtreeMoveRefusalNamesNoHiddenPath

- **GIVEN** a principal with read, write, and delete on /notes/ and only write on /archive/, files at /notes/a.md and /notes/b.md, and a live file at /archive/notes/b.md
- **WHEN** the principal moves /notes/ to /archive/notes/ without `replace`
- **THEN** DestinationExistsError is raised, its message contains no path below /archive/notes/, and no file has changed path

#### Scenario: MoveAtomicOnTransactionalStore

- **GIVEN** a move in progress on a store with atomic transactions (SQLite or Postgres)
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
