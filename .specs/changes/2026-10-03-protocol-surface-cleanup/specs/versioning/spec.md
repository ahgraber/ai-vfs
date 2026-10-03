# Delta for Versioning

## MODIFIED Requirements

### Requirement: ImmutableVersionHistory

> Previously: the note named `update_search_meta`, a whole-manifest replace that no VFS operation calls, as the method that updates `search_meta`.

The system SHALL store every write as an immutable version record.
No version record's content fields (version_number, content_hash, size, created_at, created_by, is_tombstone, parent_version_id) SHALL ever be mutated after creation.
Only GC MAY delete version records per the retention policy.

> **Note:** `search_meta` is explicitly exempt from this immutability contract.
> It is a mutable indexing field, updated one provider key at a time by `update_search_artifact`
> (storage `MetadataStoreProtocol`) and by the `SearchMetaReindex` operation below. All other fields are immutable.

Serves: backend-works-on-first-run

#### Scenario: VersionsNeverMutated

- **GIVEN** a version record exists with version_number=3 and content_hash=X
- **WHEN** a new write creates version_number=4
- **THEN** version 3's record remains unchanged

### Requirement: SearchMetaReindex

> Previously: `vfs.reindex` accepted a `provider_name` argument that changed only which saved resume position a run read, and on a store without `NativeTextSearch` it asked the search provider to index each file.

The system SHALL provide a reindex operation that backfills search metadata for files written before native text search was activated or whose `params_hash` is not the serving profile (storage `IndexProfileRecord`).
The operation SHALL be `vfs.reindex(namespace_id, *, scope="/")` and SHALL take no provider argument: the index it repairs is the store's `NativeTextSearch` capability.
On a store without `NativeTextSearch`, reindex SHALL change no version and SHALL report 0 versions updated.
An artifact under an accepted previous profile stays fresh for search, but reindex SHALL rewrite it under the serving profile, so that after a reindex the previous profile can be retired without leaving stragglers.
Native text search SHALL NOT trigger **content/metadata** backfill itself: it SHALL NOT read the blob store, call `index_text`, or create `search_meta` artifacts on its own.
The search path SHALL NOT write — there is no query-time lazy backfill; a stale or cold index fails loud (`ReindexRequiredError`) and `reindex` is the remedy.
`reindex` SHALL be resumable: an interrupted reindex, when re-run over the same namespace and scope, SHALL continue from the last completed unit and SHALL NOT repeat completed units.

Rebuilding a **derived index representation** from the already-stored, content-addressed
`raw_text` (see versioning `DerivedIndexRebuild`) is distinct from the above and is permitted:
it reads no blobs, creates no `search_meta` artifacts, and does not change `params_hash`, so it
is not the prohibited self-backfill.

When an operation creates a new version that reuses an existing version's `content_hash` — rollback or copy — the VFS SHALL publish the new version with a fresh artifact.
When the source version's artifact is fresh (its `params_hash` is the serving profile or an accepted previous profile), the VFS SHALL propagate it rather than reindex; the copy is valid because the text record is content-addressed by `(provider_key, params_hash, content_hash)`, so the propagated `external` reference resolves to the same record without aliasing a prior version's identity.
When the source version's artifact is not fresh, the VFS SHALL derive an artifact under the serving profile before the new version is published; a derived version SHALL NOT be published as a straggler.
A move creates no version and leaves the file's current artifact in place, so a moved file is searchable without reindex.

Serves: examples-run-as-written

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
