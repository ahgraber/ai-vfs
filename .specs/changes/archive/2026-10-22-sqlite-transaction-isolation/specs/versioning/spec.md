# Delta for Versioning

## MODIFIED Requirements

### Requirement: RetentionPolicy

> Previously: the policy carried `keep_current_version`, and a policy with it set to false let GC reclaim a file's current version.

The system SHALL support a configurable Time Machine-style retention policy per namespace, with global defaults.
The policy SHALL be declarative data: a `RetentionPolicy` model carries `max_recent_versions`, `keep_first_version`, and a list of `RetentionTier(max_age, keep_every)` entries describing the intended Time Machine cadence.
No policy field lets GC reclaim a file's current version or its newest content version (`VersionGarbageCollection`).

Serves: know-what-a-store-guarantees

#### Scenario: DefaultRetentionData

- **GIVEN** the `RetentionPolicy()` default constructor is invoked
- **WHEN** its fields are inspected
- **THEN** `max_recent_versions == 50`, `keep_first_version is True`, and `tiers` carries the Time Machine-style default cadence (24h / 7d / 30d / beyond)

#### Scenario: AlwaysKeepCurrentAndFirst

- **GIVEN** a file with versions 1 through 100
- **WHEN** GC applies retention with max_recent_versions=5
- **THEN** version 1 (first) and the current version are always preserved, independent of any tier definitions stored on the policy

### Requirement: VersionGarbageCollection

> Previously: GC could reclaim a version that became current while a sweep ran, because the sweep chose its survivors from the current version it read when the sweep began.
> The reclaimed-version count included versions the store kept.

The system SHALL provide a GC process that deletes version metadata records beyond the retention policy, then deletes blob objects and text artifacts whose content hash no retained version references and no in-progress write holds.
GC SHALL NOT delete content that any retained version references at the moment of deletion, on any replica.
GC SHALL NOT delete content registered by a write that has neither published a version nor abandoned the write.
GC SHALL NOT delete a file's current version or its newest content version, whatever the retention policy, including a version that becomes current while the sweep runs.
A file's newest content version is its highest-numbered version that is not a tombstone.
The number of versions a sweep reports as reclaimed SHALL be the number it deleted.
At most one GC sweep SHALL run at a time across every process that shares the metadata store.
GC SHALL perform its work in bounded units, so that an interrupted sweep, when re-run, resumes without repeating units it completed and without exceeding a bounded amount of work per unit.

Serves: know-what-a-store-guarantees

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

> Previously: first and current versions were preserved only while `keep_first_version` and `keep_current_version` were set.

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

Serves: know-what-a-store-guarantees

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
