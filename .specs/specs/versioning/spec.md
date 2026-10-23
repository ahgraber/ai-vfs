# Versioning — Spec

> **Why (trust thesis):** immutable history and rollback are the _reversibility_ facet of `NORTH-STAR.md` principle 2 (trust) — an agent's bad write is always recoverable. The rationale lives in the north star; this spec is the contract.

## Purpose

An agent's bad write must always be recoverable, and history must not grow without bound.
This capability covers immutable versions, rollback as a new version, history queries, retention policies and tiers, version garbage collection, and keeping each version's search data current through reindex and derived index rebuilds.

## Requirements

### Requirement: ImmutableVersionHistory

The system SHALL store every write as an immutable version record.
No version record's content fields (version_number, content_hash, size, created_at, created_by, is_tombstone, parent_version_id) SHALL ever be mutated after creation.
Only GC MAY delete version records per the retention policy.

> **Note:** `search_meta` is explicitly exempt from this immutability contract.
> It is a mutable indexing field, updated one provider key at a time by `update_search_artifact`
> (storage `MetadataStoreProtocol`) and by the `SearchMetaReindex` operation below. All other fields are immutable.

#### Scenario: VersionsNeverMutated

- **GIVEN** a version record exists with version_number=3 and content_hash=X
- **WHEN** a new write creates version_number=4
- **THEN** version 3's record remains unchanged

### Requirement: RollbackCreatesNewVersion

The system SHALL implement rollback by creating a new version whose content_hash references the target version's blob, not by mutating existing records.
A rollback to a tombstone version SHALL create a new tombstone version whose `parent_version_id` is the target's identity, so the file is deleted as `delete` would delete it (file-operations `DeleteCreatesTombstone`).
That rollback SHALL require the principal to hold `delete` as well as `write` on the path; a principal without `delete` SHALL get `PermissionDeniedError` and the file SHALL be unchanged.
A rollback to a tombstone version of a file that is already deleted SHALL raise `NotFoundError` and create no version.

#### Scenario: RollbackToVersion

- **GIVEN** a file with versions 1 (hash=A), 2 (hash=B), 3 (hash=C)
- **WHEN** a principal rolls back to version 1
- **THEN** version 4 is created with content_hash=A and parent_version_id pointing to version 1's ULID

#### Scenario: RollbackContentAccessible

- **GIVEN** a file rolled back from version 3 to version 1
- **WHEN** a principal reads the file
- **THEN** the content matches version 1's original content

#### Scenario: RollbackToTombstoneDeletes

- **GIVEN** a principal with write and delete on `/a.md`, and a file with versions 1 (content), 2 (tombstone), and 3 (content, written after the delete)
- **WHEN** the principal rolls back to version 2
- **THEN** version 4 is a tombstone whose `parent_version_id` is version 2's identity, a read raises `NotFoundError`, and `versions` lists all four versions

#### Scenario: RollbackToTombstoneNeedsDelete

- **GIVEN** a principal with write but not delete on `/a.md`, and a live file whose version 2 is a tombstone
- **WHEN** the principal rolls back to version 2
- **THEN** `PermissionDeniedError` is raised and the file's current version is unchanged

#### Scenario: RollbackToTombstoneOfDeletedFileRefused

- **GIVEN** a file whose current version 3 is a tombstone, and whose version 1 is also a tombstone
- **WHEN** a principal with write and delete rolls back to version 1, or to version 3
- **THEN** `NotFoundError` is raised and no version is created

#### Scenario: RollbackRevivesDeletedFile

- **GIVEN** a file whose version 1 has content A and whose current version 2 is a tombstone
- **WHEN** a principal with write rolls back to version 1
- **THEN** version 3 has content_hash=A and `parent_version_id` pointing to version 1, and a read returns content A

### Requirement: VersionHistoryQuery

The system SHALL return version history newest-first, paged per file-operations `CollectionPaging`.
The history returned for a path SHALL be the complete history of the file that currently owns that path, including versions created while the file was at earlier paths.
When no file owns the path, `versions` SHALL raise `NotFoundError`, as `stat` and `read` do; this includes a cursor replayed after its file moved away, whose history is then under the file's new path.

#### Scenario: ListVersionsNewestFirst

- **GIVEN** a file with 5 versions
- **WHEN** a principal queries versions with limit=3
- **THEN** versions 5, 4, 3 are returned in that order

#### Scenario: HistoryVisibleUnderNewPath

- **GIVEN** a file with versions 1 through 4 written at `/a.md`, then moved to `/b.md`, then written once more
- **WHEN** a principal queries versions of `/b.md`
- **THEN** versions 5 through 1 are returned, and version 5 is the write made after the move

#### Scenario: HistoryPagedToEnd

- **GIVEN** a file with 5 versions
- **WHEN** a principal queries versions with limit=3 and then passes `next_cursor`
- **THEN** the first page holds versions 5, 4, 3 with a non-`None` `next_cursor`, and the second page holds versions 2, 1 with `next_cursor` `None`

#### Scenario: VersionsOfMissingPathNotFound

- **GIVEN** a path that no file owns
- **WHEN** a principal who may read the path queries its versions
- **THEN** `NotFoundError` is raised

#### Scenario: VersionsCursorAfterMoveNotFound

- **GIVEN** a `next_cursor` from the first page of the history of `/a.md`, after which the file moves to `/b.md`
- **WHEN** the cursor is passed to `versions` of `/a.md`
- **THEN** `NotFoundError` is raised, and the file's history is returned by `versions` of `/b.md`

### Requirement: RetentionPolicy

The system SHALL support a configurable Time Machine-style retention policy per namespace, with global defaults.
The policy SHALL be declarative data: a `RetentionPolicy` model carries `max_recent_versions`, `keep_first_version`, and a list of `RetentionTier(max_age, keep_every)` entries describing the intended Time Machine cadence.
No policy field lets GC reclaim a file's current version or its newest content version (`VersionGarbageCollection`).

#### Scenario: DefaultRetentionData

- **GIVEN** the `RetentionPolicy()` default constructor is invoked
- **WHEN** its fields are inspected
- **THEN** `max_recent_versions == 50`, `keep_first_version is True`, and `tiers` carries the Time Machine-style default cadence (24h / 7d / 30d / beyond)

#### Scenario: AlwaysKeepCurrentAndFirst

- **GIVEN** a file with versions 1 through 100
- **WHEN** GC applies retention with max_recent_versions=5
- **THEN** version 1 (first) and the current version are always preserved, independent of any tier definitions stored on the policy

### Requirement: VersionGarbageCollection

The system SHALL provide a GC process that deletes version metadata records beyond the retention policy, then deletes blob objects and text artifacts whose content hash no retained version references and no in-progress write holds.
GC SHALL NOT delete content that any retained version references at the moment of deletion, on any replica.
GC SHALL NOT delete content registered by a write that has neither published a version nor abandoned the write.
GC SHALL NOT delete a file's current version or its newest content version, whatever the retention policy, including a version that becomes current while the sweep runs.
A file's newest content version is its highest-numbered version that is not a tombstone.
The number of versions a sweep reports as reclaimed SHALL be the number it deleted.
At most one GC sweep SHALL run at a time across every process that shares the metadata store.
GC SHALL perform its work in bounded units, so that an interrupted sweep, when re-run, resumes without repeating units it completed and without exceeding a bounded amount of work per unit.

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

#### Scenario: VersionPublishedDuringSweepKept

- **GIVEN** a tier policy, and a sweep that has read a file's current version and the versions in one `keep_every` window
- **WHEN** a writer publishes a new version of the file in that window before the sweep deletes anything
- **THEN** the new version remains, it is the file's current version, reading the file returns its content, and the sweep does not count it as reclaimed

### Requirement: TierBasedRetention

The system SHALL evaluate the time-based `RetentionPolicy.tiers` field during GC.
A `RetentionTier(max_age, keep_every)` SHALL be interpreted as: for versions within `max_age` of `now`, keep the first version observed in each consecutive `keep_every` window and reclaim the rest; "first" is the version with the smallest `created_at` in the window — a deterministic rule independent of GC ordering.
A `keep_every` of `None` means keep every version within the band (no thinning).
Tiers SHALL be applied newest-first, each tier governing the age band between the previous tier's `max_age` and its own.
The oldest tier's `max_age` bounds the policy: versions older than it fall outside all tiers and are reclaimable.
Reclamation SHALL always preserve the first version when `keep_first_version` is set, and a file's current and newest content versions in every case (`VersionGarbageCollection`), independent of tier rules — so a version selected by both a tier window and one of these rules is retained once (the retained set is a deduplicated union).

Tier GC is activated when `VFSConfig.retention_tiers` is explicitly set (non-None, non-empty list of tier dicts); when `retention_tiers` is `None` (the default), GC falls back to the simple `max_recent_versions` path.
When tier GC is active, `max_recent_versions` SHALL NOT change which versions are kept or reclaimed.
Configuration SHALL refuse tiers with `ValueError` when it loads unless every `max_age` is positive, each tier's `max_age` is greater than the previous tier's, and every `keep_every` is positive or `None`.
A version whose `created_at` is later than the GC's `now` SHALL be evaluated as age zero, so the newest tier governs it.

> **Optional capability (advanced, opt-in).** Tiered retention is not part of the core
> contract: it is inert unless `VFSConfig.retention_tiers` is explicitly set, and the
> default policy uses only `max_recent_versions`. A backend that implements only the simple
> retention path is conformant; tier evaluation is additive.

The MetadataStore protocol SHALL expose `iter_versions_for_gc(*, namespace_id, file_id, after=None) -> AsyncIterator[VersionMeta]`, a coarse enumerator yielding a file's non-tombstone versions after `after` in deterministic order (`created_at`, then `version_number`).
`list_reclaimable_versions(*, policy, namespace_id=None, after=None, limit)` serves the simple rules (`max_recent_versions` and `keep_first_version`): each call returns one page of at most `limit` reclaimable versions and the cursor for the next page, `None` on the last page; tier-aware reclamation consumes `iter_versions_for_gc`.

> **Cross-adapter conformance (conditional).** The pure tier evaluator is the single source
> of truth; an adapter is conformant when, given the same version set, it yields the
> evaluator's reclaimed-ID set. This is proven continuously on SQLite; the Postgres and
> document-store legs are conformance-tested when that infrastructure is configured.
> Conformance depends on every adapter enumerating versions in one deterministic order
> (`created_at`, then `version_number`); a document store that persists `created_at` as
> ISO-8601 text and sorts lexically satisfies this only for fixed-offset UTC timestamps — a
> required storage invariant.
>
> **Deferred:** Per-namespace `Namespace.retention_policy` overrides are not yet wired
> (no `get_namespace` on `MetadataStore`); config-level policy applies uniformly to all namespaces.

#### Scenario: ReclaimableVersionsPagedToEnd

- **GIVEN** a file with versions 1 through 9 and a policy that keeps the two newest versions and the first version
- **WHEN** `list_reclaimable_versions` is called with `limit=3`, and again with each returned cursor until the cursor is `None`
- **THEN** each page holds at most 3 versions, versions 2 through 7 each appear exactly once, and the last page's cursor is `None`

#### Scenario: HourlyTierKeepsOnePerHour

- **GIVEN** a file with 60 versions written over the last 6 hours (10 per hour) and a tier `(max_age=24h, keep_every=1h)`
- **WHEN** GC runs with `keep_first_version=True` and `max_recent_versions=0`
- **THEN** exactly 7 distinct versions are retained: the 6 per-hour-window survivors (the oldest of which coincides with the first version) plus the current version (newest in its window, so retained in addition to that window's survivor)

#### Scenario: TiersCascadeNewestFirst

- **GIVEN** tiers `[(24h, None), (7d, 1h), (30d, 1d), (365d, 1wk)]` (where `None` = keep all) and versions spanning 60 days
- **WHEN** GC runs
- **THEN** versions \<24h old are all retained; versions 24h–7d old are sampled hourly; versions 7d–30d old are sampled daily; versions 30d–365d old are sampled weekly (and any version older than 365d would fall outside all tiers and be reclaimable, except first/current)

#### Scenario: FirstWithinWindowIsDeterministic

- **GIVEN** a `keep_every` window containing versions 12, 13, 14 with ascending `created_at`
- **WHEN** the tier evaluator selects the survivor for that window
- **THEN** version 12 (smallest `created_at`) is kept regardless of the order versions are enumerated

#### Scenario: ReclamationIdenticalAcrossAdapters

- **GIVEN** the same file version set and `RetentionPolicy` materialized in each configured adapter (SQLite always; Postgres and the document store when their infrastructure is available)
- **WHEN** the GC library evaluates tiers via `iter_versions_for_gc` against each adapter
- **THEN** each configured adapter yields the reclaimed version-ID set computed by the pure tier evaluator

#### Scenario: CountRuleIgnoredWithTiers

- **GIVEN** a file with 20 versions written within the last hour, a tier `(max_age=24h, keep_every=None)`, and `max_recent_versions=2`
- **WHEN** GC runs
- **THEN** all 20 versions are retained

#### Scenario: InvalidTiersRefused

- **GIVEN** `retention_tiers` of `[(7d, 1h), (24h, None)]`, whose `max_age` does not ascend, of `[(0, None)]`, whose `max_age` is zero, or of `[(24h, 0)]`, whose `keep_every` is zero
- **WHEN** the configuration loads
- **THEN** `ValueError` is raised

#### Scenario: FutureDatedVersionKept

- **GIVEN** a tier `(max_age=24h, keep_every=None)` and a file whose versions include version 5, not the current version, with a `created_at` one hour later than the GC's `now`
- **WHEN** GC runs
- **THEN** version 5 is retained

### Requirement: SearchMetaReindex

The system SHALL provide a reindex operation that backfills search metadata for files written before native text search was activated or whose `params_hash` is not the serving profile (storage `IndexProfileRecord`).
The operation SHALL be `vfs.reindex(namespace_id, *, scope="/")` and SHALL take no provider argument: the index it repairs is the store's `NativeTextSearch` capability.
On a store without `NativeTextSearch`, reindex SHALL change no version and SHALL report 0 versions updated.
An artifact under an accepted previous profile stays fresh for search, but reindex SHALL rewrite it under the serving profile, so that after a reindex the previous profile can be retired without leaving stragglers.
Native text search SHALL NOT trigger **content/metadata** backfill itself: it SHALL NOT read the blob store, call `index_text`, or create `search_meta` artifacts on its own.
The search path SHALL NOT write — there is no query-time lazy backfill; a stale or cold index fails loud (`ReindexRequiredError`) and `reindex` is the remedy.
`reindex` SHALL be resumable: an interrupted reindex, when re-run over the same namespace and scope, SHALL continue from the last completed unit and SHALL NOT repeat completed units.
The scope SHALL name the same directory with or without its trailing slash, and SHALL select only the files beneath it by whole path segments (file-operations `ListDirectoryContents`); both slash forms of a scope SHALL resume from the same position.
`reindex` SHALL leave unchanged a file whose current version's artifact under the serving profile has status `unsupported`, because that content cannot be decoded as text, and SHALL derive the artifact again for a file whose artifact has status `failed`.

Rebuilding a **derived index representation** from the already-stored, content-addressed
`raw_text` (see versioning `DerivedIndexRebuild`) is distinct from the above and is permitted:
it reads no blobs, creates no `search_meta` artifacts, and does not change `params_hash`, so it
is not the prohibited self-backfill.

When an operation creates a new version that reuses an existing version's `content_hash` — rollback or copy — the VFS SHALL publish the new version with a fresh artifact.
A rollback to a tombstone version publishes a tombstone, which has no content and carries no artifact.
When the source version's artifact is fresh (its `params_hash` is the serving profile or an accepted previous profile), the VFS SHALL propagate it rather than reindex; the copy is valid because the text record is content-addressed by `(provider_key, params_hash, content_hash)`, so the propagated `external` reference resolves to the same record without aliasing a prior version's identity.
When the source version's artifact is not fresh, the VFS SHALL derive an artifact under the serving profile before the new version is published; a derived version SHALL NOT be published as a straggler.
A move creates no version and leaves the file's current artifact in place, so a moved file is searchable without reindex.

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

#### Scenario: ReindexWithoutCapabilityChangesNothing

- **GIVEN** a metadata store without `NativeTextSearch` and files in scope
- **WHEN** reindex runs over that scope
- **THEN** it reports 0 versions updated, and every version's `search_meta` is unchanged

#### Scenario: ReindexTakesNoProviderArgument

- **GIVEN** any metadata store
- **WHEN** `vfs.reindex(namespace_id, provider_name="default", scope="/")` is called
- **THEN** `TypeError` is raised and no version changes

#### Scenario: ReindexScopeMatchesWholeSegments

- **GIVEN** a store with `NativeTextSearch`, and unindexed files `/src/a.py` and `/src2/b.py`
- **WHEN** reindex runs with scope `/src`
- **THEN** `/src/a.py` is indexed and `/src2/b.py` is unchanged

#### Scenario: ReindexScopeSlashFormsShareProgress

- **GIVEN** a reindex with scope `/src/` interrupted after some files were indexed
- **WHEN** reindex runs again with scope `/src`
- **THEN** it continues from the last completed unit and repeats none

#### Scenario: ReindexSkipsUnsupportedContent

- **GIVEN** a store with `NativeTextSearch` and a file whose content is not valid UTF-8, indexed once under the serving profile with status `unsupported`
- **WHEN** reindex runs over its scope again
- **THEN** the file's version is not updated and its content is not read from the blob store

#### Scenario: ReindexRetriesFailedArtifact

- **GIVEN** a store with `NativeTextSearch` and a file whose artifact under the serving profile has status `failed`
- **WHEN** reindex runs over its scope
- **THEN** the file's artifact is derived again and has status `ready`

### Requirement: DerivedIndexRebuild

When a metadata store gains a new **derived index representation** over text it already stores (e.g. the FULLTEXT word index added alongside the existing trigram index), the store SHALL build that representation from the content-addressed `search_text_artifacts.raw_text` at store initialization, without reading the blob store, without re-decoding content, and **without changing `params_hash`** (the stored text is tokenizer-independent and `params_hash` is shared across representations).
The build SHALL be an **idempotent, crash-resumable anti-join** keyed on the full identity `(provider_key, params_hash, content_hash)` scoped to the active provider profile — inserting only content absent from the representation — so a re-run after an interrupted build inserts only what is missing and never produces duplicate rows.

Because the freshness classifier reasons over the per-version artifact manifest (and the presence of a `raw_text` record), not the derived representation, fresh-result correctness for that representation SHALL depend on the rebuild completing before serving; an interrupted rebuild SHALL be completed by the resumable anti-join on the next initialization.
The retrieval-behavior change MAY be signaled by bumping the informational `SearchArtifact.provider_version` (which does not participate in artifact usability); the rebuild, not the version field, is what makes the migration correct.

#### Scenario: WordIndexBackfilledFromRawTextWithoutBlobReads

- **GIVEN** existing `search_text_artifacts` rows (`raw_text` present) indexed before the
  word representation existed
- **WHEN** the SQLite store initializes and a FULLTEXT search over that content runs
- **THEN** the word index is populated from `raw_text`, the search returns correct results,
  and the search reads no blob (records remain fresh because `params_hash`
  is unchanged)

#### Scenario: DerivedIndexRebuildIsIdempotentAndResumable

- **GIVEN** a store whose word index is partially built (some content present, some missing)
- **WHEN** initialization runs the anti-join rebuild again
- **THEN** only the missing `(provider_key, params_hash, content_hash)` rows are inserted, no
  duplicate rows are created, and a FULLTEXT search returns no duplicate occurrences
