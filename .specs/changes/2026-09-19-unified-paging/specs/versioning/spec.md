# Delta for Versioning

## MODIFIED Requirements

### Requirement: VersionHistoryQuery

> Previously: `versions` returned a bare list, paged with a `before` version number, and gave no signal that older versions remained; a path no file owned returned an empty history.

The system SHALL return version history newest-first, paged per file-operations `CollectionPaging`.
The history returned for a path SHALL be the complete history of the file that currently owns that path, including versions created while the file was at earlier paths.
When no file owns the path, `versions` SHALL raise `NotFoundError`, as `stat` and `read` do; this includes a cursor replayed after its file moved away, whose history is then under the file's new path.

Serves: one-paging-contract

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

### Requirement: TierBasedRetention

> Previously: `list_reclaimable_versions(policy, namespace_id)` returned every reclaimable version as one list when called without `limit`, and one page with a cursor when called with it.

The system SHALL evaluate the time-based `RetentionPolicy.tiers` field during GC.
A `RetentionTier(max_age, keep_every)` SHALL be interpreted as: for versions within `max_age` of `now`, keep the first version observed in each consecutive `keep_every` window and reclaim the rest; "first" is the version with the smallest `created_at` in the window — a deterministic rule independent of GC ordering.
A `keep_every` of `None` means keep every version within the band (no thinning).
Tiers SHALL be applied newest-first, each tier governing the age band between the previous tier's `max_age` and its own.
The oldest tier's `max_age` bounds the policy: versions older than it fall outside all tiers and are reclaimable.
Reclamation SHALL always preserve the first and current versions when `keep_first_version`/`keep_current_version` are set, independent of tier rules — so a version selected by both a tier window and the first/current rule is retained once (the retained set is a deduplicated union).

Tier GC is activated when `VFSConfig.retention_tiers` is explicitly set (non-None, non-empty list of tier dicts); when `retention_tiers` is `None` (the default), GC falls back to the simple `max_recent_versions` path.

> **Optional capability (advanced, opt-in).** Tiered retention is not part of the core
> contract: it is inert unless `VFSConfig.retention_tiers` is explicitly set, and the
> default policy uses only `max_recent_versions`. A backend that implements only the simple
> retention path is conformant; tier evaluation is additive.

The MetadataStore protocol SHALL expose `iter_versions_for_gc(namespace_id, file_id, *, after=None) -> AsyncIterator[VersionMeta]`, a coarse enumerator yielding a file's non-tombstone versions after `after` in deterministic order (`created_at`, then `version_number`).
`list_reclaimable_versions(policy, namespace_id=None, *, after=None, limit)` serves the simple rules (`max_recent_versions`, `keep_first_version`, `keep_current_version`): each call returns one page of at most `limit` reclaimable versions and the cursor for the next page, `None` on the last page; tier-aware reclamation consumes `iter_versions_for_gc`.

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

Serves: one-paging-contract

#### Scenario: ReclaimableVersionsPagedToEnd

- **GIVEN** a file with versions 1 through 9 and a policy that keeps the two newest versions and the first version
- **WHEN** `list_reclaimable_versions` is called with `limit=3`, and again with each returned cursor until the cursor is `None`
- **THEN** each page holds at most 3 versions, versions 2 through 7 each appear exactly once, and the last page's cursor is `None`

#### Scenario: HourlyTierKeepsOnePerHour

- **GIVEN** a file with 60 versions written over the last 6 hours (10 per hour) and a tier `(max_age=24h, keep_every=1h)`
- **WHEN** GC runs with `keep_first_version=True`, `keep_current_version=True`, and `max_recent_versions=0`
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
