# Versioning — Delta Spec

> Change: `2026-09-19-scale-hardening`
> Date: 2026-09-19

## MODIFIED Requirements

### Requirement: VersionHistoryQuery

> Previously: history was addressed by path; nothing said what happens to history when the path changes.

The system SHALL return version history newest-first with configurable limit and cursor-based pagination.
The history returned for a path SHALL be the complete history of the file that currently owns that path, including versions created while the file was at earlier paths.

Serves: history-survives-reorganization

#### Scenario: ListVersionsNewestFirst

- **GIVEN** a file with 5 versions
- **WHEN** a principal queries versions with limit=3
- **THEN** versions 5, 4, 3 are returned in that order

#### Scenario: HistoryVisibleUnderNewPath

- **GIVEN** a file with versions 1 through 4 written at `/a.md`, then moved to `/b.md`, then written once more
- **WHEN** a principal queries versions of `/b.md`
- **THEN** versions 5 through 1 are returned, and version 5 is the write made after the move

### Requirement: VersionGarbageCollection

> Previously: GC deleted "blob objects with zero remaining references" with no statement about writes in progress, concurrent sweeps, or bounded work; the cross-store revive race was accepted.

The system SHALL provide a GC process that deletes version metadata records beyond the retention policy, then deletes blob objects and text artifacts whose content hash no retained version references and no in-progress write holds.
GC SHALL NOT delete content that any retained version references at the moment of deletion, on any replica.
GC SHALL NOT delete content registered by a write that has neither published a version nor abandoned the write.
At most one GC sweep SHALL run at a time across every process that shares the metadata store.
GC SHALL perform its work in bounded units, so that an interrupted sweep, when re-run, resumes without repeating units it completed and without exceeding a bounded amount of work per unit.

Serves: no-content-loss-from-gc

#### Scenario: GCDeletesOldVersions

- **GIVEN** a file with 10 versions and retention max_recent_versions=3
- **WHEN** GC runs
- **THEN** versions beyond the 3 most recent are deleted (except version 1 if keep_first_version is true)

#### Scenario: GCPreservesSharedBlobs

- **GIVEN** two files in different namespaces share the same content_hash
- **WHEN** GC deletes versions in one namespace
- **THEN** the shared blob is NOT deleted because it still has references in the other namespace

#### Scenario: GCSafeToSkip

- **GIVEN** GC has not run in 30 days
- **WHEN** the system operates normally
- **THEN** correctness is unaffected; the system accumulates versions and blobs until GC runs

#### Scenario: InProgressWriteContentNeverReclaimed

- **GIVEN** a write has stored new bytes in the blob store but has not yet published its version
- **WHEN** a GC sweep runs to completion during that gap
- **THEN** the bytes and their text artifact are still present when the write publishes, and the published version is readable

#### Scenario: PublishDuringSweepNeverLoses

- **GIVEN** a content hash with no references that GC has selected, and a write on another replica publishing a version with that hash
- **WHEN** the sweep and the write complete in either order
- **THEN** the published version's content is readable afterward

#### Scenario: OnlyOneSweepAtATime

- **GIVEN** a sweep is running on one replica
- **WHEN** a second replica starts GC
- **THEN** the second replica reclaims nothing and reports that a sweep is already running

#### Scenario: InterruptedSweepResumes

- **GIVEN** a sweep that was interrupted after reclaiming part of the reclaimable set
- **WHEN** GC is run again
- **THEN** the remaining reclaimable items are reclaimed and the previously reclaimed items are not re-processed

### Requirement: SearchMetaReindex

> Previously: rollback, copy, and move destinations copied the source version's `search_meta` unconditionally, even when its `params_hash` was no longer the active profile; `reindex` restarted from the beginning when interrupted.

The system SHALL provide a reindex operation that backfills search metadata for files written before native text search was activated or whose `params_hash` is not the serving profile (storage `IndexProfileRecord`).
An artifact under an accepted previous profile stays fresh for search, but reindex SHALL rewrite it under the serving profile, so that after a reindex the previous profile can be retired without leaving stragglers.
Native text search SHALL NOT trigger **content/metadata** backfill itself: it SHALL NOT read the blob store, call `index_text`, or create `search_meta` artifacts on its own.
The search path SHALL NOT write — there is no query-time lazy backfill; a stale or cold index fails loud (`ReindexRequiredError`) and `reindex` is the remedy.
`reindex` SHALL be resumable: an interrupted reindex, when re-run over the same scope, SHALL continue from the last completed unit and SHALL NOT repeat completed units.

Rebuilding a **derived index representation** from the already-stored, content-addressed
`raw_text` (see versioning `DerivedIndexRebuild`) is distinct from the above and is permitted:
it reads no blobs, creates no `search_meta` artifacts, and does not change `params_hash`, so it
is not the prohibited self-backfill.

When an operation creates a new version that reuses an existing version's `content_hash` — rollback or copy — the VFS SHALL publish the new version with a fresh artifact.
When the source version's artifact is fresh (its `params_hash` is the serving profile or an accepted previous profile), the VFS SHALL propagate it rather than reindex; the copy is valid because the text record is content-addressed by `(provider_key, params_hash, content_hash)`, so the propagated `external` reference resolves to the same record without aliasing a prior version's identity.
When the source version's artifact is not fresh, the VFS SHALL derive an artifact under the serving profile before the new version is published; a derived version SHALL NOT be published as a straggler.
A move creates no version and leaves the file's current artifact in place, so a moved file is searchable without reindex.

Serves: search-stays-up-through-index-upgrades

#### Scenario: BatchReindex

- **GIVEN** native text search is newly activated (or its `params_hash` changed)
- **WHEN** a principal calls reindex for a namespace and scope
- **THEN** all files in scope have their `search_meta` updated with `external` artifacts referencing content-addressed text records

#### Scenario: ReindexResumesAfterInterruption

- **GIVEN** a reindex over 1000 files interrupted after 400 were repaired
- **WHEN** reindex is run again over the same scope
- **THEN** the remaining 600 files are repaired and the first 400 are not re-read from the blob store

#### Scenario: MigrationReindexThenRetireKeepsSearchUp

- **GIVEN** a provider migrating from P1 to P2 with P1 accepted, and files whose artifacts are under P1
- **WHEN** the operator runs reindex over the namespace and then retires P1
- **THEN** every file's artifact is under P2 and a search over the namespace succeeds without `ReindexRequiredError`

#### Scenario: RollbackCopiesSearchMeta

- **GIVEN** a file is rolled back to version 3, which has a native-text `external` artifact under the serving profile
- **WHEN** the rollback creates version N+1 with the same `content_hash`
- **THEN** `search_meta` is copied from version 3 and resolves to the same content-addressed text record — no reindex is performed

#### Scenario: RollbackToStaleProfileVersionDerivesFreshArtifact

- **GIVEN** a namespace fully reindexed from profile P1 to P2 with P1 retired, and a retained version 3 whose artifact is under P1
- **WHEN** a principal rolls back to version 3
- **THEN** version N+1 is published with an artifact under P2, and a subsequent search over the file's scope succeeds without `ReindexRequiredError`

#### Scenario: CopyPropagatesSearchMeta

- **GIVEN** a fresh-indexed file `/a.py` with a native-text `external` artifact
- **WHEN** it is copied to `/b.py` and a search matching its content runs
- **THEN** `/b.py` carries the source `search_meta`, so both `/a.py` and `/b.py` are returned with no blob reads and no `ReindexRequiredError`

#### Scenario: MoveDestinationPropagatesSearchMeta

- **GIVEN** a fresh-indexed file `/old.py` with a native-text `external` artifact
- **WHEN** it is moved to `/new.py` and a search matching its content runs
- **THEN** `/new.py` is returned with no blob reads and no `ReindexRequiredError`, and `/old.py` is absent

#### Scenario: SearchPerformsNoLazyBackfill

- **GIVEN** an in-scope version that is a straggler (missing or identity-drifted artifact)
- **WHEN** a search runs and fails loud, and the operator then runs `reindex`
- **THEN** the index is repaired by `reindex` alone; the failed search wrote nothing, and a second search before reindex still fails loud
