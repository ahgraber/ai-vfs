# Delta for Search

## ADDED Requirements

### Requirement: SearchDispatchByCapability

The system SHALL dispatch each search by capability.
Glob and find (metadata-only) SHALL always be served by the built-in search of the VFS.
For regex and fulltext, when the active metadata store exposes the `NativeTextSearch` capability the VFS SHALL use it.
When the store does not expose `NativeTextSearch`:

- **REGEX**: falls back to the built-in brute-force search; `max_content_reads` is enforced per page rather than issuing unbounded blob reads: a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`), and a page that spends it after a result ends with a `next_cursor` (`SearchResultPaging`).
- **FULLTEXT**: raises `SearchTypeUnsupportedError` — no brute-force equivalent exists for unranked full-text search.
  The error message SHALL name the missing `NativeTextSearch` capability and SHALL NOT name a store class or a backend.

The built-in search is internal to the VFS: it is not a public protocol, and no setting or argument selects a search implementation by name.
The metadata store's `NativeTextSearch` capability is the only extension point for REGEX and FULLTEXT search.

The availability and representation per backend SHALL be:

| Search type  | SQLite                                       | PostgreSQL                                | MongoDB                                    |
| ------------ | -------------------------------------------- | ----------------------------------------- | ------------------------------------------ |
| **GLOB**     | metadata-only (built-in search)              | metadata-only                             | metadata-only                              |
| **FIND**     | metadata-only                                | metadata-only                             | metadata-only                              |
| **REGEX**    | native — trigram FTS5 (`search_fts`)         | native — `pg_trgm` GIN                    | brute-force (budget-bounded)               |
| **FULLTEXT** | native — `unicode61` word index, `ALL`/`ANY` | native — `'simple'` tsvector, `ALL`/`ANY` | unsupported (`SearchTypeUnsupportedError`) |
| **SEMANTIC** | unsupported (`ValueError`, future)           | unsupported (future)                      | unsupported (future)                       |

GLOB and FIND never read the blob store on any backend.
Native REGEX/FULLTEXT serve fresh artifacts with zero blob reads and fail loud (`ReindexRequiredError`) over a stale index rather than degrade (see `ColdIndexFailsLoud`).
FULLTEXT `match_mode` (default `ALL`) applies only where FULLTEXT is supported (see `FulltextMatchMode`).
The MongoDB column is the general "no `NativeTextSearch` capability" behavior; any store lacking the capability dispatches identically.

> **Deferred:** Semantic search is deferred to a future change.

Serves: backend-works-on-first-run, settings-mean-what-they-say

#### Scenario: NativeCapabilityServesRegex

- **GIVEN** a metadata store exposing `NativeTextSearch`
- **WHEN** a regex search is requested
- **THEN** the VFS serves it through the store's `NativeTextSearch` capability (verification against stored text, no blob reads for fresh artifacts)

#### Scenario: GlobFindAlwaysAvailable

- **GIVEN** any metadata backend (with or without `NativeTextSearch`)
- **WHEN** a glob or find search is requested
- **THEN** the built-in search serves it from metadata, with no blob reads

#### Scenario: RegexFallbackToBruteForce

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB standalone)
- **WHEN** a regex search is requested
- **THEN** the VFS serves it via bounded brute-force through the built-in search; `max_content_reads` is enforced so a page that spends the budget before it finds a result fails loud (`ReadBudgetExceededError`)

#### Scenario: FulltextUnsupportedWithoutNativeCapability

- **GIVEN** a metadata store without `NativeTextSearch` (e.g. MongoDB)
- **WHEN** a fulltext search is requested
- **THEN** the search raises `SearchTypeUnsupportedError` whose message names `NativeTextSearch` and names no store class and no backend (no `MongoMetadataStore`, SQLite, or PostgreSQL)

#### Scenario: UnknownCapabilityRejected

- **GIVEN** any metadata store
- **WHEN** a principal requests a semantic search
- **THEN** a `ValueError` is raised that names the search types the VFS serves

## MODIFIED Requirements

### Requirement: FindSearchPredicates

> Previously: predicates were carried by a `find_predicates` value on `SearchRequest`, a type this change makes private and then removes.

The system SHALL support predicate-based metadata search matching on file name pattern, size range, modification time, and live/tombstone type.
Predicates are carried by the typed `find_predicates` argument of `VFS.search`, whose fields are independently optional and combined conjunctively.
Richer typing (mime / content classification) is out of scope.

Serves: examples-run-as-written

#### Scenario: FindByNamePattern

- **GIVEN** files /src/main.py and /src/config.yaml
- **WHEN** a principal searches with find predicate name="\*.py"
- **THEN** only /src/main.py is returned

#### Scenario: FindBySizeRange

- **GIVEN** files with sizes 100, 5_000, and 50_000 bytes
- **WHEN** a principal calls find with `size_min=1_000` and `size_max=10_000`
- **THEN** only the 5_000-byte file is returned

#### Scenario: FindByModifiedTime

- **GIVEN** files written at t-2h, t-1d, and t-30d (t = now)
- **WHEN** a principal calls find with `mtime_after = t-24h`
- **THEN** only the t-2h file is returned

#### Scenario: FindByType

- **GIVEN** an existing live file and a tombstoned file
- **WHEN** a principal calls find with `type="file"`
- **THEN** only the live file is returned; the tombstone is excluded

#### Scenario: FindConjunctivePredicates

- **GIVEN** files /src/a.py (small, recent), /src/b.py (large, old), /data/c.txt (small, recent)
- **WHEN** a principal calls find with `name="*.py"` AND `size_max=10_000`
- **THEN** only /src/a.py is returned

### Requirement: NativeTextSearchCapability

> Previously: the visible-occurrence query and the straggler count were mandatory `MetadataStore` methods, so every store implemented them although only native text search calls them; capability operations took several same-type arguments by position.

The metadata store MAY expose an optional `NativeTextSearch` capability (obtained via `native_text_search()`, returning the capability or `None`) with `index_text`, a REGEX candidate query, a FULLTEXT candidate query, a visible-occurrence query, a straggler count, an accepted-profile query (`accepted_params_hashes`), and `delete_text_artifacts` operations.
These operations SHALL belong to the capability only; the mandatory MetadataStore protocol SHALL NOT require them (storage `MetadataStoreProtocol`).
Only the leading identity argument of a capability operation SHALL be positional (the version for `index_text`, the namespace for the candidate and occurrence queries); every other argument SHALL be keyword-only, so that two arguments of the same type cannot be exchanged without an error.
The capability SHALL store searchable text keyed by `(provider_key, params_hash, content_hash)` — content is the searchable document; a file version is an occurrence of that content at a path.
The capability SHALL match content using the representation appropriate to the search type — **trigram** for REGEX, **word tokens** for FULLTEXT (see `FulltextWordRepresentation`) — and, for FULLTEXT, according to the `match_mode` of the search (see `FulltextMatchMode`).
The candidate queries SHALL return only content that has at least one visible, current occurrence in the search's scope, a bounded batch or page at a time (storage `NativeTextSearchStorage`).
The visible-occurrence query SHALL return, for a set of content hashes, the visible live files in the search's scope whose current version holds one of those hashes; it SHALL accept a page bound and an opaque position, SHALL return entries in a stable order from that position, SHALL report whether more entries follow the page, and its page bound SHALL count visible entries (access-control `InvisiblePruning`).
The straggler count SHALL equal the number of visible live files in the search's scope whose current version is a straggler (`SearchArtifactEnvelope`).
The VFS SHALL expand each matching content through the visible current versions that reference it (the visible-occurrence query), emitting one result per visible occurrence with the occurrence's path and version number; result identity SHALL come from the visible version, never from fields stored on the text record.
For fresh artifacts (`ready`, current, record present), verification SHALL run against the stored text and SHALL NOT read the blob store.
The stored text read to serve a query SHALL be bounded by the candidate set the query selects from the derived representation, not by the number of files in scope: a query whose pattern selects few candidates reads few text records regardless of scope size.
For the same exact REGEX query and mode, the capability SHALL return the same set of matching paths as the brute-force baseline.
The SQLite and Postgres implementations SHALL present a **coherent FULLTEXT capability model** — non-stemming word-token matching, `ALL`/`ANY` modes, and valid sub-trigram terms — so the same query behaves consistently across backends.
Result sets are NOT guaranteed byte-identical: where tokenizer implementations differ (diacritic folding, URL/email/host segmentation), matching paths MAY differ.
For portable terms over fresh-indexed content (whole words both tokenizers segment identically) the implementations SHOULD agree, and tests MAY assert agreement for such corpora as a sanity check, not as a guaranteed contract.

Serves: backend-works-on-first-run

#### Scenario: IndexOnWriteProducesExternalArtifact

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a text file is written
- **THEN** a content-addressed text record is upserted and a `ready` `external`
  `SearchArtifact` is stored at the provider key, within the version's write transaction

#### Scenario: AcceleratedRegexAvoidsBlobReads

- **GIVEN** 1000 fresh-indexed files where the query matches 5
- **WHEN** a regex search runs
- **THEN** the 5 matching files are returned and the search reads no blob
  (verification used the stored text)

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

#### Scenario: CandidatesLimitedToVisibleScope

- **GIVEN** content that a REGEX literal matches, held only by files in another namespace and by files under a prefix the principal may not read
- **WHEN** the principal runs the REGEX search over its own scope
- **THEN** the candidate query returns none of that content, and the search returns no results

#### Scenario: VisibleOccurrencesPaged

- **GIVEN** identical content at 250 visible paths and at 50 paths the principal may not read, on SQLite and on Postgres, and a page bound of 100
- **WHEN** the visible occurrences of that content are read page by page, each page starting at the position the previous page returned
- **THEN** the pages hold 100, 100, and 50 visible occurrences with no duplicates or gaps and no hidden path, and only the last page reports that no more entries follow

#### Scenario: StragglerCountMatchesFreshness

- **GIVEN** visible live files in scope of which two have fresh `ready` artifacts, one has no artifact, one has an artifact whose `content_hash` has drifted, one has an artifact under a profile that is not accepted, and one has an identity-current `unsupported` artifact, on SQLite and on Postgres
- **WHEN** the stragglers in that scope are counted
- **THEN** the count is 3

#### Scenario: StoreWithoutCapabilityNeedsNoNativeOperations

- **GIVEN** a metadata store that implements the MetadataStore protocol, implements none of the `NativeTextSearch` operations, and whose `native_text_search()` returns `None`
- **WHEN** a principal runs GLOB, FIND, and REGEX searches over it and pages each to its last page
- **THEN** every search completes, and the REGEX search is served by the built-in brute-force search

### Requirement: SearchMetadataExtensible

> Previously: a search provider could return an artifact for `search_meta` on write, and the empty-manifest case was stated for "only the default provider".

The system SHALL store search artifacts per version in a standard manifest field (JSON/JSONB in SQL, subdocument in NoSQL) mapping provider keys to `SearchArtifact` envelopes.
Native text search SHALL store its searchable text in a content-addressed index record and reference it via an `external` artifact rather than embedding text in `search_meta`.
On a store without `NativeTextSearch`, the `search_meta` of every version that a write, copy, or rollback publishes SHALL be empty.

Serves: backend-works-on-first-run

#### Scenario: ManifestReferencesExternalTextRecord

- **GIVEN** a metadata store with `NativeTextSearch` active
- **WHEN** a file is written
- **THEN** `search_meta` contains an entry at the provider key whose value is a `SearchArtifact` with `storage="external"` referencing the content-addressed text record

#### Scenario: EmptySearchMetaByDefault

- **GIVEN** a metadata store without `NativeTextSearch`
- **WHEN** a file is written, copied, and rolled back
- **THEN** the `search_meta` of each published version is an empty dict `{}`

### Requirement: GuardedContentReader

> Previously: the requirement specified a guarded `read_content` reader component and its request fields, and named the budget as the `max_content_reads` field of a `SearchLimits` value.

Only the brute-force search path (REGEX on a store without `NativeTextSearch`) SHALL read file content; a search served by the native capability SHALL read no blob.
A brute-force search SHALL read the content of the version it enumerated for a path, never a later version, so its results are not affected by writes after enumeration.
It SHALL read at most 10 file contents per page (`max_content_reads`), and SHALL raise `ReadBudgetExceededError` when a page needs more before it holds a result (`SearchResultPaging`); no caller or setting changes the budget.
It SHALL read only files the principal may read within the search scope.

Serves: backend-works-on-first-run

#### Scenario: ReadsEnumeratedVersionNotLatest

- **GIVEN** a file enumerated for a brute-force search at version 5 (content_hash X)
- **WHEN** a concurrent write creates version 6 (content_hash Y) and the path is then read for verification
- **THEN** the search reads version 5's content (X), not version 6's

#### Scenario: BudgetCeilingEnforced

- **GIVEN** the read budget `max_content_reads` of 10
- **WHEN** a page needs an 11th content read before it holds a result
- **THEN** the search raises `ReadBudgetExceededError`

#### Scenario: OutOfScopePathRefused

- **GIVEN** a file in the search scope that the principal may not read, and a REGEX search on a store without `NativeTextSearch`
- **WHEN** the search runs
- **THEN** that file's content is never read and it appears in no result

### Requirement: SearchResultPaging

> Previously: the brute-force read budget was named as the `max_content_reads` field of a `SearchLimits` value.

`vfs.search` SHALL page per file-operations `CollectionPaging`.
`vfs.search` SHALL accept `recursive` (default true); when it is false, only files directly under the scope SHALL be searched.
A scope SHALL name a directory: a scope without a trailing slash SHALL be searched as the same path with one, for every search type.
A scope without a trailing slash that names a file the principal may read SHALL be refused with `ValueError` naming the file and its directory, even when files also exist under that path as a directory.
A scope that names a file the principal may not read SHALL be answered as a scope that holds nothing visible would be (access-control `InvisiblePruning`).
A scope with a trailing slash SHALL NOT be refused for naming a file.
Results SHALL be ordered by search type:

- GLOB and FIND results SHALL be in ascending path order, as `ls` orders them.
- REGEX results SHALL be in `grep -r` order: the order across files is unspecified, all matches for one path are contiguous, and the matches for one path are in ascending line order.
- FULLTEXT results SHALL be in descending rank order.

Work bound: a search SHALL NOT enumerate the scope in the application, and SHALL NOT read the current version or stored text of a file that is not a candidate for the page.
The files or candidates a page examines SHALL be those from the cursor position up to the first result after the page (the look-ahead that decides whether more results follow), or to the end of the scope when none follows; a sparse query can therefore examine the rest of its scope to prove a page is the last.
A page MAY also examine at most one internal batch past the look-ahead; the batch size depends only on the page limit, never on the size of the scope.
Two costs are outside this bound and grow with the scope: the freshness check of `ColdIndexFailsLoud`, and the ranking of FULLTEXT candidates by the store.
GLOB and FIND SHALL serve every page from metadata alone, on every store.
REGEX and FULLTEXT SHALL meet the work bound on a store that exposes `NativeTextSearch`.
On a store without `NativeTextSearch`, REGEX SHALL use the brute-force path, reading visible files in path order within the read budget `max_content_reads` per page (`GuardedContentReader`):

- when the budget runs out before the page holds any result, the search SHALL fail with `ReadBudgetExceededError`;
- when the budget runs out during the look-ahead, after the page holds at least one result, the page SHALL be returned with a `next_cursor`, and the following page MAY be empty and last (file-operations `CollectionPaging`).

On a store without `NativeTextSearch`, FULLTEXT SHALL fail with `SearchTypeUnsupportedError`.
The freshness check SHALL cover the files the search examines (the visible scope, or only its direct files when `recursive` is false) and SHALL run on every page, so a straggler that appears while a caller pages SHALL fail the next page with `ReindexRequiredError`.
A FULLTEXT cursor SHALL be accepted only while the index profile that served its page is still serving; after a profile change it SHALL be refused with `ValueError`.

Serves: backend-works-on-first-run

#### Scenario: RegexResultsPaged

- **GIVEN** a regex query that matches 250 visible files and a page size of 100
- **WHEN** a principal searches three times, passing each page's cursor to the next call
- **THEN** pages of 100, 100, and 50 results are returned, every match appears exactly once, the matches for each path are contiguous and in ascending line order, and only the last page has a `next_cursor` of `None`

#### Scenario: RankedResultsPageInRankOrder

- **GIVEN** a FULLTEXT ANY query whose matches span two pages
- **WHEN** the two pages are fetched
- **THEN** every result on the first page ranks at or above every result on the second page

#### Scenario: GlobAndFindPageInPathOrder

- **GIVEN** 250 visible files that a GLOB pattern and a FIND predicate both select, on a store with and on a store without `NativeTextSearch`
- **WHEN** a principal pages each search with a page size of 100
- **THEN** each search returns 100, 100, and 50 results in ascending path order, each file exactly once

#### Scenario: GlobPageWorkBounded

- **GIVEN** 10,000 visible files under `/data/` that a GLOB pattern selects
- **WHEN** a principal requests the first page with `limit=10`
- **THEN** 10 results are returned, no file content is read, and the files examined to serve the page number on the order of the page, not 10,000

#### Scenario: SparseGlobLastPageScansRest

- **GIVEN** 10,000 visible files under `/data/` of which a GLOB pattern selects the first 10 in path order
- **WHEN** a principal requests the first page with `limit=10`
- **THEN** 10 results are returned with a `next_cursor` of `None`, and no file content is read

#### Scenario: NonRecursiveFreshnessIgnoresDescendants

- **GIVEN** fresh-indexed files directly under `/src/` and a straggler at `/src/sub/b.py`
- **WHEN** a principal runs a REGEX search of `/src/` with `recursive=False`, and then with `recursive=True`
- **THEN** the non-recursive search succeeds and the recursive search fails with `ReindexRequiredError`

#### Scenario: RegexPageWorkBoundedByCandidates

- **GIVEN** 10,000 fresh-indexed files, of which a regex with a mandatory literal admits 5 as candidates, on SQLite and on Postgres
- **WHEN** a principal requests the first page with `limit=2`
- **THEN** 2 results are returned, no blob is read, and the candidates examined and version records read to serve the page number on the order of the 5 candidates, not 10,000

#### Scenario: RegexWithNoMatchEndsAtOnce

- **GIVEN** fresh-indexed files none of which match a regex
- **WHEN** a principal searches with that regex
- **THEN** one page with no items and a `next_cursor` of `None` is returned

#### Scenario: RegexMatchesSharedContentAcrossPages

- **GIVEN** identical content at `/a.py` and `/b.py` that holds 3 matching lines, fresh-indexed, and a page size of 4
- **WHEN** a principal pages a regex search that matches those lines
- **THEN** the 6 matches are returned exactly once across two pages, and the matches for each path are contiguous and in ascending line order

#### Scenario: NonRecursiveSearchLimitedToDirectFiles

- **GIVEN** matching files at `/src/a.py` and `/src/sub/b.py`, on a store with and on a store without `NativeTextSearch`
- **WHEN** a principal runs GLOB and REGEX searches of `/src/` with `recursive=False`
- **THEN** only `/src/a.py` is returned

#### Scenario: StragglerBetweenPagesFailsLoud

- **GIVEN** a caller holding the `next_cursor` of the first page of a REGEX search, after which a version in scope becomes a straggler
- **WHEN** the caller requests the next page
- **THEN** the call fails with `ReindexRequiredError` and returns no partial page

#### Scenario: FulltextSharedContentAcrossPages

- **GIVEN** identical content at `/a.md`, `/b.md`, and `/c.md` that a FULLTEXT query matches, fresh-indexed, and a page size of 1
- **WHEN** a principal pages the search to the end
- **THEN** `/a.md`, `/b.md`, and `/c.md` are each returned exactly once, and the last page's `next_cursor` is `None`

#### Scenario: RankedCursorRefusedAfterProfileChange

- **GIVEN** a `next_cursor` from the first page of a FULLTEXT search served under profile P1
- **WHEN** the serving profile changes to P2 and the cursor is passed to the next call
- **THEN** the call raises `ValueError`

#### Scenario: BruteForceRegexPageWithinBudget

- **GIVEN** a store without `NativeTextSearch`, `max_content_reads` of 10, and 12 files in scope of which only the first in path order matches, on 5 lines
- **WHEN** a principal runs a REGEX search with `limit=5` and then passes the returned `next_cursor`
- **THEN** the first page holds the 5 matches and a non-`None` `next_cursor` after no more than 10 content reads, and the second page is empty with a `next_cursor` of `None`

#### Scenario: BruteForceLookAheadFindsNextResult

- **GIVEN** a store without `NativeTextSearch`, `max_content_reads` of 10, and 8 files in scope of which the first and the third in path order each match on one line
- **WHEN** a principal runs a REGEX search with `limit=1` and pages it to the end
- **THEN** the pages hold the first file's match and then the third file's match, and the second page's `next_cursor` is `None`

#### Scenario: BruteForceRegexBudgetExceeded

- **GIVEN** a store without `NativeTextSearch` and more than `max_content_reads` files in scope, none of which match
- **WHEN** a principal runs a REGEX search
- **THEN** it fails with `ReadBudgetExceededError`

#### Scenario: UnslashedScopeIsADirectory

- **GIVEN** files /src/a.py and /srcfoo/b.py that every search type matches
- **WHEN** a principal searches scope /src with each search type
- **THEN** each search returns /src/a.py and not /srcfoo/b.py, the same results as scope /src/

#### Scenario: ScopeNamingReadableFileRefused

- **GIVEN** a file /src/a.py the principal may read
- **WHEN** the principal searches scope /src/a.py
- **THEN** `ValueError` is raised, naming /src/a.py and its directory /src/

#### Scenario: ScopeNamingHiddenFileLooksMissing

- **GIVEN** a file /secret/plan.py the principal may not read
- **WHEN** the principal searches scope /secret/plan.py, and separately scope /secret/nothing.py, which no file holds
- **THEN** both searches return an empty last page, and neither raises

## REMOVED Requirements

### Requirement: PluggableSearchProviders

Removed because: search implementations are no longer pluggable by name, so the name misled readers; the dispatch rule continues, revised, as `SearchDispatchByCapability`, and the scenario `ProviderNeverReceivesWholeScope` is dropped with the `SearchProvider` protocol.
Migration: none in code; references to `PluggableSearchProviders` read `SearchDispatchByCapability`.

### Requirement: SearchProviderProtocol

Removed because: a native index answers candidate queries over a whole scope without a file list, so it cannot satisfy a protocol that filters a batch of files the caller lists; the only implementation, `DefaultSearchProvider`, became internal to the search package, and `SearchProvider.index()` returned `None` in every shipped implementation.
Migration: code that imported `SearchProvider`, `DefaultSearchProvider`, `SearchRequest`, or `SearchResponse` from `vfs.protocols.search` or `vfs.search` calls `VFS.search` or `Session.search` instead; a storage backend that serves REGEX or FULLTEXT from its own index implements the `NativeTextSearch` capability (`NativeTextSearchCapability`).
