# Search — Delta Spec

> Change: `2026-09-19-scale-hardening`
> Date: 2026-09-19

## ADDED Requirements

### Requirement: SearchResultPaging

`vfs.search` SHALL accept a maximum result count and an opaque cursor, SHALL return no more than that many results in a stable order, and SHALL report whether more results follow.
Paging SHALL produce every matching visible result exactly once across the sequence of pages for an unchanged corpus.
Ranked FULLTEXT results SHALL page in rank order; other search types SHALL page in path order.
The maximum result count bounds the response, not the work: the search evaluates its whole scope on every call (see `ColdIndexFailsLoud`), and a page is a window over the full result.

Serves: bounded-search-responses

#### Scenario: RegexResultsPaged

- **GIVEN** a regex query that matches 250 visible files and a page size of 100
- **WHEN** a principal searches three times, passing each page's cursor to the next call
- **THEN** pages of 100, 100, and 50 results are returned in ascending path order, every match appears exactly once, and only the last page reports that no more results follow

#### Scenario: RankedResultsPageInRankOrder

- **GIVEN** a FULLTEXT ANY query whose matches span two pages
- **WHEN** the two pages are fetched
- **THEN** every result on the first page ranks at or above every result on the second page

## MODIFIED Requirements

### Requirement: SearchArtifactEnvelope

> Previously: an artifact was usable only when its `params_hash` equaled the single active provider profile; there was no notion of an accepted previous profile.

<!-- modified-removes: ParamsHashMismatchIsStale -->

The system SHALL represent every search artifact as a `SearchArtifact` envelope carrying common lifecycle and freshness fields — `status` (one of `ready`, `failed`, `unsupported`), `schema_version`, `provider_key`, `provider_version`, `params_hash`, `content_hash`, `created_at`, `storage` (one of `inline`, `blob`, `external`), `error_code`, and `error_message` — and either an inline `payload` or an `artifact_ref`.
An artifact SHALL be usable (answerable directly from the index) only when its `status` is `ready`, its `content_hash` equals the version's `content_hash`, and its `params_hash` is **accepted**: equal to the provider's serving `params_hash` or a member of the provider's accepted previous profiles (storage `IndexProfileRecord`).
An identity-current artifact (matching `content_hash` and accepted `params_hash`) is **decided**: a `ready` artifact answers from the stored text, while an `unsupported` or `failed` artifact is a confirmed non-match (binary or un-indexable content cannot satisfy a text predicate) and is excluded without further work.
An artifact that is absent, or whose `content_hash` has drifted, or whose `params_hash` is not accepted is a **straggler**: the index cannot vouch for the version, so the native search fails loud (see `ColdIndexFailsLoud`).
Because the native text record lives in the metadata store and is content-addressed, an identity-current artifact's record is always present — there is no separate external-record readability check.
The provider owns the `payload`/`artifact_ref` contents; the VFS reasons only over the common fields.

Serves: search-stays-up-through-index-upgrades

#### Scenario: ReadyArtifactUsable

- **GIVEN** a `ready` artifact whose `content_hash` matches the version and whose `params_hash` is the serving profile
- **WHEN** a search consults it
- **THEN** the artifact is used to answer from the index

#### Scenario: ContentHashMismatchIsStale

- **GIVEN** an artifact whose `content_hash` differs from its version's `content_hash`
- **WHEN** a search consults it
- **THEN** the artifact is treated as a straggler (the native search fails loud per `ColdIndexFailsLoud`), not as a non-match

#### Scenario: AcceptedPreviousProfileIsFresh

- **GIVEN** a provider migrating from P1 to P2 with P1 accepted, and a `ready` artifact under P1 whose `content_hash` matches its version
- **WHEN** a search consults it
- **THEN** the artifact is used to answer from the index; no `ReindexRequiredError` is raised

#### Scenario: RetiredProfileIsStale

- **GIVEN** a provider serving P2 with no accepted previous profiles, and a `ready` artifact under P1
- **WHEN** a search consults it
- **THEN** the artifact is treated as a straggler (the native search fails loud per `ColdIndexFailsLoud`), not as a non-match

### Requirement: ColdIndexFailsLoud

> Previously: freshness was defined against a single active `params_hash`, so a profile change made every artifact a straggler at once.

The system SHALL serve searches over a fresh native index with complete results and no blob reads.
A fresh native index is **authoritative**: every in-scope version is decided (a `ready` artifact under an accepted profile answers from stored text; an identity-current `unsupported`/`failed` artifact is a confirmed non-match), so results are complete without reading the blob store.
**Confirmed non-match**: a file whose `unsupported` or `failed` artifact has the same `content_hash` as the current version and an accepted `params_hash` cannot satisfy a text predicate (binary or otherwise un-indexable content); it SHALL be excluded from results without further work.
**Any straggler fails loud**: if any in-scope version is a straggler — its artifact is absent, its `content_hash` has drifted, or its `params_hash` is not accepted — the native search SHALL fail loud with `ReindexRequiredError`, naming an actionable (path-scoped) `reindex`.
The native search SHALL NOT verify stragglers by reading the blob store, approximate them, or return partial results; a fresh index is authoritative and a stale one is repaired by `reindex`, not at query time.
During a profile migration (serving profile P2, accepted previous profile P1), versions indexed under either profile SHALL be served; no query fails because of the migration alone.
When the index store itself errors during the capability call, the search SHALL fail loud with `IndexUnavailableError`.
During `index_text`, content-level errors (undecodable, oversized) SHALL produce a `failed`/`unsupported` artifact within the write transaction (the write succeeds); infrastructure errors SHALL abort the write transaction.

Serves: search-stays-up-through-index-upgrades

#### Scenario: FreshIndexCompleteNoBlobReads

- **GIVEN** every file in scope has a fresh native artifact
- **WHEN** a regex search runs
- **THEN** results are complete and no blob reads occur

#### Scenario: AnyStragglerFailsLoud

- **GIVEN** at least one in-scope version whose artifact is missing or identity-drifted while the rest are fresh
- **WHEN** a search runs (REGEX or FULLTEXT)
- **THEN** it fails with `ReindexRequiredError` naming a path-scoped `reindex` — no blob reads, no partial results, no approximation

#### Scenario: DecidedNonMatchExcluded

- **GIVEN** an in-scope version with an identity-current `unsupported` or `failed` artifact (binary or un-indexable content) alongside fresh files
- **WHEN** a search runs
- **THEN** the decided non-match is excluded from results and does NOT trigger fail-loud; the fresh files are served with no blob reads

#### Scenario: MigrationInProgressServesBothProfiles

- **GIVEN** a namespace where some versions are indexed under P1 and some under P2, with P2 serving and P1 accepted
- **WHEN** a regex search over the whole namespace runs
- **THEN** results are complete across both profiles, no blob reads occur, and no `ReindexRequiredError` is raised

#### Scenario: IndexUnavailableFailsLoud

- **GIVEN** the native index store errors during the capability search call
- **WHEN** a search runs
- **THEN** it fails with `IndexUnavailableError` — not a silent partial result and not a fallback blob-read storm

#### Scenario: UndecodableContentIsUnsupported

- **GIVEN** a file with non-UTF-8 content
- **WHEN** native indexing runs on write
- **THEN** an `unsupported` `SearchArtifact` is stored within the write transaction, the write succeeds, and a warning is logged

### Requirement: NativeTextSearchCapability

> Previously: the cost contract was "zero blob reads"; nothing bounded how much stored text a query read.

The metadata store MAY expose an optional `NativeTextSearch` capability (obtained via `native_text_search()`, returning the capability or `None`) with `index_text`, `search_text`, and `delete_text_artifacts` operations.
The capability SHALL store searchable text keyed by `(provider_key, params_hash, content_hash)` — content is the searchable document; a file version is an occurrence of that content at a path.
The capability SHALL match content using the representation appropriate to the search type — **trigram** for REGEX, **word tokens** for FULLTEXT (see `FulltextWordRepresentation`) — and, for FULLTEXT, according to the `match_mode` carried by `SearchRequest` (see `FulltextMatchMode`).
It SHALL expand each match through the permission-pruned visible versions that reference that content, emitting one result per visible occurrence with the occurrence's path and version number; result identity SHALL come from the VFS-enumerated visible version, never from fields stored on the text record.
For fresh artifacts (`ready`, current, record present), verification SHALL run against the stored text and SHALL NOT read the blob store.
The stored text read to serve a query SHALL be bounded by the candidate set the query selects from the derived representation, not by the number of files in scope: a query whose pattern selects few candidates reads few text records regardless of scope size.
For the same exact REGEX query and mode, the capability SHALL return the same set of matching paths as the brute-force baseline.
The SQLite and Postgres implementations SHALL present a **coherent FULLTEXT capability model** — non-stemming word-token matching, `ALL`/`ANY` modes, and valid sub-trigram terms — so the same query behaves consistently across backends.
Result sets are NOT guaranteed byte-identical: where tokenizer implementations differ (diacritic folding, URL/email/host segmentation), matching paths MAY differ.
For portable terms over fresh-indexed content (whole words both tokenizers segment identically) the implementations SHOULD agree, and tests MAY assert agreement for such corpora as a sanity check, not as a guaranteed contract.

Serves: enterprise-scale-listing-and-search

#### Scenario: IndexOnWriteProducesExternalArtifact

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a text file is written
- **THEN** a content-addressed text record is upserted and a `ready` `external`
  `SearchArtifact` is stored at the provider key, within the version's write transaction

#### Scenario: AcceleratedRegexAvoidsBlobReads

- **GIVEN** 1000 fresh-indexed files where the query matches 5
- **WHEN** a regex search runs
- **THEN** the 5 matching files are returned and the guarded reader performs zero blob
  reads (verification used the stored text)

#### Scenario: StoredTextReadsBoundedByCandidates

- **GIVEN** 10,000 fresh-indexed files where a regex with a mandatory literal matches 5
- **WHEN** the regex search runs on SQLite or Postgres
- **THEN** the number of text records read for verification is on the order of the candidates the literal selects, not 10,000

#### Scenario: RankedFulltextAllMode

- **GIVEN** indexed files of varying relevance to a fulltext query, searched with mode=ALL
  (or with no mode supplied, which defaults to ALL)
- **WHEN** a principal searches with type=FULLTEXT
- **THEN** only documents containing every query term are returned, ranked by lexical
  relevance

#### Scenario: RankedFulltextAnyMode

- **GIVEN** indexed files where some match all query terms and others match only a subset,
  searched with mode=ANY
- **WHEN** a principal searches with type=FULLTEXT
- **THEN** all documents matching at least one query term are returned, ordered by descending
  backend relevance score (BM25 / `ts_rank`); on this controlled corpus the document matching
  more (or rarer) terms ranks ahead of one matching fewer (the ordering is asserted on the
  corpus, not as a universal monotonic guarantee across arbitrary corpora)

#### Scenario: ContentMatchExpandsToVisibleOccurrences

- **GIVEN** identical content at /a.py and /b.py (same `content_hash`), both visible and
  indexed
- **WHEN** a regex matching that content runs
- **THEN** both /a.py and /b.py are returned (one content match → all visible occurrences)

#### Scenario: IdentityFromVisibleVersionAfterRollback

- **GIVEN** version N+1 created by rollback reuses version 3's `content_hash` and copied
  its `external` artifact
- **WHEN** a search matches that content
- **THEN** the result reports version N+1's path and version number (the visible
  occurrence), not version 3's

#### Scenario: ResultSetEquivalentToBruteForce

- **GIVEN** the same corpus indexed by the SQLite and Postgres `NativeTextSearch`
  implementations and searched by the brute-force baseline
- **WHEN** the same exact regex query runs against each in mode=ALL
- **THEN** all three return the identical set of matching paths

#### Scenario: AllModeCoherentAcrossBackends

- **GIVEN** the same corpus indexed by the SQLite and Postgres `NativeTextSearch`
  implementations, using portable terms (whole words both tokenizers segment identically)
- **WHEN** the same exact FULLTEXT query runs against each in mode=ALL
- **THEN** both backends apply the same word-token ALL semantics; for the portable-term
  corpus they return the same set of matching paths (asserted as a sanity check, not as a
  guaranteed-identical contract for arbitrary input)

#### Scenario: AnyModeCoherentAcrossBackends

- **GIVEN** the same corpus indexed by the SQLite and Postgres `NativeTextSearch`
  implementations, using portable terms
- **WHEN** the same exact FULLTEXT query runs against each in mode=ANY
- **THEN** both backends apply the same word-token ANY (ranked-union) semantics; for the
  portable-term corpus they return the same set of matching paths, and each backend
  independently ranks a document matching more query terms above one matching fewer (set
  membership for the portable corpus and per-backend monotonic ordering are asserted; exact
  scores, which differ between BM25 and `ts_rank`, are not)
